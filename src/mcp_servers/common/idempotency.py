"""Atomic replay, execution overlays, and enqueueing in the local outbox database."""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from local_runtime.outbox import enqueue, ensure_schema, new_ulid

from .models import ToolError


def _json(value: dict) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _timestamp() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _identity(tool_name: str, idempotency_key: str) -> None:
    if not isinstance(tool_name, str) or not tool_name.strip():
        raise ToolError("invalid_arguments", "A nonempty tool name is required.")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ToolError("invalid_arguments", "A nonempty idempotency key is required.")


class WriteStore:
    """All mutable state lives here, never in the read-only Phase 1 snapshot.

    Connections are scoped to each operation, so instances can be shared across
    threads and independent tool-server processes can use the same database.
    """

    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)
        if self.database_path.name != "outbox.db":
            raise ValueError("WriteStore requires the configured outbox.db path")
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            ensure_schema(connection)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS idempotency (
                    "PartitionKey" TEXT NOT NULL,
                    "RowKey" TEXT NOT NULL,
                    "request" TEXT NOT NULL,
                    "result" TEXT NOT NULL,
                    "created_at" TEXT NOT NULL,
                    PRIMARY KEY ("PartitionKey", "RowKey")
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    po_number TEXT PRIMARY KEY,
                    request TEXT NOT NULL,
                    result TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schedule (
                    date TEXT PRIMARY KEY,
                    result TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.database_path, timeout=30, isolation_level=None)

    @staticmethod
    def _replay(
        connection: sqlite3.Connection, tool_name: str, idempotency_key: str, request: str
    ) -> dict | None:
        row = connection.execute(
            'SELECT "request", "result" FROM idempotency WHERE "PartitionKey" = ? AND "RowKey" = ?',
            (tool_name, idempotency_key),
        ).fetchone()
        if row is None:
            return None
        if _json(json.loads(row[0])) != request:
            raise ToolError(
                "idempotency_conflict",
                "This idempotency key was already used with different arguments.",
            )
        return json.loads(row[1])

    def replay(self, tool_name: str, idempotency_key: str, payload: dict) -> dict | None:
        _identity(tool_name, idempotency_key)
        request = _json(payload)
        with closing(self._connect()) as connection:
            return self._replay(connection, tool_name, idempotency_key, request)

    def execute(
        self,
        tool_name: str,
        idempotency_key: str,
        payload: dict,
        operation: Callable[[sqlite3.Connection], dict],
    ) -> dict:
        """Commit an effect and its complete result together, or roll both back."""
        _identity(tool_name, idempotency_key)
        request = _json(payload)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            replayed = self._replay(connection, tool_name, idempotency_key, request)
            if replayed is not None:
                return replayed
            result = operation(connection)
            if not isinstance(result, dict):
                raise TypeError("Write operations must return a JSON object")
            encoded = _json(result)
            connection.execute(
                "INSERT INTO idempotency "
                '("PartitionKey", "RowKey", "request", "result", "created_at") '
                "VALUES (?, ?, ?, ?, ?)",
                (tool_name, idempotency_key, request, encoded, _timestamp()),
            )
            return json.loads(encoded)

    def queue(self, tool_name: str, idempotency_key: str, payload: dict, fields: dict) -> dict:
        if tool_name not in {"order_parts", "schedule_crew"}:
            raise ToolError("invalid_arguments", "This tool cannot be queued in Phase 2.")

        def operation(connection: sqlite3.Connection) -> dict:
            outbox_id = enqueue(connection, tool_name, payload)
            return {**fields, "status": "queued", "outbox_id": outbox_id}

        return self.execute(tool_name, idempotency_key, payload, operation)

    def record_order(self, idempotency_key: str, payload: dict, *, total: float, eta: str) -> dict:
        if not math.isfinite(total) or total < 0:
            raise ToolError("invalid_arguments", "Order total must be finite and nonnegative.")
        if total > 1000:
            raise ToolError("approval_required", "Orders over $1,000 require approval.")

        def operation(connection: sqlite3.Connection) -> dict:
            result = {
                "status": "placed",
                "po_number": f"PO-{new_ulid()}",
                "eta": eta,
                "total": total,
            }
            connection.execute(
                "INSERT INTO orders (po_number, request, result, created_at) VALUES (?, ?, ?, ?)",
                (result["po_number"], _json(payload), _json(result), _timestamp()),
            )
            return result

        return self.execute("order_parts", idempotency_key, payload, operation)

    def record_schedule(self, idempotency_key: str, payload: dict, result: dict) -> dict:
        date_str = payload["date"]
        if not isinstance(date_str, str) or not date_str:
            raise ToolError("invalid_arguments", "A schedule date is required.")
        scheduled = {**result, "status": "scheduled"}

        def operation(connection: sqlite3.Connection) -> dict:
            connection.execute(
                """
                INSERT INTO schedule (date, result, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(date) DO UPDATE SET
                    result = excluded.result, updated_at = excluded.updated_at
                """,
                (date_str, _json(scheduled), _timestamp()),
            )
            return scheduled

        return self.execute("schedule_crew", idempotency_key, payload, operation)

    def get_schedule(self, date_str: str) -> dict | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT result FROM schedule WHERE date = ?", (date_str,)
            ).fetchone()
        return json.loads(row[0]) if row is not None else None
