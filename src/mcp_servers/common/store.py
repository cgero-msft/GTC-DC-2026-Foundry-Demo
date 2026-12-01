"""Read-only local snapshots and keyless Azure Table seed-data access."""

from __future__ import annotations

import csv
import json
import math
import re
import sqlite3
from base64 import urlsafe_b64encode
from collections.abc import Mapping
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol, Self, runtime_checkable

from .seed_schema import (
    INTEGER_COLUMNS,
    JSON_COLUMNS,
    LOCATIONS,
    NULLABLE_COLUMNS,
    PRIMARY_KEYS,
    REAL_COLUMNS,
    SEED_COLUMNS,
)


@runtime_checkable
class Store(Protocol):
    def list_rows(
        self, table: str, filters: Mapping[str, str | int] | None = None
    ) -> list[dict[str, object]]: ...

    def get(self, table: str, keys: Mapping[str, str | int]) -> dict[str, object] | None: ...

    @property
    def snapshot_at(self) -> str: ...


def _utc_timestamp(value: str) -> str:
    try:
        timestamp = datetime.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise ValueError("snapshot_at must be an ISO 8601 UTC timestamp") from error
    if timestamp.utcoffset() != timedelta(0):
        raise ValueError("snapshot_at must be an ISO 8601 UTC timestamp")
    return timestamp.isoformat().replace("+00:00", "Z")


def _parse_cell(table: str, column: str, value: str) -> object:
    field = (table, column)
    if not value:
        if field in NULLABLE_COLUMNS:
            return None
        raise ValueError(f"{table}.{column} must not be empty")
    if field in INTEGER_COLUMNS:
        if not re.fullmatch(r"[+-]?[0-9]+", value):
            raise ValueError(f"{table}.{column} must be an integer")
        number = int(value)
        if not -(2**63) <= number < 2**63:
            raise ValueError(f"{table}.{column} exceeds the SQLite integer range")
        if column in {"location_id", "from_id", "to_id"} and number not in LOCATIONS:
            raise ValueError(f"{table}.{column} has an unknown location: {number}")
        return number
    if field in REAL_COLUMNS:
        try:
            number = float(value)
        except ValueError as error:
            raise ValueError(f"{table}.{column} must be a finite real number") from error
        if not math.isfinite(number):
            raise ValueError(f"{table}.{column} must be a finite real number")
        return number
    if field in JSON_COLUMNS:
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError as error:
            raise ValueError(f"{table}.{column} must be a JSON array of strings") from error
        if not isinstance(decoded, list) or any(not isinstance(item, str) for item in decoded):
            raise ValueError(f"{table}.{column} must be a JSON array of strings")
    return value


def _read_seed(seed_dir: Path) -> dict[str, list[tuple[object, ...]]]:
    missing = [
        f"{table}.csv" for table in SEED_COLUMNS if not (seed_dir / f"{table}.csv").is_file()
    ]
    if missing:
        raise FileNotFoundError(f"Missing seed files in {seed_dir}: {', '.join(missing)}")
    tables = {}
    for table, columns in SEED_COLUMNS.items():
        rows = []
        seen = set()
        key_indexes = [columns.index(column) for column in PRIMARY_KEYS[table]]
        with (seed_dir / f"{table}.csv").open(encoding="utf-8", newline="") as source:
            reader = csv.reader(source, strict=True)
            try:
                if next(reader, None) != list(columns):
                    raise ValueError(f"{table}.csv header must be exactly {columns!r}, in order")
                for row_number, raw in enumerate(reader, start=2):
                    if len(raw) != len(columns):
                        raise ValueError(f"{table}.csv row {row_number} has the wrong column count")
                    row = tuple(
                        _parse_cell(table, column, value)
                        for column, value in zip(columns, raw, strict=True)
                    )
                    key = tuple(row[index] for index in key_indexes)
                    if key in seen:
                        raise ValueError(f"{table}.csv has duplicate primary key {key!r}")
                    seen.add(key)
                    rows.append(row)
            except csv.Error as error:
                raise ValueError(f"{table}.csv is invalid CSV: {error}") from error
        tables[table] = rows
    return tables


