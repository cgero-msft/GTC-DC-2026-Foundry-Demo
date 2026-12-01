"""Per-exporter ingestion evidence and explicit process-local outage simulation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from azure.core.exceptions import ServiceRequestError
from azure.core.pipeline.transport import HttpTransport, RequestsTransport


def sanitized_body(value: str, private_values: tuple[str, ...]) -> str:
    for private in sorted((item for item in private_values if item), key=len, reverse=True):
        value = value.replace(private, "[REDACTED]")
    value = re.sub(r"(?i)Bearer\s+\S+", "Bearer [REDACTED]", value)
    value = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "[TOKEN]", value)
    value = re.sub(r"(?i)\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", "[GUID]", value)
    return value


class ObservedIngestionTransport(HttpTransport):
    def __init__(self, path: Path, *, private_values: tuple[str, ...] = (), inner=None):
        self.path = Path(path)
        self.inner = inner if inner is not None else RequestsTransport()
        self.private_values = private_values
        self.phase = "initial_export"
        self.blocked = False
        self.denied = False
        self._lock = threading.RLock()

    def set_phase(self, phase: str, *, blocked: bool) -> None:
        if not isinstance(phase, str) or not re.fullmatch(r"[a-z0-9_-]{1,80}", phase):
            raise ValueError("Invalid ingestion observation phase")
        with self._lock:
            self.phase, self.blocked = phase, blocked
            self._record({"event": "phase", "blocked": blocked})

    def _record(self, row: dict) -> None:
        with self._lock:
            row = {"at": datetime.now(UTC).isoformat(), "phase": self.phase,
                   "credential_class": "DefaultAzureCredential", "selected_chain_member": "not_observed", **row}
            with self.path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(row, separators=(",", ":")) + "\n")
                stream.flush()
                os.fsync(stream.fileno())

    def open(self):
        return self.inner.open()

    def close(self):
        return self.inner.close()

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *args):
        self.close()

    def send(self, request, **kwargs):
        with self._lock:
            if self.blocked or self.denied:
                self._record({"event": "not_sent", "reason": "denial_latched" if self.denied else "simulated_outage"})
                raise ServiceRequestError("Explicit process-local ingestion transport block; no request sent")
            host = urlsplit(request.url).hostname or ""
            try:
                response = self.inner.send(request, **kwargs)
            except ServiceRequestError as error:
                self._record({"event": "transport_error", "error_type": type(error).__name__})
                raise
            body = response.text()
            self.denied = response.status_code in {401, 403}
            self._record({"event": "response", "status": response.status_code,
                          "target_sha256": hashlib.sha256(host.encode()).hexdigest(),
                          "body": sanitized_body(body, self.private_values), "body_complete": True,
                          "denial_latched": self.denied})
            return response
