"""Explicit, bounded on-device audio; importing this module opens no devices.

AudioSession/ItemQueue/Request contracts verified against Foundry-Local v2.1.0:
https://github.com/microsoft/Foundry-Local/tree/v2.1.0/sdk_v2/python/src/foundry_local_sdk
Manager initialization, licenses, model caching, EP registration and isolation
belong to human-approved setup, not this adapter.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
import importlib.util
import queue
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import ExitStack, closing
from pathlib import Path
from uuid import uuid4

SAMPLE_RATE = 16_000
CHANNELS = 1
FRAMES_PER_CHUNK = 1_600
CHUNK_BYTES = 3_200
SDK_VERSION = "2.1.0"
ASR_ALIAS = "nemotron-speech-streaming-en-0.6b"


class VoiceUnavailable(RuntimeError):
    """A prerequisite or owned audio operation is unavailable."""


def _outputs_path(path: Path) -> Path:
    from .model_manager import LocalRuntimeError, safe_output_path

    try:
        return safe_output_path(path)
    except LocalRuntimeError:
        raise VoiceUnavailable(
            "Voice cache requires an explicit OUTPUTS path without symlinks or junctions."
        ) from None


class Transcript:
    """SDK 2.1 has no segment ID; each utterance gets a stable numeric ID here."""

    def __init__(self):
        self._current = 0
        self._segments: dict[int, str] = {}
        self._final: set[int] = set()

    def update(self, text: str, *, final: bool, segment_id: int | None = None) -> dict:
        identifier = self._current if segment_id is None else segment_id
        if type(identifier) is not int or not 0 <= identifier < 128:
            raise VoiceUnavailable("Speech turn exceeded the segment limit.")
        if not isinstance(text, str) or len(text) > 16_000:
            raise VoiceUnavailable("Speech turn exceeded the transcript limit.")
        if identifier in self._final and not final:
            return self.event(identifier, True)
        self._segments[identifier] = text
        if len(self.text) > 16_000:
            raise VoiceUnavailable("Speech turn exceeded the transcript limit.")
        if final:
            self._final.add(identifier)
            self._current = max(self._current, identifier + 1)
        return self.event(identifier, final)

    @property
    def text(self) -> str:
        return " ".join(self._segments[key].strip() for key in sorted(self._segments)).strip()

    def event(self, identifier: int, final: bool) -> dict:
        return {
            "type": "transcript",
            "segment_id": identifier,
            "text": self._segments[identifier],
            "final": final,
            "transcript": self.text,
        }


class FoundryLocalAudioProvider:
    """Use an already-loaded native IModel; never initialize or download anything."""

    def __init__(
        self,
        model=None,
        *,
        registered_eps: Iterable[str] = (),
        cache_root: Path | None = None,
        offline_confirmed: bool = False,
        sdk=None,
    ):
        self.model = model
        self.registered_eps = frozenset(registered_eps)
        self.cache_root = cache_root
        self.offline_confirmed = offline_confirmed
        self._sdk = sdk
        self._request = None
        self._lock = threading.Lock()

    def availability(self) -> dict:
        reason = ""
        provider = None
        if not self.offline_confirmed:
            reason = "ASR offline isolation and local runtime setup have not been confirmed."
        elif self.model is None:
            reason = "No cached, loaded Foundry Local ASR model has been supplied."
        elif self.cache_root is None:
            reason = "ASR cache location inside OUTPUTS has not been confirmed."
        else:
            try:
                root = _outputs_path(self.cache_root)
                model_path = _outputs_path(Path(self.model.get_path()))
                if not model_path.is_relative_to(root):
                    reason = "ASR model is outside the approved cache."
                elif not self.model.is_cached or not model_path.is_dir():
                    reason = "ASR model is not cached. Human-approved setup is required."
                elif not self.model.is_loaded:
                    reason = "ASR model is not loaded. Human-approved setup is required."
                elif self.model.alias != ASR_ALIAS:
                    reason = "The loaded model is not the approved streaming ASR alias."
                else:
                    provider = self.model.info.runtime.execution_provider
                    if not provider or provider not in self.registered_eps:
                        reason = "The ASR execution provider has not been verified as registered."
            except (AttributeError, OSError, VoiceUnavailable):
                reason = "ASR cache, loaded model and execution provider cannot be verified."
        if not reason and self._sdk is None:
            try:
                version = importlib.metadata.version("foundry-local-sdk")
                if version != SDK_VERSION:
                    reason = f"Verified audio binding requires foundry-local-sdk=={SDK_VERSION}."
            except importlib.metadata.PackageNotFoundError:
                reason = f"foundry-local-sdk=={SDK_VERSION} is not installed in this environment."
        return {
            "ready": not reason,
            "reason": reason,
            "provider": provider,
            "model": getattr(self.model, "alias", None),
            "sdk_version": SDK_VERSION,
            "offline_confirmed": self.offline_confirmed,
        }

    def cancel(self) -> None:
        with self._lock:
            if self._request is not None:
                self._request.cancel()

    def transcribe(
        self,
        chunks: Iterable[bytes],
        emit: Callable[[dict], None],
        stop_event: threading.Event,
        cancel_event: threading.Event,
    ) -> None:
        status = self.availability()
        if not status["ready"]:
            raise VoiceUnavailable(status["reason"])
        sdk = self._sdk or importlib.import_module("foundry_local_sdk")
        transcript = Transcript()
        producer_errors: list[Exception] = []
        with sdk.AudioSession(self.model) as session, sdk.ItemQueue() as audio, sdk.Request() as req:
            req.add_item(
                sdk.AudioItem.create_format_descriptor(
                    "pcm", sample_rate=SAMPLE_RATE, channels=CHANNELS
                ),
                transfer_ownership=True,
            )
            req.add_item(audio, transfer_ownership=False)
            session.set_streaming(True)
            with self._lock:
                self._request = req

            def produce():
                try:
                    for chunk in chunks:
                        if stop_event.is_set() or cancel_event.is_set():
                            break
                        if not isinstance(chunk, bytes) or len(chunk) != CHUNK_BYTES:
                            raise VoiceUnavailable("Audio must be 100 ms of 16 kHz mono PCM16.")
                        deadline = time.monotonic() + 1
                        while audio.size >= 20:
                            if stop_event.is_set() or cancel_event.is_set():
                                return
                            if time.monotonic() >= deadline:
                                raise VoiceUnavailable("ASR input queue is full; capture stopped.")
                            time.sleep(0.01)
                        audio.push(sdk.BytesItem(chunk))
                except Exception as exc:  # noqa: BLE001 - native/capture failures cross a thread.
                    producer_errors.append(exc)
                    cancel_event.set()
                    req.cancel()
                finally:
                    audio.mark_finished()

            producer = threading.Thread(target=produce, name="field-voice-pcm", daemon=False)
            try:
                with session.process_streaming_request(req) as stream:
                    producer.start()
                    for item in stream:
                        try:
                            if cancel_event.is_set():
                                req.cancel()
                                break
                            if isinstance(item, sdk.SpeechSegmentItem):
                                emit(
                                    transcript.update(
                                        item.text, final=item.kind == sdk.SpeechSegmentKind.FINAL
                                    )
                                )
                        finally:
                            item._close()
                    if not cancel_event.is_set():
                        with stream.final_response as response:
                            result = next(
                                (it for it in response if isinstance(it, sdk.SpeechResultItem)),
                                None,
                            )
                            if result is None or not isinstance(result.text, str):
                                raise VoiceUnavailable("ASR did not return a final transcript.")
                            if len(result.text) > 16_000:
                                raise VoiceUnavailable("Speech turn exceeded the transcript limit.")
                            emit({"type": "final_transcript", "text": result.text.strip()})
            finally:
                stop_event.set()
                if producer.is_alive():
                    producer.join(timeout=5)
                with self._lock:
                    self._request = None
                if producer.is_alive():
                    req.cancel()
                    # Keep the request/queue alive until their owning producer has stopped.
                    producer.join()
            if producer_errors:
                raise VoiceUnavailable("Microphone or bounded PCM streaming failed.") from None


def capture_microphone(stop_event: threading.Event, *, explicit_action: bool = False, device: int | None = None):
    """The only real microphone entry point; never called during availability checks."""
    if explicit_action is not True:
        raise VoiceUnavailable("Microphone capture requires an explicit push-to-talk action.")
    import sounddevice

    audio: queue.Queue = queue.Queue(maxsize=8)
    failure = threading.Event()

    def captured(data, frames, timing, status):
        if stop_event.is_set():
            return
        if status or frames != FRAMES_PER_CHUNK:
            failure.set()
            stop_event.set()
            return
        try:
            audio.put_nowait(bytes(data))
        except queue.Full:
            failure.set()
            stop_event.set()

    with sounddevice.RawInputStream(
        samplerate=SAMPLE_RATE,
        channels=CHANNELS,
        dtype="int16",
        blocksize=FRAMES_PER_CHUNK,
        callback=captured,
        **({"device": device} if device is not None else {}),
    ):
        while True:
            if failure.is_set():
                raise VoiceUnavailable("Microphone overflow; capture stopped without substituting audio.")
            if stop_event.is_set():
                break
            try:
                chunk = audio.get(timeout=0.1)
            except queue.Empty:
                continue
            yield chunk


class VoiceAdapter:
    def __init__(
        self,
        provider: FoundryLocalAudioProvider | None = None,
        *,
        capture_factory=None,
        tts_factory=None,
        capture_approved: bool = False,
        playback_approved: bool = False,
        max_seconds: float = 30,
    ):
        if not 0 < max_seconds <= 30:
            raise ValueError("Voice turns must be bounded to at most 30 seconds.")
        self.provider = provider or FoundryLocalAudioProvider()
        self.capture_factory = capture_factory
        self.tts_factory = tts_factory
        self.capture_approved = capture_approved
        self.playback_approved = playback_approved
        self.max_seconds = max_seconds
        self._stop = threading.Event()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._tts_stop = threading.Event()
        self._tts_thread: threading.Thread | None = None
        self._observers: list[Callable[[dict], None]] = []
        self._observer_lock = threading.Lock()
        self._capture_operation: str | None = None

    def add_observer(self, observer: Callable[[dict], None]) -> Callable[[], None]:
        """Observe owned operation timing, never audio samples or transcript text."""
        if not callable(observer):
            raise TypeError("A callable voice timing observer is required.")
        with self._observer_lock:
            self._observers.append(observer)

        def unsubscribe():
            with self._observer_lock:
                if observer in self._observers:
                    self._observers.remove(observer)

        return unsubscribe

    def _notify(self, event: str, operation_id: str, **details) -> None:
        reading = {
            "event": event, "monotonic_ns": time.perf_counter_ns(),
            "operation_id": operation_id, **details,
        }
        with self._observer_lock:
            observers = tuple(self._observers)
        for observer in observers:
            try:
                observer(dict(reading))
            except (OSError, RuntimeError, TypeError, ValueError):
                raise VoiceUnavailable("Voice timing observer failed; measurement unavailable.") from None

    def availability(self) -> dict:
        status = dict(self.provider.availability())
        blockers = [status["reason"]] if status.get("reason") else []
        if not self.capture_approved:
            blockers.append("Human microphone approval has not been granted.")
        if self.capture_factory is None and importlib.util.find_spec("sounddevice") is None:
            blockers.append("sounddevice is not installed in this environment.")
        status.update(ready=not blockers, reason=" ".join(blockers), blockers=blockers)
        status["playback_ready"] = self.playback_approved and (
            self.tts_factory is not None or importlib.util.find_spec("pyttsx3") is not None
        )
        status["capture_active"] = self._thread is not None and self._thread.is_alive()
        return status

    async def stop(self, *, cancel: bool = False) -> None:
        self._stop.set()
        self._tts_stop.set()
        if cancel:
            self._cancel.set()
            self.provider.cancel()
        if self._capture_operation is not None:
            self._notify(
                "capture_stop_requested", self._capture_operation, cancelled=cancel,
            )

    async def stream_capture(self, *, explicit_action: bool = False):
        if explicit_action is not True:
            raise VoiceUnavailable("Push-to-talk requires an explicit user action.")
        status = self.availability()
        if not status["ready"]:
            raise VoiceUnavailable(status["reason"])
        if self._thread is not None or self._tts_thread is not None:
            raise VoiceUnavailable("Another owned audio operation is active.")
        self._stop.clear()
        self._cancel.clear()
        operation_id = uuid4().hex
        events: queue.Queue = queue.Queue(maxsize=32)
        finished = threading.Event()
        failure: list[Exception] = []

        def emit(event):
            while not self._cancel.is_set():
                try:
                    events.put(event, timeout=0.05)
                    return
                except queue.Full:
                    continue

        def worker():
            try:
                factory = self.capture_factory or capture_microphone

                def observed_chunks():
                    iterator = iter(factory(self._stop, explicit_action=True))
                    first = True
                    try:
                        for chunk in iterator:
                            if first:
                                self._notify("pcm_started", operation_id)
                                first = False
                            yield chunk
                    finally:
                        close = getattr(iterator, "close", None)
                        if callable(close):
                            close()

                with closing(observed_chunks()) as chunks:
                    self.provider.transcribe(chunks, emit, self._stop, self._cancel)
            except Exception as exc:  # noqa: BLE001 - native errors must reach the async owner safely.
                failure.append(exc)
            finally:
                finished.set()

        thread = threading.Thread(target=worker, name="field-voice-asr", daemon=False)
        self._thread = thread
        deadline = time.monotonic() + self.max_seconds
        try:
            self._notify("capture_requested", operation_id)
            self._capture_operation = operation_id
            thread.start()
            while not finished.is_set() or not events.empty():
                now = time.monotonic()
                if now >= deadline:
                    self._stop.set()
                if now >= deadline + 10:
                    raise VoiceUnavailable("ASR finalization timed out.")
                try:
                    event = events.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(0.01)
                    continue
                if event.get("type") == "final_transcript":
                    self._notify("transcript_final", operation_id)
                yield event
            if failure:
                raise VoiceUnavailable("Local audio failed; verify cache, provider and microphone.") from None
        finally:
            self._stop.set()
            self._cancel.set()
            self.provider.cancel()
            if thread.ident is not None:
                await asyncio.to_thread(thread.join, 10)
            if not thread.is_alive():
                self._thread = None
                self._capture_operation = None
            else:
                raise VoiceUnavailable("Owned audio cleanup is incomplete; restart is blocked.")

    async def speak(self, text: str, *, explicit_action: bool = False) -> None:
        """Explicit local pyttsx3 playback; engine creation and teardown share a thread."""
        if explicit_action is not True or not self.availability()["playback_ready"]:
            raise VoiceUnavailable("Spoken playback requires human approval and an explicit action.")
        if not isinstance(text, str) or not text.strip() or len(text) > 16_000:
            raise VoiceUnavailable("Spoken text is empty or exceeds the turn limit.")
        if self._thread is not None or self._tts_thread is not None:
            raise VoiceUnavailable("Another owned audio operation is active.")
        self._tts_stop.clear()
        failures: list[Exception] = []
        operation_id = uuid4().hex
        with self._observer_lock:
            observed = bool(self._observers)

        def playback():
            try:
                with ExitStack() as cleanup:
                    factory = self.tts_factory
                    if factory is None:
                        factory = importlib.import_module("pyttsx3").init
                    engine = factory()
                    stopped = False

                    def stop_engine():
                        nonlocal stopped
                        if not stopped:
                            stopped = True
                            engine.stop()

                    cleanup.callback(stop_engine)

                    def failed(name, exception):
                        failures.append(VoiceUnavailable("Native speech engine failed."))
                        self._tts_stop.set()

                    token = engine.connect("error", failed)
                    cleanup.callback(engine.disconnect, token)
                    if observed:
                        onset_reported = False
                        onset_lock = threading.Lock()

                        def started(name, location, length):
                            nonlocal onset_reported
                            try:
                                if (
                                    type(location) is not int or location < 0
                                    or type(length) is not int or length < 0
                                ):
                                    raise VoiceUnavailable("Invalid native word timing signal.")
                                # SAPI also maps StartStream to started-word with a
                                # zero length. Wait for the first actual word boundary.
                                if length == 0:
                                    return
                                with onset_lock:
                                    if onset_reported:
                                        return
                                    onset_reported = True
                                self._notify(
                                    "tts_started", operation_id,
                                    measurement_source="pyttsx3.started-word",
                                    word_position=location, word_length=length,
                                )
                            except Exception as error:  # noqa: BLE001 - pyttsx3 swallows callbacks.
                                failures.append(error)
                                self._tts_stop.set()

                        def finished(name, completed):
                            try:
                                if type(completed) is not bool:
                                    raise VoiceUnavailable("Invalid native playback completion signal.")
                                self._notify(
                                    "tts_finished" if completed else "tts_cancelled", operation_id,
                                    measurement_source="pyttsx3.finished-utterance",
                                    completed=completed,
                                )
                            except Exception as error:  # noqa: BLE001 - surface callback failures.
                                failures.append(error)
                                self._tts_stop.set()

                        for topic, callback in (
                            ("started-word", started), ("finished-utterance", finished),
                        ):
                            token = engine.connect(topic, callback)
                            cleanup.callback(engine.disconnect, token)
                    engine.say(text)
                    engine.startLoop(False)
                    cleanup.callback(engine.endLoop)
                    cleanup.callback(stop_engine)
                    deadline = time.monotonic() + 120
                    while engine.isBusy() and not self._tts_stop.is_set():
                        if time.monotonic() >= deadline:
                            raise VoiceUnavailable("Spoken playback timed out.")
                        engine.iterate()
                        time.sleep(0.01)
                    if self._tts_stop.is_set():
                        self._notify("tts_cancelled", operation_id)
            except Exception as exc:  # noqa: BLE001 - driver failures cross the owned playback thread.
                failures.append(exc)

        thread = threading.Thread(target=playback, name="field-voice-tts", daemon=False)
        self._tts_thread = thread
        try:
            self._notify("tts_requested", operation_id)
            thread.start()
            while thread.is_alive():
                await asyncio.sleep(0.02)
            if failures:
                raise VoiceUnavailable("Local spoken playback failed.") from None
        finally:
            self._tts_stop.set()
            if thread.ident is not None:
                await asyncio.to_thread(thread.join, 10)
            if not thread.is_alive():
                self._tts_thread = None
            else:
                raise VoiceUnavailable("Owned playback cleanup is incomplete; restart is blocked.")

    async def close(self) -> None:
        await self.stop(cancel=True)
        for thread in (self._thread, self._tts_thread):
            if thread is not None:
                await asyncio.to_thread(thread.join, 10)
                if thread.is_alive():
                    raise VoiceUnavailable("Owned audio cleanup is incomplete.")