def _build_snapshot(
    connection: sqlite3.Connection,
    tables: dict[str, list[tuple[object, ...]]],
    snapshot_at: str,
) -> None:
    with connection:
        connection.execute("BEGIN")
        for table, columns in SEED_COLUMNS.items():
            definitions = []
            for column in columns:
                field = (table, column)
                if field in INTEGER_COLUMNS:
                    sql_type = "INTEGER"
                elif field in REAL_COLUMNS:
                    sql_type = "REAL"
                else:
                    sql_type = "TEXT"
                nullable = "" if field in NULLABLE_COLUMNS else " NOT NULL"
                definitions.append(f'"{column}" {sql_type}{nullable}')
            primary_key = ", ".join(f'"{column}"' for column in PRIMARY_KEYS[table])
            definitions.append(f"PRIMARY KEY ({primary_key})")
            connection.execute(f'CREATE TABLE "{table}" ({", ".join(definitions)})')
            placeholders = ", ".join("?" for _ in columns)
            connection.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', tables[table])
        connection.execute("CREATE TABLE _snapshot_metadata (snapshot_at TEXT NOT NULL)")
        connection.execute("INSERT INTO _snapshot_metadata VALUES (?)", (snapshot_at,))


class SqliteStore:
    """Open an existing snapshot with SQLite's read-only URI mode."""

    def __init__(self, database_path: Path) -> None:
        self._connection = sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            self._connection.execute("PRAGMA query_only = ON")
            metadata = self._connection.execute(
                "SELECT snapshot_at FROM _snapshot_metadata"
            ).fetchall()
            if len(metadata) != 1:
                raise ValueError("Snapshot must contain exactly one snapshot_at timestamp")
            self._snapshot_at = _utc_timestamp(metadata[0][0])
        except BaseException:
            self._connection.close()
            raise

    @classmethod
    def from_csv(
        cls, seed_dir: Path, database_path: Path, *, snapshot_at: str | None = None
    ) -> Self:
        """Create a new snapshot, never replacing an existing destination.

        snapshot_at defaults to the real UTC import time, not a live cloud
        timestamp or the synthetic demo date. Explicit UTC timestamps are
        normalized to ISO 8601 with a Z suffix.
        """
        destination = database_path.resolve()
        if destination.exists():
            raise FileExistsError(f"Snapshot already exists: {destination}")
        tables = _read_seed(seed_dir)
        timestamp = _utc_timestamp(
            snapshot_at if snapshot_at is not None else datetime.now(UTC).isoformat()
        )
        memory = sqlite3.connect(":memory:")
        try:
            _build_snapshot(memory, tables, timestamp)
            destination.parent.mkdir(parents=True, exist_ok=True)
            # Exclusive creation protects existing files, including a concurrent importer.
            with destination.open("xb"):
                pass
            target = sqlite3.connect(destination.as_uri() + "?mode=rw", uri=True)
            try:
                # SQLite's backup transaction publishes all tables together or rolls back.
                memory.backup(target)
            finally:
                target.close()
        finally:
            memory.close()
        return cls(destination)

    @property
    def snapshot_at(self) -> str:
        return self._snapshot_at

    @staticmethod
    def _columns(table: str) -> tuple[str, ...]:
        if not isinstance(table, str) or table not in SEED_COLUMNS:
            raise ValueError(f"Unknown table: {table!r}")
        return SEED_COLUMNS[table]

    def list_rows(
        self, table: str, filters: Mapping[str, str | int] | None = None
    ) -> list[dict[str, object]]:
        columns = self._columns(table)
        clauses = []
        parameters = []
        if filters is not None:
            for column, value in filters.items():
                if column not in columns:
                    raise ValueError(f"Unknown column for {table}: {column!r}")
                if not isinstance(value, (str, int)) or isinstance(value, bool):
                    raise TypeError("Filter values must be str or int")
                clauses.append(f'"{column}" = ?')
                parameters.append(value)
        selected = ", ".join(f'"{column}"' for column in columns)
        ordering = ", ".join(f'"{column}"' for column in PRIMARY_KEYS[table])
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        result = self._connection.execute(
            f'SELECT {selected} FROM "{table}"{where} ORDER BY {ordering}', parameters
        )
        rows = []
        for values in result.fetchall():
            row = dict(zip(columns, values, strict=True))
            for column in columns:
                if (table, column) in JSON_COLUMNS:
                    row[column] = json.loads(row[column])
            rows.append(row)
        return rows

    def get(self, table: str, keys: Mapping[str, str | int]) -> dict[str, object] | None:
        self._columns(table)
        if not keys or set(keys) != set(PRIMARY_KEYS[table]):
            raise ValueError(
                f"get requires exactly the primary-key columns {PRIMARY_KEYS[table]!r}"
            )
        rows = self.list_rows(table, keys)
        return rows[0] if rows else None

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class TableStore:
    """Access only the eight seed tables using a token credential.

    Keys use ``v1.`` plus unpadded base64url of a compact JSON array. PartitionKey
    contains the first logical primary-key value; RowKey contains the remaining
    values (``[]`` for a single-column key). Logical key properties remain on the
    entity. Arrays are stored as JSON strings and nullable properties are omitted.
    ``snapshot_at`` is this live view's opening time, not an atomic cloud snapshot.
    """

    def __init__(
        self, endpoint: str, *, credential: object | None = None, timeout_seconds: int = 60
    ) -> None:
        if not isinstance(endpoint, str) or not re.fullmatch(
            r"https://[a-z0-9]{3,24}\.table\.core\.windows\.net/?", endpoint
        ):
            raise ValueError("A keyless HTTPS Azure Storage table endpoint is required")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or timeout_seconds < 1
        ):
            raise ValueError("timeout_seconds must be a positive integer")
        if credential is not None and not callable(getattr(credential, "get_token", None)):
            raise TypeError("credential must implement the token credential protocol")
        try:
            from azure.core.exceptions import AzureError, ResourceNotFoundError
            from azure.data.tables import EdmType, EntityProperty, TableServiceClient, UpdateMode
            from azure.identity import DefaultAzureCredential
        except ImportError:
            raise TableStoreError(
                "Azure Table dependencies are missing; install cloud-data"
            ) from None

        self._azure_error = AzureError
        self._not_found = ResourceNotFoundError
        self._entity_property = EntityProperty
        self._int64 = EdmType.INT64
        self._replace = UpdateMode.REPLACE
        self._timeout = min(timeout_seconds, 30)
        self._clients = {}
        self._closed = False
        try:
            with ExitStack() as stack:
                if credential is None:
                    credential = DefaultAzureCredential(
                        exclude_interactive_browser_credential=True,
                        exclude_broker_credential=True,
                        process_timeout=min(timeout_seconds, 10),
                    )
                    stack.callback(credential.close)
                self._service = TableServiceClient(
                    endpoint=endpoint.rstrip("/"),
                    credential=credential,
                    connection_timeout=min(timeout_seconds, 10),
                    read_timeout=min(timeout_seconds, 30),
                    retry_total=2,
                    retry_connect=2,
                    retry_read=2,
                    retry_status=2,
                    retry_backoff_factor=0.5,
                    retry_backoff_max=2,
                    retry_to_secondary=False,
                    timeout=timeout_seconds,
                    logging_enable=False,
                )
                stack.callback(self._service.close)
                self._stack = stack.pop_all()
        except (AzureError, OSError, ValueError) as error:
            raise _table_failure("Azure Table client initialization", error) from None
        self._snapshot_at = _utc_timestamp(datetime.now(UTC).isoformat())

    @staticmethod
    def _value(table: str, column: str, value: object) -> object:
        field = (table, column)
        if value is None and field in NULLABLE_COLUMNS:
            return None
        if field in INTEGER_COLUMNS:
            if type(value) is not int:
                raise ValueError(f"{table}.{column} must be an integer")
            return _parse_cell(table, column, str(value))
        if field in REAL_COLUMNS:
            if type(value) not in {int, float}:
                raise ValueError(f"{table}.{column} must be a finite real number")
            return _parse_cell(table, column, str(value))
        if field in JSON_COLUMNS and isinstance(value, list):
            if any(not isinstance(item, str) for item in value):
                raise ValueError(f"{table}.{column} must be a JSON array of strings")
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if not isinstance(value, str):
            raise TypeError(f"{table}.{column} must be a string")
        parsed = _parse_cell(table, column, value)
        try:
            size = len(value.encode("utf-16-le"))
        except UnicodeEncodeError:
            raise ValueError(f"{table}.{column} must contain valid Unicode") from None
        if size > 65536:
            raise ValueError(f"{table}.{column} exceeds the Azure Table property limit")
        return parsed

    @staticmethod
    def entity_keys(table: str, keys: Mapping[str, str | int]) -> tuple[str, str]:
        """Return the versioned, collision-free physical keys without SDK activity."""
        SqliteStore._columns(table)
        primary = PRIMARY_KEYS[table]
        if not keys or set(keys) != set(primary):
            raise ValueError(f"get requires exactly the primary-key columns {primary!r}")
        values = [TableStore._value(table, column, keys[column]) for column in primary]

        def encode(items: list[object]) -> str:
            raw = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            key = "v1." + urlsafe_b64encode(raw).decode("ascii").rstrip("=")
            if len(key) > 1024:
                raise ValueError("Encoded primary key exceeds the Azure Table key limit")
            return key

        return encode(values[:1]), encode(values[1:])

    @staticmethod
    def entity_from_row(table: str, row: Mapping[str, object]) -> dict[str, object]:
        """Validate a typed seed/logical row and encode it without importing an SDK."""
        columns = SqliteStore._columns(table)
        if set(row) != set(columns):
            raise ValueError(f"{table} requires exactly its registered seed columns")
        values = {column: TableStore._value(table, column, row[column]) for column in columns}
        partition, key = TableStore.entity_keys(
            table, {column: values[column] for column in PRIMARY_KEYS[table]}
        )
        return {
            "PartitionKey": partition,
            "RowKey": key,
            **{column: value for column, value in values.items() if value is not None},
        }

    def _row_from_entity(self, table: str, entity: Mapping[str, object]) -> dict[str, object]:
        columns = SqliteStore._columns(table)
        if set(entity) - {*columns, "PartitionKey", "RowKey", "Timestamp"}:
            raise TableStoreError(f"Azure Table {table} contains unregistered properties")
        if any(
            column not in entity and (table, column) not in NULLABLE_COLUMNS for column in columns
        ):
            raise TableStoreError(f"Azure Table {table} is missing required properties")
        row = {}
        try:
            for column in columns:
                value = entity.get(column)
                if isinstance(value, self._entity_property):
                    if value.edm_type != self._int64 or (table, column) not in INTEGER_COLUMNS:
                        raise ValueError("Unexpected EDM property type")
                    value = value.value
                if (table, column) in JSON_COLUMNS and not isinstance(value, str):
                    raise TypeError("Array properties must be stored as JSON strings")
                parsed = self._value(table, column, value)
                row[column] = json.loads(parsed) if (table, column) in JSON_COLUMNS else parsed
            expected = self.entity_keys(
                table, {column: row[column] for column in PRIMARY_KEYS[table]}
            )
            if (entity.get("PartitionKey"), entity.get("RowKey")) != expected:
                raise ValueError("Physical and logical keys differ")
        except (TypeError, ValueError):
            raise TableStoreError(f"Azure Table {table} contains an invalid seed entity") from None
        return row

    def _client(self, table: str):
        if self._closed:
            raise TableStoreError("Azure Table store is closed")
        if table not in self._clients:
            client = self._service.get_table_client(table_name=table)
            self._stack.callback(client.close)
            self._clients[table] = client
        return self._clients[table]

    @property
    def snapshot_at(self) -> str:
        return self._snapshot_at

    def list_rows(
        self, table: str, filters: Mapping[str, str | int] | None = None
    ) -> list[dict[str, object]]:
        columns = SqliteStore._columns(table)
        clauses = []
        parameters = {}
        for column, value in (filters or {}).items():
            if column not in columns:
                raise ValueError(f"Unknown column for {table}: {column!r}")
            if not isinstance(value, (str, int)) or isinstance(value, bool):
                raise TypeError("Filter values must be str or int")
            if (table, column) in INTEGER_COLUMNS or (table, column) in REAL_COLUMNS:
                value = _parse_cell(table, column, str(value))
            elif not isinstance(value, str):
                raise TypeError(f"Filter for {table}.{column} must be a string")
            parameter = f"p{len(parameters)}"
            clauses.append(f"{column} eq @{parameter}")
            parameters[parameter] = value
        try:
            client = self._client(table)
            entities = (
                client.query_entities(
                    query_filter=" and ".join(clauses),
                    parameters=parameters,
                    timeout=self._timeout,
                )
                if clauses
                else client.list_entities(timeout=self._timeout)
            )
            rows = [self._row_from_entity(table, entity) for entity in entities]
        except (self._azure_error, OSError) as error:
            raise _table_failure(f"Azure Table {table} query", error) from None
        return sorted(rows, key=lambda row: tuple(row[column] for column in PRIMARY_KEYS[table]))

    def get(self, table: str, keys: Mapping[str, str | int]) -> dict[str, object] | None:
        partition, key = self.entity_keys(table, keys)
        try:
            entity = self._client(table).get_entity(
                partition_key=partition, row_key=key, timeout=self._timeout
            )
        except self._not_found as error:
            if getattr(error, "error_code", None) == "ResourceNotFound":
                return None
            raise _table_failure(f"Azure Table {table} lookup", error) from None
        except (self._azure_error, OSError) as error:
            raise _table_failure(f"Azure Table {table} lookup", error) from None
        if (entity.get("PartitionKey"), entity.get("RowKey")) != (partition, key):
            raise TableStoreError(f"Azure Table {table} lookup returned different physical keys")
        return self._row_from_entity(table, entity)

    def upsert_rows(self, table: str, rows: list[Mapping[str, object]]) -> int:
        """Upsert deterministic seed entities, never creating tables or deleting rows."""
        SqliteStore._columns(table)
        entities = [self.entity_from_row(table, row) for row in rows]
        try:
            for entity in entities:
                typed = {
                    column: self._entity_property(value, self._int64)
                    if type(value) is int and not -(2**31) <= value < 2**31
                    else value
                    for column, value in entity.items()
                }
                self._client(table).upsert_entity(
                    entity=typed, mode=self._replace, timeout=self._timeout
                )
        except (self._azure_error, OSError) as error:
            raise _table_failure(f"Azure Table {table} upsert", error) from None
        return len(entities)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._stack.close()
            except (self._azure_error, OSError) as error:
                raise _table_failure("Azure Table client shutdown", error) from None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class TableStoreError(RuntimeError):
    """Secret-safe provider or cloud-data integrity failure."""


def _table_failure(operation: str, error: Exception) -> TableStoreError:
    status = getattr(error, "status_code", None)
    detail = (
        f"HTTP {status}" if type(status) is int and 100 <= status <= 599 else type(error).__name__
    )
    return TableStoreError(f"{operation} failed ({detail})")
