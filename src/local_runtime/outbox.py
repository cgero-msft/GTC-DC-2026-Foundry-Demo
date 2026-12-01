"""Durable enqueueing only; delivery and state transitions belong to Phase 9."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_KINDS = frozenset({"order_parts", "schedule_crew", "cloud_review"})


def new_ulid() -> str:
    """Encode the 48-bit millisecond timestamp and 80 random bits as a ULID."""
    timestamp = time.time_ns() // 1_000_000
    value = (timestamp << 80) | secrets.randbits(80)
    return "".join(_CROCKFORD[(value >> shift) & 31] for shift in range(125, -1, -5))


def ensure_schema(connection: sqlite3.Connection) -> None:
    """Create the SPEC §3.5 table without committing the caller's transaction."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS outbox (
            outbox_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            kind TEXT NOT NULL,
            payload TEXT NOT NULL,
            session_id TEXT,
            trace_id TEXT,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            result TEXT
        )
        """
    )


def enqueue(
    connection: sqlite3.Connection,
    kind: str,
    payload: dict,
    *,
    session_id: str | None = None,
    trace_id: str | None = None,
) -> str:
    """Insert a queued action inside an existing caller-owned transaction."""
    if not connection.in_transaction:
        raise ValueError("enqueue requires an active caller transaction")
    if kind not in _KINDS:
        raise ValueError("Unsupported outbox kind")
    arguments = {key: value for key, value in payload.items() if key != "idempotency_key"}
    encoded = json.dumps(
        arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    outbox_id = new_ulid()
    connection.execute(
        """
        INSERT INTO outbox (
            outbox_id, created_at, kind, payload, session_id, trace_id, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            outbox_id,
            datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            kind,
            encoded,
            session_id,
            trace_id,
            "queued",
        ),
    )
    return outbox_id


def list_items(db_path: Path) -> list[dict]:
    """Read committed items, decoding their JSON payload and optional result."""
    with closing(
        sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    ) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute("SELECT * FROM outbox ORDER BY created_at, outbox_id").fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["payload"] = json.loads(item["payload"])
        if item["result"] is not None:
            item["result"] = json.loads(item["result"])
        items.append(item)
    return items
