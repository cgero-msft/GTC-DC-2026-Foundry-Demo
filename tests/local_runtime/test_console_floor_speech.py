import asyncio
import json

import httpx
import pytest

from local_runtime.console import build_app

BASE = "http://127.0.0.1:8765"
HEADERS = {"Origin": BASE}
RAW = " Pump 3 E42.\n"


def events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


class Speech:
    def availability(self):
        return {"ready": True, "model": "actual-asr", "provider": "actual-provider"}

    async def stream_capture(self, *, explicit_action):
        assert explicit_action is True
        yield {"type": "capture_started"}
        yield {"type": "transcribing"}
        yield {"type": "final_transcript", "text": RAW, "unchanged_sdk_result": True}

    async def stop(self, *, cancel):
        self.stopped = cancel

    async def close(self):
        self.closed = True


def ready():
    return {"readiness": "READY", "model": "actual-chat"}


def test_speech_is_off_and_never_opens_devices_by_default():
    app = build_app(floor_runner=lambda *_: pytest.fail("No inference"), floor_status=ready)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            assert "voice" not in (await client.get("/api/floor/status")).json()
            response = await client.post("/api/floor/voice/capture", headers=HEADERS, json={"explicit_action": True})
            assert response.status_code == 409 and "disabled" in response.json()["error"]

    asyncio.run(run())


def test_transcript_requires_review_then_exact_receipt_preserves_whitespace_and_rejects_replay():
    seen = []

    async def runner(question, emit):
        seen.append(question)
        return {"answer": "Fixture answer", "verified_visible_lines": ["Fixture answer"], "calls": []}

    speech = Speech()
    app = build_app(floor_runner=runner, floor_status=ready, floor_voice_adapter=speech)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            assert (await client.get("/api/floor/status")).json()["voice"]["model"] == "actual-asr"
            captured = await client.post("/api/floor/voice/capture", headers=HEADERS, json={"explicit_action": True})
            preview = next(value for value in events(captured) if value["type"] == "final_transcript")
            assert preview["text"] == RAW and seen == []
            identifier = preview["voice_transcript_id"]
            changed = await client.post("/api/floor/chat", headers=HEADERS, json={"question": RAW.strip(), "voice_transcript_id": identifier})
            assert changed.status_code == 409 and seen == []
            answered = await client.post("/api/floor/chat", headers=HEADERS, json={"question": RAW, "voice_transcript_id": identifier})
            assert answered.status_code == 200 and seen == [RAW]
            assert any(value["type"] == "done" for value in events(answered))
            replay = await client.post("/api/floor/chat", headers=HEADERS, json={"question": RAW, "voice_transcript_id": identifier})
            assert replay.status_code == 409 and seen == [RAW]
            typed = await client.post("/api/floor/chat", headers=HEADERS, json={"question": RAW})
            assert typed.status_code == 200 and seen[-1] == RAW.strip()

    asyncio.run(run())


def test_origin_and_explicit_action_gate_before_speech():
    class Uncalled(Speech):
        def availability(self):
            pytest.fail("Rejected capture must not inspect speech/device state.")

    app = build_app(floor_runner=lambda *_: None, floor_status=ready, floor_voice_adapter=Uncalled())

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            assert (await client.post("/api/floor/voice/capture", json={"explicit_action": True})).status_code == 403
            assert (await client.post("/api/floor/voice/capture", headers=HEADERS, json={})).status_code == 400

    asyncio.run(run())


def test_optional_speech_status_failure_does_not_block_typed_floor():
    class Failed(Speech):
        def availability(self):
            raise RuntimeError("Private provider failure")

    app = build_app(floor_runner=lambda *_: None, floor_status=ready, floor_voice_adapter=Failed())

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            status = (await client.get("/api/floor/status")).json()
            assert status["readiness"] == "READY" and status["voice"]["ready"] is False
            assert "Private" not in json.dumps(status)

    asyncio.run(run())


def test_floor_journal_binds_raw_preview_asr_identity_and_native_turn(monkeypatch, tmp_path):
    from scripts.floor_console import make_app

    class Identified(Speech):
        async def stream_capture(self, *, explicit_action):
            assert explicit_action is True
            yield {"type": "final_transcript", "text": RAW, "model": "actual-asr",
                   "provider": "actual-provider", "asr_request_id": "a" * 32,
                   "unchanged_sdk_result": True}

    async def native(**kwargs):
        assert kwargs["question"] == RAW
        return {"question": kwargs["question"], "answer": "Fixture answer",
                "verified_visible_lines": ["Fixture answer"], "calls": []}

    monkeypatch.setattr("field_agent.floor_agent.run_floor", native)
    monkeypatch.setattr("local_runtime.floor_network.read_floor_network", lambda *_: {"state": "UNKNOWN"})
    app = make_app({"model": {"id": "actual-chat"}, "endpoint": "http://unused"}, tmp_path,
                   capture_directory=tmp_path, floor_voice_adapter=Identified())

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            captured = await client.post("/api/floor/voice/capture", headers=HEADERS, json={"explicit_action": True})
            preview = next(value for value in events(captured) if value["type"] == "final_transcript")
            assert not (tmp_path / "floor-turn-1.json").exists()
            answer = await client.post("/api/floor/chat", headers=HEADERS,
                                      json={"question": RAW, "voice_transcript_id": preview["voice_transcript_id"]})
            assert any(value["type"] == "done" for value in events(answer))

    asyncio.run(run())
    preview, submitted = [json.loads(line) for line in (tmp_path / "floor-speech-receipts.jsonl").read_text("utf-8").splitlines()]
    assert preview["asr_request_id"] == "a" * 32
    assert preview["model"] == "actual-asr" and preview["provider"] == "actual-provider"
    assert preview["voice_transcript_id"] == submitted["voice_transcript_id"]
    assert preview["text"] == submitted["question"] == RAW
    assert submitted["floor_turn_index"] == 1
    assert json.loads((tmp_path / "floor-turn-1.json").read_text("utf-8"))["question"] == RAW


def test_floor_lifespan_closes_optional_speech_without_native_runtime():
    speech = Speech()
    app = build_app(floor_runner=lambda *_: None, floor_status=ready,
                    floor_voice_adapter=speech, telemetry_factory=lambda: None)

    async def run():
        async with app.router.lifespan_context(app):
            assert not hasattr(speech, "closed")
        assert speech.closed is True

    asyncio.run(run())
