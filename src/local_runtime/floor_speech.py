"""Opt-in bounded record/release speech; never opens a microphone at import."""

from __future__ import annotations

import threading
import time
import wave
from contextlib import aclosing, nullcontext
from uuid import uuid4

from .voice import CHUNK_BYTES, SAMPLE_RATE, VoiceAdapter, VoiceUnavailable


class SpeechPreviews:
    def __init__(self):
        self._values = {}

    def issue(self, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 8000:
            raise VoiceUnavailable("Invalid bounded speech preview.")
        now = time.monotonic()
        self._values = {key: value for key, value in self._values.items() if now - value[1] < 600}
        if len(self._values) >= 16:
            del self._values[next(iter(self._values))]
        identity = uuid4().hex
        self._values[identity] = (text, now)
        return identity

    def validate(self, identity, text, *, consume=False):
        value = self._values.get(identity) if isinstance(identity, str) else None
        if value is None or time.monotonic() - value[1] >= 600:
            raise VoiceUnavailable("Speech preview expired. Capture again or edit/type the question.")
        if value[0] != text:
            raise VoiceUnavailable("Speech preview text changed; submit the edited text as a typed question.")
        if consume:
            del self._values[identity]
        return value[0]


class BufferedSpeechProvider:
    def __init__(self, owner, audio_directory):
        self.owner = owner
        self.audio_directory = audio_directory
        self._active_cancel = None
        self._lock = threading.Lock()

    def availability(self):
        return self.owner.observed_status()

    def cancel(self):
        with self._lock:
            if self._active_cancel is not None:
                self._active_cancel.set()

    def transcribe(self, chunks, emit, stop_event, cancel_event):
        if not self.availability()["ready"]:
            raise VoiceUnavailable(self.availability()["reason"])
        with self._lock:
            self._active_cancel = cancel_event
        try:
            emit({"type": "capture_started"})
            pcm = bytearray()
            for chunk in chunks:
                if cancel_event.is_set():
                    raise VoiceUnavailable("Microphone capture cancelled; no transcript accepted.")
                if not isinstance(chunk, bytes) or len(chunk) != CHUNK_BYTES:
                    raise VoiceUnavailable("Microphone must supply bounded 100 ms PCM16 frames.")
                if len(pcm) + len(chunk) > SAMPLE_RATE * 2 * 30:
                    raise VoiceUnavailable("Microphone recording exceeded 30 seconds; stopped without truncation.")
                if not pcm:
                    emit({"type": "recording"})
                pcm.extend(chunk)
            if cancel_event.is_set() or not pcm:
                raise VoiceUnavailable("No complete microphone audio was recorded.")
            emit({"type": "transcribing"})
            self.audio_directory.mkdir(parents=True, exist_ok=True)
            path = self.audio_directory / ("capture-" + uuid4().hex + ".wav")
            with path.open("xb") as handle, wave.open(handle, "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(SAMPLE_RATE)
                audio.writeframes(pcm)
            value = self.owner.transcribe(path, cancel=cancel_event)
            text = value.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > 8000:
                raise VoiceUnavailable("Speech transcript is empty or outside the floor question limit.")
            if cancel_event.is_set():
                raise VoiceUnavailable("Transcription cancelled; no final accepted.")
            emit({"type": "final_transcript", "text": text, "model": value["model_id"],
                  "provider": value["provider"], "asr_request_id": value["request_id"],
                  "unchanged_sdk_result": True})
        finally:
            with self._lock:
                self._active_cancel = None


class FloorVoiceAdapter(VoiceAdapter):
    def __init__(self, provider, *, capture_factory=None, telemetry=None):
        super().__init__(provider, capture_factory=capture_factory, capture_approved=True, playback_approved=False)
        self.telemetry = telemetry
        self.session_id = uuid4().hex

    async def stream_capture(self, *, explicit_action=False):
        status = self.provider.availability()
        context = self.telemetry.turn(self.session_id, model_name=status.get("model")) if self.telemetry else nullcontext()
        span_context = nullcontext()
        if self.telemetry:
            from opentelemetry import trace

            span_context = trace.get_tracer(__name__).start_as_current_span("transcribe_audio " + str(status.get("model")), attributes={
                "gen_ai.operation.name": "transcription", "gen_ai.provider.name": "foundry_local",
                "contoso.audio.provider": status.get("provider") or "not_reported",
                "contoso.audio.mode": "record_then_transcribe"})
        with context, span_context as span:
            async with aclosing(super().stream_capture(explicit_action=explicit_action)) as updates:
                async for event in updates:
                    if span is not None and event.get("type") == "final_transcript":
                        span.set_attribute("contoso.audio.transcript_characters", len(event["text"]))
                    yield event


def floor_voice_adapter(owner, audio_directory, *, capture_factory=None, telemetry=None):
    return FloorVoiceAdapter(BufferedSpeechProvider(owner, audio_directory), capture_factory=capture_factory, telemetry=telemetry)
