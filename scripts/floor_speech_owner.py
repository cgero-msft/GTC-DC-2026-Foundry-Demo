"""Creation-bound speech process using the unchanged qualified floor guards."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from uuid import uuid4

from local_runtime.voice import VoiceUnavailable
from scripts.floor_proof import ROOT, OwnedServer

SPEECH_VARIANT = "openai-whisper-small-generic-cpu:4"


class OwnedSpeech(OwnedServer):
    def __init__(self, sdk_root, directory, variant=SPEECH_VARIANT):
        super().__init__(sdk_root, directory, variant)
        self.speech_ready = None
        self.request_lock = threading.Lock()

    def start(self):
        self.preload_memory()
        self.log = (self.directory / "worker-stdio.log").open("x", encoding="utf-8")
        self.process = subprocess.Popen([
            str(self.sdk_root / ".venv" / "Scripts" / "python.exe"), "-B",
            str(ROOT / "scripts" / "floor_speech_worker.py"), "--sdk-root", str(self.sdk_root),
            "--directory", str(self.directory), "--variant", self.variant,
        ], cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            stdin=subprocess.PIPE, stdout=self.log, stderr=self.log, text=True, encoding="utf-8")
        self.track()
        self.thread = threading.Thread(target=self.monitor, daemon=True)
        self.thread.start()
        self.send({"action": "start"})
        until = time.monotonic() + 120
        while not (self.directory / "ready.json").exists():
            if self.process.poll() is not None or self.unsafe or time.monotonic() > until:
                raise VoiceUnavailable("Owned speech worker did not become ready; inspect its preserved error/memory.")
            self.done.wait(.05)
        self.speech_ready = json.loads((self.directory / "ready.json").read_text("utf-8"))
        ping = self.request("ping", timeout=5)
        if ping["model_id"] != self.variant or ping["loaded"] != [self.variant]:
            raise VoiceUnavailable("Speech worker/model health identity mismatch.")
        self.sample()
        if self.unsafe:
            raise VoiceUnavailable("Memory protection stopped speech after load.")
        return self.speech_ready

    def observed_status(self):
        reason = ""
        if self.unsafe:
            reason = "Speech stopped by memory protection (" + ", ".join(self.unsafe) + "). No automatic restart."
        elif self.done.is_set() or self.process is None or self.process.poll() is not None or not self.speech_ready:
            reason = "The owned speech worker is not running. No automatic restart."
        model = self.speech_ready["model"] if self.speech_ready else {}
        return {"ready": not reason, "reason": reason, "model": model.get("id"),
                "alias": model.get("alias"),
                "provider": (model.get("runtime") or {}).get("execution_provider"),
                "catalog_size_mb": model.get("file_size_mb"), "mode": "record_then_transcribe"}

    def request(self, action, *, wav=None, cancel=None, timeout=30):
        with self.request_lock:
            status = self.observed_status()
            if not status["ready"]:
                raise VoiceUnavailable(status["reason"])
            identity = uuid4().hex
            self.send({"action": action, "request_id": identity, **({"wav": str(wav)} if wav is not None else {})})
            reply = self.directory / ("reply-" + identity + ".json")
            until = time.monotonic() + timeout
            cancellation_sent = False
            while not reply.exists():
                if cancel is not None and cancel.is_set() and not cancellation_sent:
                    self.send({"action": "cancel", "request_id": identity})
                    cancellation_sent = True
                if not self.observed_status()["ready"]:
                    raise VoiceUnavailable(self.observed_status()["reason"])
                if time.monotonic() > until:
                    self.send({"action": "cancel", "request_id": identity})
                    raise VoiceUnavailable("Owned speech request timed out; no substitute transcript.")
                time.sleep(.025)
            value = json.loads(reply.read_text("utf-8"))
            if value["request_id"] != identity or not value.get("ok"):
                raise VoiceUnavailable("Native speech failed: " + value.get("error_type", "identity_mismatch"))
            if cancel is not None and cancel.is_set():
                raise VoiceUnavailable("Speech request cancelled; transcript not accepted.")
            return value

    def transcribe(self, wav, *, cancel=None):
        return self.request("transcribe", wav=wav, cancel=cancel)
