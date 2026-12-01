"""Explicit cloud snapshot preparation and immutable, directory-atomic publication."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from local_runtime.model_manager import ROOT, LocalRuntimeError, safe_output_path
from mcp_servers.common.seed_schema import PRIMARY_KEYS, SEED_COLUMNS
from mcp_servers.common.store import SqliteStore, TableStore, _build_snapshot, _read_seed


class SnapshotError(LocalRuntimeError):
    """Snapshot failures never imply fixture fallback or cloud success."""


def _fixtures() -> dict[str, list[dict]]:
    tables = _read_seed(ROOT / "data" / "seed")
    if sum(map(len, tables.values())) != 80:
        raise SnapshotError("The registered eight fixtures must contain exactly 80 rows")
    return {
        table: [dict(zip(SEED_COLUMNS[table], row, strict=True)) for row in rows]
        for table, rows in tables.items()
    }


def _sections(manuals: dict[str, bytes]) -> list[tuple[str, str, str, str]]:
    from scripts.knowledge import MANUAL_HASHES

    if set(manuals) != set(MANUAL_HASHES):
        raise SnapshotError("Exactly the three reviewed private manuals are required")
    rows = []
    for name, content in sorted(manuals.items()):
        if hashlib.sha256(content).hexdigest() != MANUAL_HASHES[name]:
            raise SnapshotError("Manual bytes differ from the reviewed source; no publication")
        text = content.decode("utf-8")
        if not text.startswith("# ") or "\n## " not in text:
            raise SnapshotError("Manual headings do not match the reviewed section schema")
        title = text.splitlines()[0][2:]
        chunks = re.split(r"(?m)^## ", text)[1:]
        for chunk in chunks:
            heading, separator, body = chunk.partition("\n")
            section, space, _ = heading.partition(" ")
            if not separator or not space or not re.fullmatch(r"\d+\.\d+", section):
                raise SnapshotError("Manual section identity is invalid")
            rows.append((title, section, heading, body.strip()))
    return rows


def _validated_tables(rows: dict, fixtures: dict) -> dict[str, list[tuple]]:
    if set(rows) != set(SEED_COLUMNS):
        raise SnapshotError("Snapshot must include only the eight approved seed tables")
    tables = {}
    for table, columns in SEED_COLUMNS.items():
        records = rows[table]
        if not isinstance(records, list) or len(records) != len(fixtures[table]):
            raise SnapshotError("Cloud snapshot row counts differ from the registered 80-row scope")
        keys = PRIMARY_KEYS[table]
        expected = {tuple(row[key] for key in keys) for row in fixtures[table]}
        seen = set()
        converted = []
        for row in records:
            entity = TableStore.entity_from_row(table, row)
            key = tuple(row[column] for column in keys)
            if key in seen or key not in expected:
                raise SnapshotError("Snapshot contains duplicate or unapproved seed entity keys")
            seen.add(key)
            converted.append(tuple(entity.get(column) for column in columns))
        if seen != expected:
            raise SnapshotError("Snapshot does not contain every approved seed entity")
        tables[table] = sorted(converted, key=lambda row: tuple(row[columns.index(k)] for k in keys))
    return tables


def _content_digest(tables: dict, manuals: dict[str, bytes], source: str) -> str:
    payload = {
        "tables": tables, "manual_sha256": {
            name: hashlib.sha256(content).hexdigest() for name, content in sorted(manuals.items())
        }, "source": source,
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _read_existing(directory: Path, digest: str, tables: dict, manuals: dict) -> dict:
    try:
        contract_path = safe_output_path(directory / "snapshot.json", must_exist=True)
        if contract_path.stat().st_size > 16384:
            raise ValueError
        metadata = json.loads(contract_path.read_text(encoding="utf-8"))
        if metadata.get("content_sha256") != digest or metadata.get("complete") is not True:
            raise ValueError
        with SqliteStore(safe_output_path(directory / "field.db", must_exist=True)) as store:
            for table, columns in SEED_COLUMNS.items():
                actual = [
                    tuple(TableStore.entity_from_row(table, row).get(column) for column in columns)
                    for row in store.list_rows(table)
                ]
                if actual != tables[table]:
                    raise ValueError
            if store.snapshot_at != metadata.get("snapshot_at"):
                raise ValueError
        for name, content in manuals.items():
            path = safe_output_path(directory / "manuals" / name, must_exist=True)
            if path.read_bytes() != content:
                raise ValueError
        path = safe_output_path(directory / "manuals.db", must_exist=True)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
            if connection.execute(
                "SELECT manual,section,title,text FROM manuals ORDER BY rowid"
            ).fetchall() != _sections(manuals):
                raise ValueError
        return metadata
    except (OSError, ValueError, KeyError, sqlite3.Error, LocalRuntimeError):
        raise SnapshotError(
            "Existing snapshot differs or is incomplete; never overwrite or refresh it. "
            "Choose a NEW approved LOCAL_DATA_DIR under OUTPUTS."
        ) from None


def publish_snapshot(directory: Path, rows: dict, manuals: dict, *, source: str) -> dict:
    """Build in a unique sibling, then atomically rename a complete new directory.

    Failed preparations remain unpublished for inspection. Existing queued state,
    legacy SQLite and differently sourced snapshots are never changed.
    """
    if source not in {"cloud", "fixtures"}:
        raise SnapshotError("Snapshot source must explicitly be cloud or fixtures")
    directory = safe_output_path(directory)
    fixtures = _fixtures()
    tables = _validated_tables(rows, fixtures)
    sections = _sections(manuals)
    digest = _content_digest(tables, manuals, source)
    if directory.exists() and any(directory.iterdir()):
        metadata = _read_existing(directory, digest, tables, manuals)
        return {"status": "ready", "action": "kept", **metadata, "data_dir": str(directory)}
    timestamp = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    stage = safe_output_path(directory.with_name(f"{directory.name}.preparing-{uuid4().hex}"))
    stage.mkdir(parents=True)
    metadata = {
        "schema_version": 1, "complete": True, "source": source, "snapshot_at": timestamp,
        "cloud_consistency": "sequential reads, not an atomic cloud transaction"
        if source == "cloud" else "explicit offline fixtures; NOT a live cloud snapshot",
        "content_sha256": digest, "row_counts": {table: len(rows) for table, rows in tables.items()},
        "mutable_tables_copied": [], "telemetry_connection_string_cached": False,
    }
    with closing(sqlite3.connect(stage / "field.db")) as connection:
        _build_snapshot(connection, tables, timestamp)
        connection.execute(
            "CREATE TABLE _snapshot_source (source TEXT NOT NULL, content_sha256 TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO _snapshot_source VALUES (?,?)", (source, digest))
        connection.commit()
    with closing(sqlite3.connect(stage / "manuals.db")) as connection:
        connection.execute(
            "CREATE VIRTUAL TABLE manuals USING fts5("
            "manual UNINDEXED, section UNINDEXED, title, text)"
        )
        connection.executemany("INSERT INTO manuals VALUES (?,?,?,?)", sections)
        connection.execute("CREATE TABLE _snapshot_metadata (snapshot_at TEXT NOT NULL)")
        connection.execute("INSERT INTO _snapshot_metadata VALUES (?)", (timestamp,))
        connection.commit()
    (stage / "manuals").mkdir()
    for name, content in manuals.items():
        with (stage / "manuals" / name).open("xb") as destination:
            destination.write(content)
            destination.flush()
            os.fsync(destination.fileno())
    with (stage / "snapshot.json").open("x", encoding="utf-8") as destination:
        json.dump(metadata, destination, sort_keys=True, indent=2)
        destination.flush()
        os.fsync(destination.fileno())
    _read_existing(stage, digest, tables, manuals)
    for path in (stage / "field.db", stage / "manuals.db", *(stage / "manuals").iterdir()):
        path.chmod(0o444)
    # Windows directory rename cannot replace a nonempty destination. An empty
    # approved target is also deliberately refused rather than deleted.
    if directory.exists():
        raise SnapshotError("Choose a NEW LOCAL_DATA_DIR; an existing directory is never replaced")
    os.rename(stage, directory)
    return {"status": "ready", "action": "published", **metadata, "data_dir": str(directory)}


def _cloud_snapshot(environment: str, timeout_seconds: int) -> tuple[dict, dict]:
    from scripts import azure_platform as platform
    from scripts import cloud_data, knowledge

    budget = knowledge._Budget(timeout_seconds)
    values = platform.load_environment(environment)
    endpoint = cloud_data._verify_binding(
        values, environment, max(1, math.floor(budget.remaining()))
    )
    binding = knowledge._binding(environment, budget)
    if binding.storage_id.casefold() != values["STORAGE_ACCOUNT_ID"].casefold():
        raise SnapshotError("Table and manual bindings identify different approved storage accounts")

    class CurrentEntraCredential:
        def get_token(self, *scopes, **_kwargs):
            from azure.core.credentials import AccessToken

            if scopes != (knowledge.BLOB_SCOPE,):
                raise SnapshotError("Snapshot credential requested an unapproved audience")
            token = knowledge._access_token(knowledge.BLOB_SCOPE, binding, budget)
            claims = knowledge._json(__import__("base64").urlsafe_b64decode(
                token.split(".")[1] + "=" * (-len(token.split(".")[1]) % 4)
            ))
            return AccessToken(token, int(claims["exp"]))

    rows = {}
    with TableStore(
        endpoint, credential=CurrentEntraCredential(),
        timeout_seconds=max(1, math.floor(budget.remaining())),
    ) as store:
        for table in SEED_COLUMNS:
            budget.remaining()
            rows[table] = store.list_rows(table)
            budget.remaining()
    manuals = {}
    with knowledge._Session(binding, budget) as session:
        knowledge._verify_foundation(session)
        for name in sorted(knowledge.MANUAL_HASHES):
            manuals[name] = session.request(
                "GET", binding.storage + "/manuals/" + name, scope=knowledge.BLOB_SCOPE,
                limit=knowledge.MAX_BYTES,
            )
    budget.remaining()
    return rows, manuals


def snapshot_local(
    environment: str = "cfa-dev", *, apply: bool = False, source: str = "cloud",
    data_dir: Path | str | None = None, timeout_seconds: int = 60,
) -> dict:
    if (
        type(apply) is not bool or source not in {"cloud", "fixtures"}
        or not isinstance(environment, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}", environment)
        or type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 300
    ):
        raise SnapshotError("Invalid snapshot environment, source, approval or bounded timeout")
    target = safe_output_path(
        data_dir or os.environ.get("LOCAL_DATA_DIR") or ROOT / "data" / "cache"
    )
    fixtures = _fixtures()
    from scripts.knowledge import _manuals

    manuals = _manuals()
    blockers = []
    if target.exists() and not (target / "snapshot.json").is_file():
        blockers.append("Existing legacy/incomplete directory is preserved; select a NEW LOCAL_DATA_DIR")
    plan = {
        "status": "blocked" if blockers else "plan", "action": "plan", "source": source,
        "data_dir": str(target), "row_counts": {table: len(rows) for table, rows in fixtures.items()},
        "manuals": sorted(manuals), "mutable_tables_copied": [],
        "requires_apply": True, "cloud_reads_performed": False,
        "telemetry_connection_string_cached": False,
        "telemetry_gate": "Separate human approval and user-only ACL required; not cached by this helper",
        "blockers": blockers,
    }
    if not apply:
        return plan
    if blockers:
        raise SnapshotError(blockers[0])
    if source == "cloud":
        rows, manuals = _cloud_snapshot(environment, timeout_seconds)
    else:
        rows = fixtures
    return publish_snapshot(target, rows, manuals, source=source)
