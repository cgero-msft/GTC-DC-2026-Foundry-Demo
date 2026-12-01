"""Local review receipts only; no dispatch, cloud identity, or status transitions."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from .manuals import PROJECT_ROOT, LocalToolError, local_path
from .outbox import enqueue, ensure_schema


def local_outbox_directory() -> Path:
    return local_path(
        Path(os.environ.get("OUTBOX_DIR", PROJECT_ROOT / "data" / "cache" / "outbox")),
        directory=True,
    )


def _text(value: object, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise LocalToolError("invalid_arguments", f"{field} must be bounded, nonempty text.")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise LocalToolError("invalid_arguments", f"{field} must contain valid Unicode.") from None
    if size > limit or "\0" in value:
        raise LocalToolError("invalid_arguments", f"{field} exceeds its text bound.")
    return value


def queue_for_cloud_review(
    question: str,
    local_answer: str,
    reason: str,
    asset_id: str | None = None,
) -> dict:
    """Durably queue LOW-confidence offline evidence; no cloud request is made.

    Args:
        question: The diagnostic question, at most 4096 UTF-8 bytes.
        local_answer: Safe best-effort answer with collected evidence and citations,
            at most 12288 UTF-8 bytes. This is not a confirmed cloud diagnosis.
        reason: Why review is needed, at most 2048 UTF-8 bytes.
        asset_id: Exact tool-derived asset identifier when known; never invent an ID.

    Returns:
        status "queued" and the original ULID outbox_id. Identical inputs replay the
        same receipt, including after restart. Delivery belongs to Phase 9.
    """
    payload = {
        "asset_id": _text(asset_id, "asset_id", 256) if asset_id is not None else None,
        "question": _text(question, "question", 4096),
        "evidence": json.dumps(
            {
                "local_answer": _text(local_answer, "local_answer", 12288),
                "reason": _text(reason, "reason", 2048),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ),
    }
    request = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    key = hashlib.sha256(request.encode("utf-8")).hexdigest()
    directory = local_outbox_directory()
    path = local_path(directory / "outbox.db")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=2, isolation_level=None)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            ensure_schema(db)
            db.execute(
                'CREATE TABLE IF NOT EXISTS idempotency ('
                '"PartitionKey" TEXT NOT NULL, "RowKey" TEXT NOT NULL, '
                '"request" TEXT NOT NULL, "result" TEXT NOT NULL, '
                '"created_at" TEXT NOT NULL, PRIMARY KEY ("PartitionKey", "RowKey"))'
            )
            row = db.execute(
                'SELECT request, result FROM idempotency WHERE "PartitionKey"=? AND "RowKey"=?',
                ("cloud_review", key),
            ).fetchone()
            if row is not None:
                if row[0] != request:
                    raise LocalToolError("idempotency_conflict", "The review receipt conflicts.")
                return json.loads(row[1])
            outbox_id = enqueue(db, "cloud_review", payload)
            result = {"status": "queued", "outbox_id": outbox_id}
            db.execute(
                'INSERT INTO idempotency '
                '("PartitionKey", "RowKey", request, result, created_at) '
                'SELECT ?, ?, ?, ?, created_at FROM outbox WHERE outbox_id=?',
                ("cloud_review", key, request, json.dumps(result), outbox_id),
            )
            return result
    except (OSError, sqlite3.Error, json.JSONDecodeError):
        raise LocalToolError(
            "storage_error", "The review could not be durably queued."
        ) from None
