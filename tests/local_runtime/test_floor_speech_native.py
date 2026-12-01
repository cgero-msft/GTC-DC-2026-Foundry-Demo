import enum
import json
import queue
import threading
import wave
from types import SimpleNamespace

import pytest

from local_runtime.floor_speech_native import transcribe_file, transcribe_pcm, wave_chunks
from local_runtime.voice import CHUNK_BYTES, VoiceUnavailable


class Context:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class AudioQueue(Context):
    def __init__(self):
        self.q = queue.Queue()
        self.finished = threading.Event()

    @property
    def size(self):
        return self.q.qsize()

    def push(self, value):
        self.q.put(value)

    def mark_finished(self):
        self.finished.set()


class Request(Context):
    def __init__(self):
        self.items = []

    def add_item(self, item, **_):
        self.items.append(item)

    def cancel(self):
        self.cancelled = True


class Kind(enum.Enum):
    PARTIAL = 1
    FINAL = 2


class Segment:
    def __init__(self, text, kind):
        self.text, self.kind = text, kind

    def _close(self):
        self.closed = True


class Result:
    text = "  Pump 3 E42.\n"


class Stream(Context):
    def __init__(self, request):
        self.request = request

    def __iter__(self):
        audio = self.request.items[1]
        while not audio.finished.is_set() or not audio.q.empty():
            try:
                assert len(audio.q.get(timeout=.05)) == CHUNK_BYTES
            except queue.Empty:
                continue
            yield Segment("Pump", Kind.PARTIAL)
            yield Segment("Pump 3 E42.", Kind.FINAL)

    @property
    def final_response(self):
        class Response(Context):
            def __iter__(self):
                return iter([Result()])
        return Response()


class Session(Context):
    def __init__(self, _):
        pass

    def set_streaming(self, value):
        assert value is True

    def process_streaming_request(self, request, *, cancel_event):
        assert isinstance(cancel_event, threading.Event)
        return Stream(request)


SDK = SimpleNamespace(AudioSession=Session, ItemQueue=AudioQueue, Request=Request,
    AudioItem=SimpleNamespace(create_format_descriptor=lambda *a, **k: "pcm-format"),
    BytesItem=bytes, SpeechSegmentItem=Segment, SpeechSegmentKind=Kind, SpeechResultItem=Result)


def test_native_final_is_authoritative_and_never_stripped_or_corrected():
    events = []
    text = transcribe_pcm(object(), [b"\x00" * CHUNK_BYTES], events.append, sdk=SDK)
    assert text == "  Pump 3 E42.\n"
    assert events[-1] == {"type": "final_transcript", "text": text}
    assert [event["text"] for event in events[:-1]] == ["Pump", "Pump 3 E42."]
    assert [event["segment_id"] for event in events[:-1]] == [0, 0]


def test_bad_pcm_cannot_be_promoted_to_a_successful_final():
    events = []
    with pytest.raises(VoiceUnavailable, match="producer failed"):
        transcribe_pcm(object(), [b"bad"], events.append, sdk=SDK)
    assert not any(event["type"] == "final_transcript" for event in events)


def test_wave_reader_checks_format_and_pads_audio_not_transcript(tmp_path):
    path = tmp_path / "fixture.wav"
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x01\x00" * 1700)
    chunks = list(wave_chunks(path))
    assert len(chunks) == 2 and all(len(chunk) == CHUNK_BYTES for chunk in chunks)
    assert chunks[1][:200] == b"\x01\x00" * 100 and chunks[1][200:] == b"\x00" * 3000
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(2)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00" * 100)
    with pytest.raises(VoiceUnavailable, match="mono PCM16"):
        list(wave_chunks(path))


def test_native_file_result_is_verbatim_and_has_no_recognition_prompt(tmp_path):
    observed = []

    class FileSession(Context):
        def __init__(self, _):
            pass

        def process_request(self, request, *, cancel_event):
            observed.append(json.loads(request.items[0].text))

            class Response(Context):
                def get_item(self, index):
                    assert index == 0
                    return SimpleNamespace(text=json.dumps({"text": " Pump 3 E42.\n"}))
            return Response()

    sdk = SimpleNamespace(AudioSession=FileSession, Request=Request,
        TextItem=lambda text, kind: SimpleNamespace(text=text, kind=kind),
        TextItemType=SimpleNamespace(OPENAI_JSON=2))
    events = []
    path = tmp_path / "actual.wav"
    assert transcribe_file(SimpleNamespace(id="actual-model"), path, events.append, sdk=sdk) == " Pump 3 E42.\n"
    assert observed == [{"model": "actual-model", "filename": str(path), "language": "en", "temperature": 0.0}]
    assert events == [{"type": "final_transcript", "text": " Pump 3 E42.\n"}]
    stopped = threading.Event()
    stopped.set()
    with pytest.raises(VoiceUnavailable, match="before transcription"):
        transcribe_file(object(), path, events.append, cancel=stopped, sdk=sdk)
    assert len(observed) == 1
