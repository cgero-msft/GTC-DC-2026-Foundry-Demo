"""Durable span identities and conservative exporter delivery observations."""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

_TRACE = re.compile(r"[0-9a-f]{32}")
_SPAN = re.compile(r"[0-9a-f]{16}")


class SpanLedgerError(RuntimeError):
    pass


def envelope_identity(envelope) -> tuple[str, str] | None:
    value = envelope if isinstance(envelope, dict) else envelope.as_dict()
    trace_id = value.get("tags", {}).get("ai.operation.id")
    span_id = value.get("data", {}).get("baseData", {}).get("id")
    if (
        isinstance(trace_id, str) and _TRACE.fullmatch(trace_id)
        and isinstance(span_id, str) and _SPAN.fullmatch(span_id)
    ):
        return trace_id, span_id
    return None


class SpanLedger:
    def __init__(self, path: Path, storage_directory: Path):
        self.path = Path(path)
        self.sent_path = self.path.with_suffix(".sent.jsonl")
        self.storage_errors_path = self.path.with_suffix(".cache-errors.jsonl")
        self.storage_directory = Path(storage_directory)
        self._lock = threading.RLock()
        self.error: str | None = None
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _append(self, path: Path, record: dict) -> None:
        try:
            with path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(record, separators=(",", ":")) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        except OSError:
            self.error = "ledger_write_failed"
            raise SpanLedgerError("Span ledger write failed; delivery counts are unverified.") from None

    def _read(self, path: Path) -> dict[tuple[str, str], dict]:
        if not path.exists():
            return {}
        try:
            with path.open(encoding="utf-8") as stream:
                rows = [json.loads(line) for line in stream]
            if any(
                not isinstance(row, dict)
                or not isinstance(row.get("trace_id"), str)
                or not _TRACE.fullmatch(row["trace_id"])
                or not isinstance(row.get("span_id"), str)
                or not _SPAN.fullmatch(row["span_id"])
                for row in rows
            ):
                raise ValueError("Invalid span identity")
            return {(row["trace_id"], row["span_id"]): row for row in rows}
        except (OSError, ValueError):
            self.error = "ledger_read_failed"
            raise SpanLedgerError("Span ledger is unreadable; delivery counts are unverified.") from None

    def finished(self, span) -> None:
        context = span.get_span_context()
        name = span.name
        if not isinstance(name, str) or not name or len(name) > 512 or any(
            ord(char) < 32 for char in name
        ):
            raise SpanLedgerError("Invalid finished-span name.")
        record = {
            "trace_id": f"{context.trace_id:032x}",
            "span_id": f"{context.span_id:016x}",
            "name": name,
            "start_time_ns": span.start_time,
        }
        if not context.is_valid or type(span.start_time) is not int:
            raise SpanLedgerError("Invalid finished-span context.")
        with self._lock:
            self._append(self.path, record)

    def accepted(self, identities: list[tuple[str, str]]) -> None:
        with self._lock:
            known = self._read(self.path)
            sent = self._read(self.sent_path)
            for identity in identities:
                if identity in known and identity not in sent:
                    record = {"trace_id": identity[0], "span_id": identity[1]}
                    self._append(self.sent_path, record)
                    sent[identity] = record

    def status(self, *, include_persisted_identities: bool = False, agent_only: bool = False) -> dict:
        with self._lock:
            known = self._read(self.path)
            sent = set(self._read(self.sent_path)) & set(known)
            stored: set[tuple[str, str]] = set()
            files, errors, raced = 0, 0, False
            for path in self.storage_directory.glob("*.blob*"):
                if path.name.endswith(".tmp") or not path.is_file():
                    continue
                try:
                    with path.open(encoding="utf-8") as stream:
                        for line in stream:
                            identity = envelope_identity(json.loads(line))
                            if identity in known and identity not in sent:
                                stored.add(identity)
                    files += 1
                except FileNotFoundError:
                    raced = True
                except (OSError, ValueError, AttributeError, TypeError):
                    errors += 1
            failed = set(self._read(self.storage_errors_path)) & set(known)
            unpersisted = failed - sent - stored
            result = {
                "recorded_spans": len(known), "sent_spans": len(sent),
                "stored_spans": len(stored) if not errors else None,
                "pending_spans": len(set(known) - sent), "cache_files": files,
                "cache_read_errors": errors, "cache_snapshot_raced": raced,
                "ledger_error": self.error,
                "storage_error": "retry_batch_not_persisted" if unpersisted else None,
                "unpersisted_retry_spans": len(unpersisted),
                "sent_means": "Exporter confirmed acceptance, not portal ingestion.",
            }
            scope = set(known)
            if agent_only:
                scope = {identity for identity, row in known.items() if isinstance(row.get("name"), str)
                         and (row["name"] in {"invoke_agent", "chat", "execute_tool"}
                              or row["name"].startswith(("invoke_agent ", "chat ", "execute_tool ")))}
                result.update(recorded_spans=len(scope), sent_spans=len(sent & scope),
                              stored_spans=len(stored & scope) if not errors else None,
                              pending_spans=len(scope - sent), count_scope="local_agent_records")
            if include_persisted_identities:
                result["persisted_identities"] = sorted((sent | stored) & scope)
            return result

    def verify_retry_cache(self, identities: list[tuple[str, str]]) -> None:
        with self._lock:
            relevant = set(identities) & set(self._read(self.path))
            state = self.status(include_persisted_identities=True)
            missing = relevant - set(state["persisted_identities"])
            recorded = set(self._read(self.storage_errors_path))
            for trace_id, span_id in sorted(missing - recorded):
                self._append(self.storage_errors_path, {"trace_id": trace_id, "span_id": span_id,
                                                       "reason": "retry_batch_not_persisted"})
            if missing:
                raise SpanLedgerError("Unaccepted telemetry is absent from the SDK cache; delivery is unverified.")

    def records(self) -> list[dict]:
        with self._lock:
            return list(self._read(self.path).values())


def observed_exporter_type(base):
    class ObservedExporter(base):
        def __init__(self, *, span_ledger: SpanLedger, **kwargs):
            self.span_ledger = span_ledger
            super().__init__(**kwargs)

        def _transmit(self, envelopes, _skip_rate_limit=False):
            from azure.monitor.opentelemetry.exporter.export._base import ExportResult

            identities = [
                identity for envelope in envelopes
                if (identity := envelope_identity(envelope)) is not None
            ]
            result = super()._transmit(envelopes, _skip_rate_limit=_skip_rate_limit)
            if result == ExportResult.SUCCESS:
                self.span_ledger.accepted(identities)
            return result

        def _handle_transmit_from_storage(self, envelopes, result):
            from azure.monitor.opentelemetry.exporter.export._base import ExportResult

            super()._handle_transmit_from_storage(envelopes, result)
            if result == ExportResult.FAILED_RETRYABLE:
                self.span_ledger.verify_retry_cache([
                    identity for envelope in envelopes
                    if (identity := envelope_identity(envelope)) is not None
                ])

    return ObservedExporter
