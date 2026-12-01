import asyncio
import sys
import threading
import time
import wave
from types import SimpleNamespace

import pytest

from local_runtime.floor_speech import BufferedSpeechProvider, floor_voice_adapter
from local_runtime.voice import CHUNK_BYTES, VoiceUnavailable
from scripts.floor_speech_worker import publish


@pytest.mark.parametrize("device", [None, 0])
def test_microphone_device_is_forwarded_only_when_selected_without_opening_hardware(monkeypatch, device):
    from local_runtime.voice import capture_microphone

    stop = threading.Event()
    observed = {}

    class Stream:
        def __init__(self, **kwargs):
            observed.update(kwargs)

        def __enter__(self):
            stop.set()

        def __exit__(self, *_):
            return False

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(RawInputStream=Stream))
    assert list(capture_microphone(stop, explicit_action=True, device=device)) == []
    assert observed["samplerate"] == 16000 and observed["dtype"] == "int16"
    assert ("device" in observed) is (device is not None)
    if device is not None:
        assert observed["device"] == device


def test_buffered_capture_preserves_pcm_and_raw_transcript_before_any_agent(tmp_path):
    class Owner:
        def observed_status(self):
            return {"ready": True, "reason": ""}

        def transcribe(self, path, *, cancel):
            with wave.open(str(path), "rb") as audio:
                assert (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) == (16000, 1, 2)
                assert audio.readframes(3200) == b"\x01\x00" * 3200
            assert not cancel.is_set()
            return {"text": " Pump 3 E42.\n", "model_id": "observed-model", "provider": "observed-provider", "request_id": "actual-request-id"}

    events = []
    provider = BufferedSpeechProvider(Owner(), tmp_path)
    provider.transcribe([b"\x01\x00" * 1600] * 2, events.append, threading.Event(), threading.Event())
    assert [event["type"] for event in events] == ["capture_started", "recording", "transcribing", "final_transcript"]
    assert events[-1]["text"] == " Pump 3 E42.\n"
    assert events[-1]["unchanged_sdk_result"] is True
    assert len(list(tmp_path.glob("*.wav"))) == 1


def test_empty_or_cancelled_capture_never_calls_native_asr(tmp_path):
    class Owner:
        def observed_status(self):
            return {"ready": True}

        def transcribe(self, *_a, **_kw):
            pytest.fail("No empty/cancelled audio should reach ASR.")

    provider = BufferedSpeechProvider(Owner(), tmp_path)
    for chunks, cancel in (([], threading.Event()), ([b"\x00" * CHUNK_BYTES], threading.Event())):
        if chunks:
            cancel.set()
        with pytest.raises(VoiceUnavailable):
            provider.transcribe(chunks, lambda _: None, threading.Event(), cancel)
    assert not list(tmp_path.glob("*.wav"))


def test_reply_is_published_atomically_without_overwriting_evidence(tmp_path):
    path = tmp_path / "reply.json"
    publish(path, {"ok": True})
    assert path.read_text("utf-8") == '{\n  "ok": true\n}'
    assert not path.with_suffix(".partial").exists()


def test_preview_stream_disconnect_joins_its_owned_capture_thread(tmp_path):
    class Owner:
        def observed_status(self):
            return {"ready": True}

        def transcribe(self, *_a, **_kw):
            pytest.fail("Disconnect must cancel before native transcription.")

    def capture(stop, *, explicit_action):
        assert explicit_action is True
        while not stop.is_set():
            yield b"\x00" * CHUNK_BYTES
            time.sleep(.01)

    adapter = floor_voice_adapter(Owner(), tmp_path, capture_factory=capture)

    async def run():
        stream = adapter.stream_capture(explicit_action=True)
        assert (await anext(stream))["type"] == "capture_started"
        await stream.aclose()
        assert adapter._thread is None

    asyncio.run(run())
