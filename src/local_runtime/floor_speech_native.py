"""SDK-2.5 PCM transcription. No devices, model loads or downloads at import."""

from __future__ import annotations

import json
import threading
import time
import wave
from pathlib import Path

from .voice import CHUNK_BYTES, SAMPLE_RATE, VoiceUnavailable


def transcribe_file(model, path, emit, *, cancel=None, sdk=None):
    if cancel is not None and cancel.is_set():
        raise VoiceUnavailable("File ASR was cancelled before transcription.")
    if sdk is None:
        import foundry_local_sdk as sdk

    payload = {"model": model.id, "filename": str(path), "language": "en", "temperature": 0.0}
    with sdk.AudioSession(model) as session, sdk.Request() as request:
        request.add_item(sdk.TextItem(json.dumps(payload), sdk.TextItemType.OPENAI_JSON))
        with session.process_request(request, cancel_event=cancel) as response:
            value = json.loads(response.get_item(0).text)
    text = value.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > 16_000:
        raise VoiceUnavailable("File ASR did not return a bounded authoritative text field.")
    if cancel is not None and cancel.is_set():
        raise VoiceUnavailable("File ASR was cancelled; no transcript accepted.")
    emit({"type": "final_transcript", "text": text})
    return text


def wave_chunks(path: Path, *, realtime=False):
    with wave.open(str(path), "rb") as audio:
        if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth(), audio.getcomptype()) != (SAMPLE_RATE, 1, 2, "NONE"):
            raise VoiceUnavailable("Speech fixture must be uncompressed 16 kHz mono PCM16.")
        if not 0 < audio.getnframes() <= SAMPLE_RATE * 30:
            raise VoiceUnavailable("Speech fixture must contain at most 30 seconds of audio.")
        while chunk := audio.readframes(SAMPLE_RATE // 10):
            yield chunk.ljust(CHUNK_BYTES, b"\x00")
            if realtime:
                time.sleep(.1)


def transcribe_pcm(model, chunks, emit, *, stop=None, cancel=None, sdk=None):
    if sdk is None:
        import foundry_local_sdk as sdk

    stop = stop if stop is not None else threading.Event()
    cancel = cancel if cancel is not None else threading.Event()
    failures = []
    final_text = None
    with sdk.AudioSession(model) as session, sdk.ItemQueue() as queue, sdk.Request() as request:
        request.add_item(sdk.AudioItem.create_format_descriptor("pcm", sample_rate=SAMPLE_RATE, channels=1), transfer_ownership=True)
        request.add_item(queue, transfer_ownership=False)
        session.set_streaming(True)

        def produce():
            try:
                for chunk in chunks:
                    if cancel.is_set() or stop.is_set():
                        break
                    if not isinstance(chunk, bytes) or len(chunk) != CHUNK_BYTES:
                        raise VoiceUnavailable("ASR requires exact 100 ms PCM16 chunks.")
                    until = time.monotonic() + 2
                    while queue.size >= 20:
                        if cancel.is_set() or stop.is_set():
                            return
                        if time.monotonic() > until:
                            raise VoiceUnavailable("Bounded ASR input queue stalled; no audio was silently dropped.")
                        time.sleep(.01)
                    queue.push(sdk.BytesItem(chunk))
            except Exception as error:  # noqa: BLE001 - producer failures must cross the owned thread.
                failures.append(error)
                cancel.set()
                request.cancel()
            finally:
                queue.mark_finished()

        producer = threading.Thread(target=produce, name="floor-speech-pcm", daemon=False)
        segment = 0
        try:
            with session.process_streaming_request(request, cancel_event=cancel) as stream:
                producer.start()
                for item in stream:
                    try:
                        if isinstance(item, sdk.SpeechSegmentItem):
                            final = item.kind == sdk.SpeechSegmentKind.FINAL
                            emit({"type": "transcript", "segment_id": segment,
                                  "text": item.text, "final": final})
                            if final:
                                segment += 1
                    finally:
                        item._close()
                with stream.final_response as response:
                    results = [item for item in response if isinstance(item, sdk.SpeechResultItem)]
                    if len(results) != 1:
                        raise VoiceUnavailable("ASR did not return one authoritative SpeechResultItem.")
                    final_text = results[0].text
        finally:
            stop.set()
            if producer.ident is not None:
                producer.join(timeout=5)
            if producer.is_alive():
                cancel.set()
                request.cancel()
                producer.join(timeout=5)
                if producer.is_alive():
                    raise VoiceUnavailable("Owned PCM producer did not stop; worker shutdown required.")
        if failures:
            raise VoiceUnavailable("PCM producer failed: " + type(failures[0]).__name__) from failures[0]
        if cancel.is_set():
            raise VoiceUnavailable("Speech transcription was cancelled; no final transcript accepted.")
        if not isinstance(final_text, str) or not final_text.strip() or len(final_text) > 16_000:
            raise VoiceUnavailable("ASR final transcript is empty or outside its bound.")
        emit({"type": "final_transcript", "text": final_text})
        return final_text
