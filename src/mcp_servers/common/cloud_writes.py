"""Durable cloud writes with one authoritative, insert-only idempotency ledger.

Azure transactions cannot span these tables/partitions. A ledger insert commits
the action once; deterministic projections are materialized afterwards. Failure
is reported until projection repair succeeds, including on replay. Schedule
projections are immutable actions, not a mutable "latest" row: reads select the
latest server-timestamped ledger commit for the date (action key breaks ties).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Self

from .idempotency import _json, _timestamp
from .models import ToolError
from .store import TableStoreError, _table_failure

MUTABLE_TABLES = frozenset({"idempotency", "orders", "schedule"})
TOOLS = frozenset({"order_parts", "schedule_crew"})
_FIELDS = frozenset({"PartitionKey", "RowKey", "request", "result", "created_at"})
_ENDPOINT = r"https://[a-z0-9]{3,24}\.table\.core\.windows\.net/?"
_CLOCK = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"


def _key(value: str) -> None:
    if (
        not isinstance(value, str)
        or not value.strip()
        or any(char in value for char in "/\\#?")
        or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value)
    ):
        raise ToolError(
            "invalid_arguments", "A valid, nonempty Azure Table action key is required."
        )
    try:
        size = len(value.encode("utf-16-le"))
    except UnicodeEncodeError:
        raise ToolError("invalid_arguments", "Action keys must contain valid Unicode.") from None
    if size > 1024:
        raise ToolError("invalid_arguments", "Action key exceeds the Azure Table key limit.")


def _identity(tool: str, key: str) -> None:
    _key(tool)
    _key(key)
    if tool not in TOOLS:
        raise ToolError("invalid_arguments", "This cloud tool does not support durable writes.")


def _json_value(value: object, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("JSON nesting limit exceeded")
    if value is None or type(value) in {str, bool, int}:
        return
    if type(value) is float and math.isfinite(value):
        return
    if isinstance(value, list):
        for item in value:
            _json_value(item, depth + 1)
        return
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        for item in value.values():
            _json_value(item, depth + 1)
        return
    raise ValueError("Invalid JSON value")


def _encode(value: dict) -> str:
    if not isinstance(value, dict):
        raise TypeError("A JSON object is required")
    _json_value(value)
    encoded = _json(value)
    if len(encoded.encode("utf-16-le")) > 65536:
        raise ValueError("JSON exceeds the Azure Table property limit")
    return encoded


def _pairs(items: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate JSON property")
        result[key] = value
    return result


def _decode(value: object) -> tuple[dict, str]:
    if not isinstance(value, str):
        raise TypeError("A stored JSON string is required")
    if len(value.encode("utf-16-le")) > 65536:
        raise ValueError("Stored JSON exceeds the property limit")
    decoded = json.loads(value, object_pairs_hook=_pairs)
    return decoded, _encode(decoded)


def _input(value: dict) -> str:
    try:
        return _encode(value)
    except (TypeError, ValueError, RecursionError, OverflowError):
        raise ToolError(
            "invalid_arguments", "Write arguments must be bounded, finite JSON objects."
        ) from None


def _date(value: object) -> str:
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("An ISO calendar date is required")
    return value


def _po_number(key: str) -> str:
    identity = _json({"tool": "order_parts", "key": key}).encode("utf-8")
    return "PO-" + hashlib.sha256(identity).hexdigest()


def _validate_result(tool: str, key: str, payload: dict, result: dict) -> None:
    if tool == "order_parts":
        total = result.get("total")
        if (
            set(result) != {"status", "po_number", "eta", "total"}
            or result["status"] != "placed"
            or result["po_number"] != _po_number(key)
            or type(total) not in {int, float}
            or not math.isfinite(total)
            or not 0 <= total <= 1000
        ):
            raise ValueError("Invalid committed order")
        _date(result["eta"])
        return
    _date(payload.get("date"))
    if (
        set(result) != {"status", "solver", "assignments", "changes"}
        or result["status"] != "scheduled"
        or result["solver"] not in {"ortools", "cuopt"}
        or not isinstance(result["assignments"], list)
        or not isinstance(result["changes"], list)
        or any(not isinstance(item, dict) for item in result["changes"])
    ):
        raise ValueError("Invalid committed schedule")
    for item in result["assignments"]:
        if not isinstance(item, dict) or any(
            not isinstance(item.get(field), str) or not item[field]
            for field in ("job_id", "site", "start", "end")
        ):
            raise ValueError("Invalid schedule assignment")
        if not any(
            isinstance(item.get(field), str) and item[field] for field in ("tech", "tech_id")
        ):
            raise ValueError("Invalid schedule technician")
        if any(re.fullmatch(_CLOCK, item[field]) is None for field in ("start", "end")):
            raise ValueError("Invalid schedule clock time")


@dataclass(frozen=True)
class _Commit:
    tool: str
    key: str
    payload: dict
    result: dict
    entity: dict
    timestamp: datetime


class AzureWriteStore:
    """Keyless access to exactly three existing mutable tables; never creates tables.

    The caller owns the explicit token credential. SDK retries are bounded and
    primary-only. Ambiguous creates are reconciled by reading the same key,
    never by issuing a replacement purchase or overwriting a winning result.
    """

    def __init__(self, endpoint: str, *, credential: object, timeout_seconds: int = 10) -> None:
        if not isinstance(endpoint, str) or re.fullmatch(_ENDPOINT, endpoint) is None:
            raise ValueError("A keyless HTTPS Azure Storage table endpoint is required")
        if not callable(getattr(credential, "get_token", None)):
            raise TypeError("An explicit token credential is required")
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 30:
            raise ValueError("timeout_seconds must be between 1 and 30")
        try:
            from azure.core.exceptions import AzureError, ResourceNotFoundError
            from azure.data.tables import TableServiceClient
        except ImportError:
            raise TableStoreError("Azure Table dependencies are unavailable") from None
        self._azure_error = AzureError
        self._not_found = ResourceNotFoundError
        self._timeout = timeout_seconds
        self._closed = False
        try:
            with ExitStack() as stack:
                service = TableServiceClient(
                    endpoint=endpoint.rstrip("/"),
                    credential=credential,
                    connection_timeout=min(timeout_seconds, 5),
                    read_timeout=timeout_seconds,
                    retry_total=1,
                    retry_connect=1,
                    retry_read=1,
                    retry_status=1,
                    retry_backoff_factor=0.5,
                    retry_backoff_max=1,
                    retry_to_secondary=False,
                    logging_enable=False,
                )
                stack.callback(service.close)
                self._clients = {}
                for table in sorted(MUTABLE_TABLES):
                    client = service.get_table_client(table_name=table)
                    stack.callback(client.close)
                    self._clients[table] = client
                self._stack = stack.pop_all()
        except (AzureError, OSError, ValueError) as error:
            raise _table_failure("Azure write client initialization", error) from None

    def _client(self, table: str):
        if self._closed:
            raise TableStoreError("Azure write store is closed")
        if table not in MUTABLE_TABLES:
            raise ValueError("Unregistered mutable table")
        return self._clients[table]

    def _get(self, table: str, partition: str, key: str) -> Mapping | None:
        try:
            return self._client(table).get_entity(
                partition_key=partition, row_key=key, timeout=self._timeout
            )
        except self._not_found as error:
            if getattr(error, "error_code", None) == "ResourceNotFound":
                return None
            raise _table_failure("Azure write lookup", error) from None
        except (self._azure_error, OSError) as error:
            raise _table_failure("Azure write lookup", error) from None

    def _read_commit(self, entity: Mapping, tool: str, key: str) -> _Commit:
        try:
            _identity(tool, key)
            if set(entity) != _FIELDS or entity["PartitionKey"] != tool or entity["RowKey"] != key:
                raise ValueError("Invalid ledger keys or properties")
            payload, request = _decode(entity["request"])
            result, encoded = _decode(entity["result"])
            _validate_result(tool, key, payload, result)
            created = entity["created_at"]
            if not isinstance(created, str):
                raise TypeError("Invalid creation timestamp")
            if datetime.fromisoformat(created).utcoffset() != timedelta(0):
                raise ValueError("Creation timestamp must be UTC")
            metadata = getattr(entity, "metadata", {})
            if not isinstance(metadata, Mapping):
                raise TypeError("Invalid commit metadata")
            timestamp = metadata.get("timestamp")
            if not isinstance(timestamp, datetime) or timestamp.utcoffset() != timedelta(0):
                raise ValueError("Missing server commit timestamp")
            canonical = {
                "PartitionKey": tool,
                "RowKey": key,
                "request": request,
                "result": encoded,
                "created_at": created,
            }
            return _Commit(tool, key, payload, result, canonical, timestamp.astimezone(UTC))
        except (TypeError, ValueError, RecursionError, OverflowError, ToolError):
            raise TableStoreError("Azure idempotency ledger contains an invalid commit") from None

    def _lookup(self, tool: str, key: str, request: str) -> _Commit | None:
        entity = self._get("idempotency", tool, key)
        if entity is None:
            return None
        commit = self._read_commit(entity, tool, key)
        if commit.entity["request"] != request:
            raise ToolError(
                "idempotency_conflict",
                "This idempotency key was already used with different arguments.",
            )
        return commit

    def _materialize(self, commit: _Commit) -> dict:
        table, partition, key = (
            ("orders", commit.tool, commit.result["po_number"])
            if commit.tool == "order_parts"
            else ("schedule", commit.payload["date"], commit.key)
        )
        projection = {**commit.entity, "PartitionKey": partition, "RowKey": key}
        try:
            self._client(table).create_entity(entity=projection, timeout=self._timeout)
        except (self._azure_error, OSError) as error:
            existing = self._get(table, partition, key)
            if existing is None:
                raise _table_failure("Azure write projection", error) from None
            if dict(existing) != projection:
                raise TableStoreError(
                    "Azure write projection differs from its ledger commit"
                ) from None
        return commit.result

    def replay(self, tool_name: str, idempotency_key: str, payload: dict) -> dict | None:
        _identity(tool_name, idempotency_key)
        commit = self._lookup(tool_name, idempotency_key, _input(payload))
        return self._materialize(commit) if commit is not None else None

    def _commit(self, tool: str, key: str, payload: dict, result: dict) -> dict:
        _identity(tool, key)
        request = _input(payload)
        previous = self._lookup(tool, key, request)
        if previous is not None:
            return self._materialize(previous)
        encoded = _input(result)
        entity = {
            "PartitionKey": tool,
            "RowKey": key,
            "request": request,
            "result": encoded,
            "created_at": _timestamp(),
        }
        try:
            self._client("idempotency").create_entity(entity=entity, timeout=self._timeout)
        except (self._azure_error, OSError) as error:
            winner = self._lookup(tool, key, request)
            if winner is None:
                raise _table_failure(
                    "Azure ledger commit; retry the same action key", error
                ) from None
            return self._materialize(winner)
        committed = self._lookup(tool, key, request)
        if committed is None:
            raise TableStoreError(
                "Azure ledger commit could not be confirmed; retry the same action key"
            )
        return self._materialize(committed)

    def record_order(self, idempotency_key: str, payload: dict, *, total: float, eta: str) -> dict:
        if (
            type(total) not in {int, float}
            or (type(total) is float and not math.isfinite(total))
            or total < 0
        ):
            raise ToolError("invalid_arguments", "Order total must be finite and nonnegative.")
        if total > 1000:
            raise ToolError("approval_required", "Orders over $1,000 require approval.")
        _identity("order_parts", idempotency_key)
        try:
            _date(eta)
        except (TypeError, ValueError):
            raise ToolError("invalid_arguments", "An ISO delivery date is required.") from None
        return self._commit(
            "order_parts",
            idempotency_key,
            payload,
            {
                "status": "placed",
                "po_number": _po_number(idempotency_key),
                "eta": eta,
                "total": total,
            },
        )

    def record_schedule(self, idempotency_key: str, payload: dict, result: dict) -> dict:
        _identity("schedule_crew", idempotency_key)
        _input(payload)
        _input(result)
        scheduled = {**result, "status": "scheduled"}
        try:
            _validate_result("schedule_crew", idempotency_key, payload, scheduled)
        except (TypeError, ValueError, OverflowError):
            raise ToolError(
                "invalid_arguments", "A valid schedule date and result are required."
            ) from None
        return self._commit("schedule_crew", idempotency_key, payload, scheduled)

    def get_schedule(self, date_str: str) -> dict | None:
        try:
            _date(date_str)
        except (TypeError, ValueError):
            raise ToolError("invalid_arguments", "An ISO schedule date is required.") from None
        latest = None
        try:
            entities = self._client("idempotency").query_entities(
                query_filter="PartitionKey eq @tool",
                parameters={"tool": "schedule_crew"},
                timeout=self._timeout,
            )
            for entity in entities:
                key = entity.get("RowKey")
                commit = self._read_commit(entity, "schedule_crew", key)
                if commit.payload["date"] == date_str and (
                    latest is None
                    or (commit.timestamp, commit.key) > (latest.timestamp, latest.key)
                ):
                    latest = commit
        except (self._azure_error, OSError) as error:
            raise _table_failure("Azure schedule ledger query", error) from None
        return self._materialize(latest) if latest is not None else None

    def queue(self, tool_name: str, idempotency_key: str, payload: dict, fields: dict) -> dict:
        raise ToolError("unsupported_write_mode", "Cloud queue mode is unsupported; use execute.")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._stack.close()
            except (self._azure_error, OSError) as error:
                raise _table_failure("Azure write client shutdown", error) from None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
