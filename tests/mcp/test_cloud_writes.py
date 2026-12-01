"""Offline SDK doubles enforce conditional inserts, primary reads and immutable rows."""

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Lock

import pytest
from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceNotFoundError,
    ServiceResponseError,
)
from azure.data.tables import TableEntity

from mcp_servers.common.cloud_writes import AzureWriteStore
from mcp_servers.common.models import ToolError
from mcp_servers.common.store import TableStoreError

ENDPOINT = "https://syntheticstorage.table.core.windows.net"
SECRET = "synthetic-secret-never-return"
ORDER = {
    "part_number": "SK-P300-02",
    "qty": 1,
    "deliver_to": "TRUCK-12",
    "reason": "Synthetic repair",
}
DAY = {"date": "2026-11-19", "requests": [{"job_id": "J-501"}]}
SCHEDULE = {
    "solver": "ortools",
    "assignments": [
        {
            "job_id": "J-501",
            "tech_id": "T-01",
            "tech": "Test technician",
            "site": "Test site",
            "start": "08:00",
            "end": "09:00",
        }
    ],
    "changes": [],
}


class Credential:
    def get_token(self, *_args, **_kwargs):
        raise AssertionError("Tests must not request live tokens")


def _failure(kind=ServiceResponseError, code=None):
    error = kind(f"Authorization={SECRET}; https://example.invalid/?sig={SECRET}")
    if code is not None:
        error.error_code = code
    return error


class Tables:
    def __init__(self):
        self.rows = {name: {} for name in ("idempotency", "orders", "schedule")}
        self.lock = Lock()
        self.counter = 0
        self.race = None
        self.fail_create = {}
        self.fail_get = {}
        self.fail_query = False
        self.events = []
        self.clients = []
        self.services = []

    def service(self, endpoint, **options):
        database = self
        assert endpoint == ENDPOINT
        assert options["retry_total"] == 1
        assert options["retry_to_secondary"] is False
        assert options["logging_enable"] is False

        class Service:
            closed = False

            def get_table_client(self, table_name):
                client = Client(database, table_name)
                database.clients.append(client)
                return client

            def close(self):
                self.closed = True

        service = Service()
        self.services.append(service)
        return service


class Client:
    def __init__(self, database, name):
        assert name in database.rows
        self.database = database
        self.name = name
        self.closed = False

    def get_entity(self, partition_key, row_key, **options):
        assert 1 <= options["timeout"] <= 30
        with self.database.lock:
            self.database.events.append(("get", self.name, partition_key, row_key))
            failure = self.database.fail_get.pop(self.name, None)
            if failure is not None:
                raise failure
            row = self.database.rows[self.name].get((partition_key, row_key))
            if row is None:
                raise _failure(ResourceNotFoundError, "ResourceNotFound")
            return copy.deepcopy(row)

    def create_entity(self, entity, **options):
        assert 1 <= options["timeout"] <= 30
        database = self.database
        if self.name == "idempotency" and database.race is not None:
            database.race.wait(timeout=10)
        with database.lock:
            partition, key = entity["PartitionKey"], entity["RowKey"]
            database.events.append(("create", self.name, partition, key))
            failure = database.fail_create.pop(self.name, None)
            if failure == "before":
                raise _failure()
            if (partition, key) in database.rows[self.name]:
                raise _failure(ResourceExistsError, "EntityAlreadyExists")
            database.counter += 1
            row = TableEntity(entity)
            row._metadata = {
                "timestamp": datetime(2026, 10, 30, tzinfo=UTC)
                + timedelta(microseconds=database.counter),
                "etag": f"test-etag-{database.counter}",
            }
            database.rows[self.name][partition, key] = row
            if failure == "after":
                raise _failure()
        return {}

    def query_entities(self, query_filter, *, parameters, **options):
        assert query_filter == "PartitionKey eq @tool"
        assert parameters == {"tool": "schedule_crew"}
        assert options["timeout"] == 10
        with self.database.lock:
            rows = [
                copy.deepcopy(row)
                for (partition, _), row in self.database.rows[self.name].items()
                if partition == parameters["tool"]
            ]
        yield from reversed(rows)
        if self.database.fail_query:
            raise _failure()

    def close(self):
        self.closed = True


