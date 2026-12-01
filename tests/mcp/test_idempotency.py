"""Replay and execution effects share one durable local transaction."""

import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import pytest

from local_runtime.outbox import enqueue, list_items
from mcp_servers.common.idempotency import WriteStore
from mcp_servers.common.models import ToolError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ORDER = {
    "part_number": "SK-P300-02",
    "qty": 1,
    "deliver_to": "TRUCK-12",
    "reason": "E42 repair",
}


@pytest.fixture
def database():
    path = PROJECT_ROOT / ".pytest_cache" / "idempotency-cases" / uuid4().hex / "outbox.db"
    path.parent.mkdir(parents=True)
    return path


def _count(database, table):
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_order_persists_and_replays_original_result_from_canonical_request(database):
    store = WriteStore(database)
    assert store.replay("order_parts", "caller-order-key", ORDER) is None
    result = store.record_order("caller-order-key", ORDER, total=412.0, eta="2026-11-19")
    reordered = dict(reversed(list(ORDER.items())))
    reopened = WriteStore(database)
    assert reopened.replay("order_parts", "caller-order-key", reordered) == result
    assert (
        reopened.record_order("caller-order-key", reordered, total=500.0, eta="2026-11-20")
        == result
    )
    assert result == {
        "status": "placed",
        "po_number": result["po_number"],
        "eta": "2026-11-19",
        "total": 412.0,
    }
    with closing(sqlite3.connect(database)) as connection:
        columns = connection.execute("PRAGMA table_info(idempotency)").fetchall()
        assert [row[1] for row in columns] == [
            "PartitionKey",
            "RowKey",
            "request",
            "result",
            "created_at",
        ]
        assert [row[5] for row in columns] == [1, 2, 0, 0, 0]
        row = connection.execute(
            'SELECT "PartitionKey", "RowKey", request, result FROM idempotency'
        ).fetchone()
        assert row[:2] == ("order_parts", "caller-order-key")
        assert row[2] == json.dumps(
            ORDER, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        assert json.loads(row[3]) == result
        order = connection.execute("SELECT po_number, request, result FROM orders").fetchone()
        assert order[0] == result["po_number"]
        assert json.loads(order[1]) == ORDER
        assert json.loads(order[2]) == result
    assert _count(database, "orders") == 1
    assert list_items(database) == []


def test_conflicting_order_is_explicit_and_does_not_add_writes(database):
    store = WriteStore(database)
    result = store.record_order("same-key", ORDER, total=412.0, eta="2026-11-19")
    for action in (
        lambda: store.replay("order_parts", "same-key", {**ORDER, "qty": 2}),
        lambda: store.record_order("same-key", {**ORDER, "qty": 2}, total=824.0, eta="2026-11-19"),
    ):
        with pytest.raises(ToolError) as error:
            action()
        assert error.value.code == "idempotency_conflict"
        assert ORDER["reason"] not in error.value.message
    assert store.replay("order_parts", "same-key", ORDER) == result
    assert _count(database, "orders") == _count(database, "idempotency") == 1
    assert list_items(database) == []


@pytest.mark.parametrize("failure", ["callback", "result_encoding"])
def test_failed_effect_and_incomplete_result_roll_back_and_allow_retry(database, failure):
    store = WriteStore(database)

    def failing(connection):
        enqueue(connection, "order_parts", ORDER)
        if failure == "callback":
            raise RuntimeError("callback failed")
        return {"not_json": object()}

    expected_error = RuntimeError if failure == "callback" else TypeError
    with pytest.raises(expected_error):
        store.execute("order_parts", "retry-key", ORDER, failing)
    assert _count(database, "idempotency") == 0
    assert list_items(database) == []
    assert store.replay("order_parts", "retry-key", ORDER) is None
    result = store.execute(
        "order_parts",
        "retry-key",
        ORDER,
        lambda connection: {"outbox_id": enqueue(connection, "order_parts", ORDER)},
    )
    assert list_items(database)[0]["outbox_id"] == result["outbox_id"]
    assert _count(database, "idempotency") == 1


def test_execute_serializes_concurrent_instances_and_runs_callback_once(database):
    stores = [WriteStore(database) for _ in range(6)]
    ready = Barrier(len(stores))

    def run(store):
        ready.wait(timeout=10)

        def effect(connection):
            outbox_id = enqueue(connection, "order_parts", ORDER)
            time.sleep(0.05)
            return {"outbox_id": outbox_id, "total": 412.0}

        return store.execute("order_parts", "concurrent-key", ORDER, effect)

    with ThreadPoolExecutor(max_workers=len(stores)) as workers:
        results = list(workers.map(run, stores))
    assert all(result == results[0] for result in results)
    assert len(list_items(database)) == _count(database, "idempotency") == 1


def test_replay_never_observes_an_uncommitted_effect(database):
    store = WriteStore(database)
    observer = WriteStore(database)
    started = Event()
    release = Event()

    def effect(connection):
        outbox_id = enqueue(connection, "order_parts", ORDER)
        started.set()
        if not release.wait(timeout=10):
            raise TimeoutError("test did not release transaction")
        return {"outbox_id": outbox_id}

    with ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(store.execute, "order_parts", "in-flight", ORDER, effect)
        try:
            assert started.wait(timeout=10)
            assert observer.replay("order_parts", "in-flight", ORDER) is None
            assert list_items(database) == []
        finally:
            release.set()
        result = future.result(timeout=10)
    assert observer.replay("order_parts", "in-flight", ORDER) == result


def test_approval_guard_writes_nothing_and_exact_boundary_is_allowed(database):
    store = WriteStore(database)
    with pytest.raises(ToolError) as error:
        store.record_order("approval-key", ORDER, total=1000.01, eta="2026-11-19")
    assert error.value.code == "approval_required"
    for table in ("idempotency", "orders", "schedule", "outbox"):
        assert _count(database, table) == 0
    assert (
        store.record_order("approval-key", ORDER, total=1000.0, eta="2026-11-19")["total"] == 1000.0
    )
    assert _count(database, "orders") == _count(database, "idempotency") == 1


def test_latest_schedule_keeps_independent_dates_and_old_replays(database):
    store = WriteStore(database)
    original = {
        "solver": "ortools",
        "assignments": [{"job_id": "J-501", "tech": "T-01", "start": "08:00"}],
        "changes": [{"job_id": "J-501", "to": "T-01"}],
    }
    revised = {
        **original,
        "assignments": [{"job_id": "J-501", "tech": "T-02", "start": "09:00"}],
        "changes": [{"job_id": "J-501", "from": "T-01", "to": "T-02"}],
    }
    today = {"date": "2026-11-19", "requests": [{"job_id": "J-501"}]}
    later = {**today, "date": "2026-11-20"}
    assert store.get_schedule(today["date"]) is None
    store.record_order("shared-key", ORDER, total=412.0, eta="2026-11-19")
    first = store.record_schedule("shared-key", today, original)
    second_date = store.record_schedule("other-date", later, original)
    latest = store.record_schedule(
        "revision-key",
        {**today, "requests": [{"job_id": "J-501", "preferred_tech": "T-02"}]},
        revised,
    )
    assert store.record_schedule("shared-key", today, revised) == first
    reopened = WriteStore(database)
    assert reopened.get_schedule(today["date"]) == latest == {**revised, "status": "scheduled"}
    assert reopened.get_schedule(later["date"]) == second_date
    assert reopened.get_schedule("2026-11-21") is None
    assert _count(database, "schedule") == 2
    assert _count(database, "idempotency") == 4
    assert _count(database, "orders") == 1
    assert list_items(database) == []


def test_write_store_refuses_snapshot_path_without_creating_it(database):
    snapshot = database.with_name("field.db")
    with pytest.raises(ValueError, match="outbox.db"):
        WriteStore(snapshot)
    assert not snapshot.exists()
