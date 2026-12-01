"""Required Phase 2 queue storage, not sync or delivery."""

import json
import multiprocessing
import re
import sqlite3
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from local_runtime.outbox import enqueue, ensure_schema, list_items
from mcp_servers.common.idempotency import WriteStore
from mcp_servers.common.models import ToolError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ORDER = {"part_number": "SK-P300-02", "qty": 1, "deliver_to": "TRUCK-12", "reason": "Repair"}


@pytest.fixture
def database():
    path = PROJECT_ROOT / ".pytest_cache" / "outbox-cases" / uuid4().hex / "outbox.db"
    path.parent.mkdir(parents=True)
    return path


def _count(database):
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute("SELECT COUNT(*) FROM idempotency").fetchone()[0]


def _queue_in_process(database):
    return WriteStore(Path(database)).queue(
        "order_parts", "caller-process-key", ORDER, {"total": 412.0}
    )


@pytest.mark.parametrize(
    ("kind", "payload", "fields"),
    [
        ("order_parts", ORDER, {"total": 412.0}),
        (
            "schedule_crew",
            {"date": "2026-11-19", "requests": [{"job_id": "J-501"}]},
            {"solver": "ortools", "assignments": [], "changes": []},
        ),
    ],
)
def test_queue_schema_ulid_payload_and_fields_persist_and_replay(database, kind, payload, fields):
    store = WriteStore(database)
    before = time.time_ns() // 1_000_000
    result = store.queue(kind, "original-caller-key", payload, fields)
    after = time.time_ns() // 1_000_000
    assert result == {"status": "queued", "outbox_id": result["outbox_id"], **fields}
    assert re.fullmatch(r"[0-7][0-9A-HJKMNP-TV-Z]{25}", result["outbox_id"])
    alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    timestamp = 0
    for character in result["outbox_id"][:10]:
        timestamp = (timestamp << 5) | alphabet.index(character)
    assert before <= timestamp <= after
    reopened = WriteStore(database)
    reordered = dict(reversed(list(payload.items())))
    assert reopened.queue(kind, "original-caller-key", reordered, {"ignored": True}) == result
    assert reopened.replay(kind, "original-caller-key", payload) == result
    items = list_items(database)
    assert len(items) == _count(database) == 1
    item = items[0]
    assert datetime.fromisoformat(item["created_at"]).utcoffset().total_seconds() == 0
    assert item == {
        "outbox_id": result["outbox_id"],
        "created_at": item["created_at"],
        "kind": kind,
        "payload": payload,
        "session_id": None,
        "trace_id": None,
        "status": "queued",
        "attempts": 0,
        "last_error": None,
        "result": None,
    }
    with closing(sqlite3.connect(database)) as connection:
        assert [row[1] for row in connection.execute("PRAGMA table_info(outbox)")] == [
            "outbox_id",
            "created_at",
            "kind",
            "payload",
            "session_id",
            "trace_id",
            "status",
            "attempts",
            "last_error",
            "result",
        ]
        assert (
            connection.execute(
                'SELECT "RowKey" FROM idempotency WHERE "PartitionKey" = ?', (kind,)
            ).fetchone()[0]
            == "original-caller-key"
        )
        assert connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM schedule").fetchone()[0] == 0


def test_conflicting_queue_does_not_append_another_outbox_item(database):
    store = WriteStore(database)
    original = store.queue("order_parts", "conflict-key", ORDER, {"total": 412.0})
    with pytest.raises(ToolError) as error:
        store.queue("order_parts", "conflict-key", {**ORDER, "qty": 2}, {"total": 824.0})
    assert error.value.code == "idempotency_conflict"
    assert len(list_items(database)) == _count(database) == 1
    assert store.replay("order_parts", "conflict-key", ORDER) == original


def test_queue_is_atomic_across_separate_server_processes(database):
    WriteStore(database)
    with ProcessPoolExecutor(
        max_workers=3, mp_context=multiprocessing.get_context("spawn")
    ) as workers:
        results = list(workers.map(_queue_in_process, [str(database)] * 6))
    assert all(result == results[0] for result in results)
    assert len(list_items(database)) == _count(database) == 1
    assert list_items(database)[0]["outbox_id"] == results[0]["outbox_id"]


def test_enqueue_uses_caller_transaction_and_preserves_existing_compatible_database(database):
    with closing(sqlite3.connect(database, isolation_level=None)) as connection:
        ensure_schema(connection)
        with pytest.raises(ValueError, match="caller transaction"):
            enqueue(connection, "order_parts", ORDER)
        connection.execute("BEGIN IMMEDIATE")
        enqueue(connection, "order_parts", ORDER)
        assert list_items(database) == []
        connection.rollback()
        assert list_items(database) == []
        connection.execute("BEGIN IMMEDIATE")
        outbox_id = enqueue(
            connection,
            "cloud_review",
            {"question": "Inspect vibration", "idempotency_key": "do-not-forward"},
            session_id="test-session",
            trace_id="test-trace",
        )
        connection.execute(
            "UPDATE outbox SET result = ? WHERE outbox_id = ?",
            (json.dumps({"answer": "Review queued"}), outbox_id),
        )
        connection.commit()
    WriteStore(database)
    (item,) = list_items(database)
    assert item["outbox_id"] == outbox_id
    assert item["payload"] == {"question": "Inspect vibration"}
    assert item["session_id"] == "test-session"
    assert item["trace_id"] == "test-trace"
    assert item["result"] == {"answer": "Review queued"}
    assert _count(database) == 0


@pytest.mark.parametrize("key", ["", "   ", None])
def test_queue_never_replaces_missing_caller_keys(database, key):
    store = WriteStore(database)
    with pytest.raises(ToolError) as error:
        store.queue("order_parts", key, ORDER, {"total": 412.0})
    assert error.value.code == "invalid_arguments"
    assert list_items(database) == []
    assert _count(database) == 0


def test_queue_does_not_enable_later_phase_tools(database):
    store = WriteStore(database)
    with pytest.raises(ToolError) as error:
        store.queue("cloud_review", "review-key", {"question": "Review"}, {})
    assert error.value.code == "invalid_arguments"
    assert list_items(database) == []
    assert _count(database) == 0