@pytest.fixture
def cloud(monkeypatch):
    database = Tables()
    monkeypatch.setattr("azure.data.tables.TableServiceClient", database.service)
    stores = []

    def open_store():
        store = AzureWriteStore(ENDPOINT, credential=Credential())
        stores.append(store)
        return store

    yield database, open_store
    for store in stores:
        store.close()
    assert all(client.closed for client in database.clients)
    assert all(service.closed for service in database.services)


def _order(store, key="order-key", payload=None, total=412.0):
    return store.record_order(
        key, ORDER if payload is None else payload, total=total, eta="2026-11-19"
    )


def test_durable_canonical_replay_and_original_action_keys_without_encoding(cloud):
    database, open_store = cloud
    store = open_store()
    assert store.replay("order_parts", "caller-order-key", ORDER) is None
    result = _order(store, "caller-order-key")
    reopened = open_store()
    reordered = dict(reversed(list(ORDER.items())))
    assert reopened.replay("order_parts", "caller-order-key", reordered) == result
    assert _order(reopened, "caller-order-key", reordered, total=500) == result
    assert len(database.rows["orders"]) == len(database.rows["idempotency"]) == 1
    ledger = database.rows["idempotency"]["order_parts", "caller-order-key"]
    assert json.loads(ledger["request"]) == ORDER
    assert json.loads(ledger["result"]) == result
    assert result["status"] == "placed"
    assert ("order_parts", result["po_number"]) in database.rows["orders"]


def test_concurrent_conditional_creates_reconcile_to_one_winner(cloud):
    database, open_store = cloud
    stores = [open_store() for _ in range(6)]
    database.race = Barrier(len(stores))
    with ThreadPoolExecutor(max_workers=len(stores)) as workers:
        results = list(workers.map(_order, stores))
    assert all(result == results[0] for result in results)
    assert len(database.rows["idempotency"]) == len(database.rows["orders"]) == 1
    assert len([event for event in database.events if event[:2] == ("create", "idempotency")]) == 6


def test_concurrent_conflicting_payloads_fail_without_an_extra_purchase(cloud):
    database, open_store = cloud
    stores = [open_store(), open_store()]
    database.race = Barrier(2)

    def action(index):
        try:
            return _order(stores[index], payload={**ORDER, "qty": index + 1})
        except ToolError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(action, range(2)))
    assert len([result for result in results if isinstance(result, dict)]) == 1
    failures = [result for result in results if isinstance(result, ToolError)]
    assert len(failures) == 1
    assert failures[0].code == "idempotency_conflict"
    assert len(database.rows["idempotency"]) == len(database.rows["orders"]) == 1


def test_sequential_conflict_does_not_materialize_or_modify_rows(cloud):
    database, open_store = cloud
    store = open_store()
    _order(store)
    before = len(database.events)
    for action in (
        lambda: store.replay("order_parts", "order-key", {**ORDER, "qty": 2}),
        lambda: _order(store, payload={**ORDER, "qty": 2}),
    ):
        with pytest.raises(ToolError) as error:
            action()
        assert error.value.code == "idempotency_conflict"
    assert all(event[0] == "get" for event in database.events[before:])


@pytest.mark.parametrize("table", ["idempotency", "orders"])
def test_lost_create_response_is_reconciled_by_read_without_a_second_effect(cloud, table):
    database, open_store = cloud
    store = open_store()
    database.fail_create[table] = "after"
    result = _order(store)
    assert open_store().replay("order_parts", "order-key", ORDER) == result
    assert len(database.rows["idempotency"]) == len(database.rows["orders"]) == 1


def test_unknown_commit_with_no_winner_reports_failure_and_same_key_can_retry(cloud):
    database, open_store = cloud
    store = open_store()
    database.fail_create["idempotency"] = "before"
    with pytest.raises(TableStoreError, match="retry the same action key") as error:
        _order(store)
    assert SECRET not in str(error.value)
    assert all(not rows for rows in database.rows.values())
    assert _order(open_store())["status"] == "placed"
    assert len(database.rows["orders"]) == 1


