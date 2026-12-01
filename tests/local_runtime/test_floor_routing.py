"""Observed-routing boundaries only; no model, Azure, microphone or adapter I/O."""

import asyncio
import json

import httpx
import pytest

from local_runtime.console import build_app
from local_runtime.floor_routing import FloorRoutingError, ObservedFloorRouter, observed_model


class Cloud:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.hang = False
        self.closed = False
        self.prepared = False
        self.model = "response-cloud-model"

    async def prepare(self):
        self.prepared = True

    async def close(self):
        self.closed = True

    async def stream(self, question):
        assert self.prepared
        yield {"type": "delta", "text": "Private unfinished draft"}
        self.started.set()
        if self.hang:
            await self.release.wait()
        yield {"type": "tool", "state": "running", "tool": "read_fixture", "arguments": {"query": question}}
        yield {"type": "tool", "state": "complete", "tool": "read_fixture", "result": {"synthetic": True}}
        yield {"type": "answer", "text": "Completed hosted answer", "model": self.model, "response_id": "response-fixture"}
        yield {"type": "done"}


def fixture():
    state = {"network": {"state": "ONLINE", "verified": True}, "readiness": "READY",
             "model": "intended-native-model", "telemetry": {}}
    local_calls, clouds = [], []

    async def status():
        return {**state, "network": dict(state["network"])}

    async def local(question, on_event):
        local_calls.append(question)
        return {"answer": "Local facts", "raw_responses": [{"body": '{"model":"response-native-model"}'}]}

    def factory():
        cloud = Cloud()
        clouds.append(cloud)
        return cloud

    return state, local_calls, clouds, ObservedFloorRouter(local, status, cloud_factory=factory, poll_seconds=.001)


def test_five_observed_cloud_local_cloud_cycles_keep_response_origin_not_intended_model():
    async def check():
        state, local_calls, clouds, router = fixture()
        await router.prepare()
        events = []
        try:
            for index in range(5):
                assert (await router.status())["runtime"] == "CLOUD"
                assert (await router(f"cloud-{index}", events.append))["response_model"] == "response-cloud-model"
                state["network"]["state"] = "OFFLINE"
                assert (await router.status())["runtime"] == "LOCAL"
                answer = await router(f"local-{index}", events.append)
                assert answer["runtime"] == "LOCAL" and answer["response_model"] == "response-native-model"
                state["network"]["state"] = "ONLINE"
                assert (await router(f"return-{index}", events.append))["runtime"] == "CLOUD"
            assert len(local_calls) == 5
            assert len(clouds) == 1
            assert not any(e.get("text") == "Private unfinished draft" for e in events)
            assert any(e.get("arguments") == {"query": "cloud-0"} for e in events)
        finally:
            await router.close()
        assert clouds[0].closed

    asyncio.run(check())


def test_unverified_connectivity_never_selects_a_runtime_or_calls_an_agent():
    async def check():
        state, local_calls, clouds, router = fixture()
        state["network"] = {"state": "OFFLINE", "verified": False}
        assert (await router.status())["readiness"] == "BLOCKED"
        with pytest.raises(FloorRoutingError, match="unverified"):
            await router("not routed", lambda _: None)
        assert local_calls == clouds == []

    asyncio.run(check())


def test_midflight_cloud_drop_cancels_without_partial_completion_or_local_reask_then_recovers():
    async def check():
        state, local_calls, clouds, router = fixture()
        await router.prepare()
        clouds[0].hang = True
        events = []
        task = asyncio.create_task(router("first", events.append))
        await clouds[0].started.wait()
        state["network"]["state"] = "OFFLINE"
        with pytest.raises(FloorRoutingError, match="Connection dropped"):
            await asyncio.wait_for(task, 1)
        assert clouds[0].closed and not events and not local_calls
        assert (await router("next question", events.append))["runtime"] == "LOCAL"
        state["network"]["state"] = "ONLINE"
        assert (await router("new cloud question", events.append))["runtime"] == "CLOUD"
        assert len(clouds) == 2 and local_calls == ["next question"]
        await router.close()

    asyncio.run(check())


def test_missing_cloud_response_model_is_not_filled_from_configuration():
    async def check():
        _, _, clouds, router = fixture()
        await router.prepare()
        clouds[0].model = ""
        assert (await router("fixture", lambda _: None))["response_model"] is None
        assert (await router.status())["model"] is None
        await router.close()

    asyncio.run(check())


def test_local_answer_keeps_local_origin_when_network_returns_midturn():
    async def check():
        state, _, _, router = fixture()
        state["network"]["state"] = "OFFLINE"

        async def local(question, on_event):
            state["network"]["state"] = "ONLINE"
            return {"raw_responses": [{"body": '{"model":"real-native"}'}]}

        router._local_runner = local
        answer = await router("fixture", lambda _: None)
        assert answer["runtime"] == "LOCAL" and answer["response_model"] == "real-native"

    asyncio.run(check())


def test_floor_stream_reports_dropped_cloud_as_error_not_done_or_answer():
    async def check():
        from local_runtime.floor_view import stream_turn

        _, _, _, router = fixture()

        async def fail(question, on_event):
            raise FloorRoutingError("Connection dropped; no local re-ask was made.")

        fail.auto_switch = True
        events = []

        async def emit(value):
            events.append(value)

        await stream_turn(fail, "fixture", emit, lambda value: value)
        assert events[0]["runtime"] == "AUTO"
        assert events[-1]["type"] == "error"
        assert not any(e["type"] in {"answer", "done"} for e in events)
        await router.close()

    asyncio.run(check())


def test_cloud_answer_metadata_survives_actual_floor_api_boundary_without_grounding_claim():
    async def check():
        _, _, _, router = fixture()
        await router.prepare()
        app = build_app(floor_runner=router, floor_status=router.status)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as client:
                status = (await client.get("/api/floor/status")).json()
                assert status["auto_switch"] is True and status["runtime"] == "CLOUD"
                response = await client.post("/api/floor/chat", headers={"Origin": "http://127.0.0.1:8765"},
                                             json={"question": "Read-only synthetic question"})
                events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
                answer = next(e for e in events if e["type"] == "answer")
                assert answer["runtime"] == "CLOUD" and answer["response_model"] == "response-cloud-model"
                assert answer["mechanics_pass"] is False and answer["answer"] == "Not reported"
                assert answer["sections"]["report_missing"] is True
                assert answer["sections"]["procedures"] == answer["sections"]["stock"] == []
                assert events[-1]["type"] == "done"
        finally:
            await router.close()

    asyncio.run(check())


def test_native_model_label_is_observed_not_guessed_when_responses_disagree_or_omit_it():
    assert observed_model({"model": "intended-only", "raw_responses": []}) is None
    assert observed_model({"raw_responses": [{"body": '{"model":"one"}'}, {"body": '{"model":"two"}'}]}) is None