def test_projection_failure_never_acknowledges_success_and_replay_repairs_it(cloud):
    database, open_store = cloud
    database.fail_create["orders"] = "before"
    with pytest.raises(TableStoreError, match="projection"):
        _order(open_store())
    ledger = database.rows["idempotency"]["order_parts", "order-key"]
    expected = json.loads(ledger["result"])
    assert len(database.rows["idempotency"]) == 1
    assert not database.rows["orders"]
    assert open_store().replay("order_parts", "order-key", ORDER) == expected
    assert len(database.rows["orders"]) == 1
    assert json.loads(ledger["result"]) == expected


def test_old_schedule_repair_never_clobbers_latest_server_commit(cloud, monkeypatch):
    database, open_store = cloud
    store = open_store()
    timestamps = iter(["2026-10-30T12:00:00Z", "2026-10-30T11:00:00Z", "2026-10-30T10:00:00Z"])
    monkeypatch.setattr("mcp_servers.common.cloud_writes._timestamp", lambda: next(timestamps))
    assert store.get_schedule(DAY["date"]) is None
    database.fail_create["schedule"] = "before"
    with pytest.raises(TableStoreError):
        store.record_schedule("old-action", DAY, SCHEDULE)
    first = json.loads(database.rows["idempotency"]["schedule_crew", "old-action"]["result"])
    revised = {
        **SCHEDULE,
        "assignments": [{**SCHEDULE["assignments"][0], "tech_id": "T-02", "start": "09:00"}],
    }
    latest = store.record_schedule("new-action", DAY, revised)
    another_date = {**DAY, "date": "2026-11-20"}
    other = store.record_schedule("other-date", another_date, SCHEDULE)
    assert open_store().replay("schedule_crew", "old-action", DAY) == first
    assert store.record_schedule("old-action", DAY, revised) == first
    assert open_store().get_schedule(DAY["date"]) == latest
    assert store.get_schedule(another_date["date"]) == other
    assert store.get_schedule("2026-11-21") is None
    assert len(database.rows["schedule"]) == 3


def test_get_schedule_repairs_newest_committed_but_unmaterialized_action(cloud):
    database, open_store = cloud
    store = open_store()
    database.fail_create["schedule"] = "before"
    with pytest.raises(TableStoreError):
        store.record_schedule("schedule-key", DAY, SCHEDULE)
    assert not database.rows["schedule"]
    result = open_store().get_schedule(DAY["date"])
    assert result == {**SCHEDULE, "status": "scheduled"}
    assert len(database.rows["schedule"]) == 1


def test_order_approval_guard_writes_nothing_and_exact_boundary_is_allowed(cloud):
    database, open_store = cloud
    store = open_store()
    with pytest.raises(ToolError) as error:
        _order(store, total=1000.01)
    assert error.value.code == "approval_required"
    assert not database.events
    assert all(not rows for rows in database.rows.values())
    assert _order(store, total=1000)["total"] == 1000


def test_missing_server_timestamp_is_not_replaced_by_client_creation_time(cloud):
    database, open_store = cloud
    store = open_store()
    store.record_schedule("schedule-key", DAY, SCHEDULE)
    database.rows["idempotency"]["schedule_crew", "schedule-key"]._metadata = {}
    with pytest.raises(TableStoreError, match="invalid commit"):
        store.get_schedule(DAY["date"])


@pytest.mark.parametrize(
    "value", ["x" * 32769, [[[[[[float("inf")]]]]]]], ids=["oversized", "nonfinite"]
)
def test_unbounded_or_nonfinite_payloads_never_reach_a_provider(cloud, value):
    database, open_store = cloud
    with pytest.raises(ToolError, match="bounded, finite JSON"):
        _order(open_store(), payload={**ORDER, "reason": value})
    assert not database.events


@pytest.mark.parametrize("total", [float("inf"), float("nan"), -1, True])
def test_invalid_order_totals_write_nothing(cloud, total):
    database, open_store = cloud
    with pytest.raises(ToolError) as error:
        _order(open_store(), total=total)
    assert error.value.code == "invalid_arguments"
    assert not database.events


@pytest.mark.parametrize(
    "key",
    [
        "",
        " ",
        "bad/key",
        "bad\\key",
        "bad#key",
        "bad?key",
        "\x00key",
        "\x7fkey",
        "\x85key",
        "\ud800",
        "x" * 1025,
    ],
)
def test_invalid_action_keys_are_rejected_before_provider_access(cloud, key):
    database, open_store = cloud
    store = open_store()
    for action in (
        lambda: store.replay("order_parts", key, ORDER),
        lambda: _order(store, key),
        lambda: store.record_schedule(key, DAY, SCHEDULE),
    ):
        with pytest.raises(ToolError) as error:
            action()
        assert error.value.code == "invalid_arguments"
    assert not database.events


@pytest.mark.parametrize(
    ("field", "corrupt"),
    [
        ("request", "[]"),
        ("request", '{"qty":1,"qty":2}'),
        ("request", '{"unsafe":NaN}'),
        ("result", "null"),
        ("result", '{"status":"placed"}'),
        ("result", '{"status":NaN}'),
        ("result", 123),
        ("created_at", SECRET),
    ],
)
def test_untrusted_ledger_values_are_explicit_secret_safe_failures(cloud, field, corrupt):
    database, open_store = cloud
    store = open_store()
    _order(store)
    database.rows["idempotency"]["order_parts", "order-key"][field] = corrupt
    with pytest.raises(TableStoreError, match="invalid commit") as error:
        store.replay("order_parts", "order-key", ORDER)
    assert SECRET not in str(error.value)


@pytest.mark.parametrize(
    "payload", [{1: "not-string-key"}, {"nan": float("nan")}, {"bad": object()}]
)
def test_non_json_or_nonfinite_arguments_never_commit(cloud, payload):
    database, open_store = cloud
    with pytest.raises(ToolError):
        _order(open_store(), payload=payload)
    assert not database.events


def test_projection_corruption_and_query_failure_are_not_success_shaped_defaults(cloud):
    database, open_store = cloud
    store = open_store()
    result = _order(store)
    database.rows["orders"]["order_parts", result["po_number"]]["result"] = "{}"
    with pytest.raises(TableStoreError, match="differs"):
        store.replay("order_parts", "order-key", ORDER)
    store.record_schedule("schedule-key", DAY, SCHEDULE)
    database.fail_query = True
    with pytest.raises(TableStoreError, match="query") as error:
        store.get_schedule(DAY["date"])
    assert SECRET not in str(error.value)


def test_missing_table_is_not_mistaken_for_missing_entity_and_cloud_queue_is_rejected(cloud):
    database, open_store = cloud
    store = open_store()
    database.fail_get["idempotency"] = _failure(ResourceNotFoundError, "TableNotFound")
    with pytest.raises(TableStoreError, match="lookup"):
        _order(store)
    assert all(not rows for rows in database.rows.values())
    with pytest.raises(ToolError) as error:
        store.queue("order_parts", "queue-key", ORDER, {})
    assert error.value.code == "unsupported_write_mode"


def test_clients_close_idempotently_and_initialization_failure_is_secret_safe(cloud, monkeypatch):
    database, open_store = cloud
    store = open_store()
    store.close()
    store.close()
    assert all(client.closed for client in database.clients)
    assert all(service.closed for service in database.services)
    with pytest.raises(TableStoreError, match="closed"):
        store.replay("order_parts", "closed", ORDER)

    def fail_service(*_args, **_kwargs):
        raise _failure(HttpResponseError)

    monkeypatch.setattr("azure.data.tables.TableServiceClient", fail_service)
    with pytest.raises(TableStoreError) as error:
        AzureWriteStore(ENDPOINT, credential=Credential())
    assert SECRET not in str(error.value)
