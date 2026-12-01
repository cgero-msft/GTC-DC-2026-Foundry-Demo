"""Parts behavior against real snapshots and durable local writes."""

import csv
import json
import os
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from mcp_servers.common.idempotency import WriteStore
from mcp_servers.common.models import OrderPartsArgs, ToolError
from mcp_servers.common.runtime import ServerContext, ServerSettings
from mcp_servers.common.seed_schema import SEED_COLUMNS
from mcp_servers.common.store import SqliteStore
from mcp_servers.parts.server import create_tools

SNAPSHOT_AT = "2026-10-27T18:00:00Z"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ORDER = {
    "part_number": "SK-P300-02",
    "qty": 1,
    "deliver_to": "TRUCK-12",
    "reason": "E42 on PMP-003",
    "idempotency_key": "test-order",
}


def _snapshot(path: Path, *, empty: bool = False) -> SqliteStore:
    parts = [
        ["SK-P300-02", "Mechanical seal kit, P-300", "P-300", "412.00"],
        ["BRG-6205-P300", "Bearing set, P-300", "P-300", "86.00"],
        ["MTR-T200", "Fan motor, T-200", "T-200", "1240.00"],
        ["EXACT", "Decimal boundary", "P-300", "0.1"],
        ["FRACTION", "Fractional price", "P-300", "0.07"],
        ["SUBCENT", "Sub-cent price", "P-300", "0.33333"],
    ]
    rows = (
        {}
        if empty
        else {
            "assets": [
                ["PMP-003", "Pump 3", "HydroFlow P-300", "Riverside", "2020-04-06", "P-300 Manual"],
                ["FAN-201", "Fan", "AeroCool T-200", "Riverside", "2021-01-01", "Fan Manual"],
            ],
            "parts": parts,
            "stock": [
                [part[0], location, qty]
                for part in parts
                for location, qty in [("TRUCK-12", "0"), ("TRUCK-15", "1"), ("DEPOT-B", "4")]
            ],
        }
    )
    seed = path / "seed"
    seed.mkdir(parents=True)
    for table, columns in SEED_COLUMNS.items():
        with (seed / f"{table}.csv").open("w", encoding="utf-8", newline="") as output:
            csv.writer(output).writerows([columns, *rows.get(table, [])])
    return SqliteStore.from_csv(seed, path / "field.db", snapshot_at=SNAPSHOT_AT)


@pytest.fixture
def context(tmp_path: Path):
    with _snapshot(tmp_path) as store:
        yield ServerContext(
            store,
            WriteStore(tmp_path / "outbox.db"),
            ServerSettings(data=tmp_path, demo_date=date(2026, 11, 18)),
        )


def _call(context: ServerContext, name: str, **arguments):
    tool = next(tool for tool in create_tools(context) if tool.name == name)
    return tool.handler(tool.model.model_validate(arguments))


def _write_counts(path: Path) -> tuple[int, int]:
    with sqlite3.connect(path) as database:
        return (
            database.execute("SELECT COUNT(*) FROM idempotency").fetchone()[0],
            database.execute("SELECT COUNT(*) FROM outbox").fetchone()[0],
        )


@pytest.mark.parametrize(
    ("model", "keyword", "expected"),
    [
        ("p-300", "SEAL", ["SK-P300-02"]),
        ("hydroflow p-300", "sK-p300", ["SK-P300-02"]),
        ("P-300", "6205", ["BRG-6205-P300"]),
        ("AEROCOOL T-200", "motor", ["MTR-T200"]),
        ("T-200", "seal", []),
        ("Invented P-300", "seal", []),
        ("HydroFlow", "seal", []),
        ("P300", "seal", []),
        ("P-300", "mechanical gasket", []),
    ],
)
def test_find_part_uses_registered_model_mapping_and_literal_keyword(
    context, model, keyword, expected
):
    result = _call(context, "find_part", asset_model=model, keyword=keyword)
    assert [part["part_number"] for part in result["items"]] == expected
    for part in result["items"]:
        assert set(part) == {"part_number", "description", "unit_price"}


@pytest.mark.parametrize("locations", [None, [], ["TRUCK-12", "DEPOT-B"]])
def test_stock_is_exact_facts_with_snapshot_timestamp(context, locations):
    result = _call(context, "check_stock", part_number="SK-P300-02", locations=locations)
    all_stock = [
        {"location": "DEPOT-B", "qty": 4},
        {"location": "TRUCK-12", "qty": 0},
        {"location": "TRUCK-15", "qty": 1},
    ]
    assert result == {
        "part_number": "SK-P300-02",
        "description": "Mechanical seal kit, P-300",
        "unit_price": 412.0,
        "stock": all_stock
        if locations is None
        else [row for row in all_stock if row["location"] in locations],
        "as_of": SNAPSHOT_AT,
    }


@pytest.mark.parametrize(
    ("name", "arguments", "code"),
    [
        ("check_stock", {"part_number": "absent"}, "not_found"),
        (
            "check_stock",
            {"part_number": "SK-P300-02", "locations": ["Truck 12"]},
            "invalid_location",
        ),
        (
            "check_stock",
            {"part_number": "SK-P300-02", "locations": ["TRUCK-12", "ABSENT"]},
            "invalid_location",
        ),
        ("order_parts", {**ORDER, "part_number": "absent"}, "not_found"),
        ("order_parts", {**ORDER, "deliver_to": "Truck 12"}, "invalid_location"),
        ("order_parts", {**ORDER, "deliver_to": "truck-12"}, "invalid_location"),
    ],
)
def test_unknown_parts_and_noncanonical_locations_fail_without_writes(
    context, tmp_path, name, arguments, code
):
    with pytest.raises(ToolError) as raised:
        _call(context, name, **arguments)
    assert raised.value.code == code
    assert _write_counts(tmp_path / "outbox.db") == (0, 0)


@pytest.mark.parametrize("qty", [0, -1, 1.2, "1", True])
def test_order_requires_strict_positive_whole_quantity(qty):
    with pytest.raises(ValidationError):
        OrderPartsArgs.model_validate({**ORDER, "qty": qty})


@pytest.mark.parametrize("mode", ["queue", "execute"])
@pytest.mark.parametrize(
    ("part_number", "qty", "total", "approval"),
    [
        ("SK-P300-02", 2, 824.0, False),
        ("SK-P300-02", 3, 1236.0, True),
        ("MTR-T200", 1, 1240.0, True),
        ("EXACT", 10000, 1000.0, False),
        ("EXACT", 10001, 1000.1, True),
        ("FRACTION", 14285, 999.95, False),
        ("FRACTION", 14286, 1000.02, True),
        ("SUBCENT", 3, 1.0, False),
        ("EXACT", 10**30, 1e29, True),
    ],
)
def test_decimal_approval_boundary_never_writes_above_limit(
    context, tmp_path, mode, part_number, qty, total, approval
):
    original = (tmp_path / "field.db").read_bytes()
    context = ServerContext(
        context.store, context.writes, context.settings.model_copy(update={"write_mode": mode})
    )
    result = _call(context, "order_parts", **{**ORDER, "part_number": part_number, "qty": qty})
    assert result["total"] == total
    assert type(result["total"]) is float
    if approval:
        assert result == {"status": "needs_approval", "total": total}
        assert _write_counts(tmp_path / "outbox.db") == (0, 0)
    else:
        assert result["status"] == ("queued" if mode == "queue" else "placed")
        assert _write_counts(tmp_path / "outbox.db") == (1, 1 if mode == "queue" else 0)
    assert (tmp_path / "field.db").read_bytes() == original


@pytest.mark.parametrize("mode", ["queue", "execute"])
def test_order_replay_survives_reopen_before_reading_catalog_or_changed_settings(
    context, tmp_path, mode
):
    context = ServerContext(
        context.store, context.writes, context.settings.model_copy(update={"write_mode": mode})
    )
    first = _call(context, "order_parts", **ORDER)
    assert _call(context, "order_parts", **ORDER) == first
    if mode == "queue":
        assert set(first) == {"status", "outbox_id", "total"}
        with sqlite3.connect(tmp_path / "outbox.db") as database:
            payload = json.loads(database.execute("SELECT payload FROM outbox").fetchone()[0])
        assert payload == {key: value for key, value in ORDER.items() if key != "idempotency_key"}
    else:
        assert set(first) == {"status", "po_number", "eta", "total"}
        assert first["eta"] == "2026-11-19"
        assert first["po_number"]
    with _snapshot(tmp_path / "new-snapshot", empty=True) as empty_store:
        reopened = ServerContext(
            empty_store,
            WriteStore(tmp_path / "outbox.db"),
            ServerSettings(
                write_mode="execute" if mode == "queue" else "queue", demo_date=date(2027, 1, 1)
            ),
        )
        assert _call(reopened, "order_parts", **ORDER) == first
    assert _write_counts(tmp_path / "outbox.db") == (1, 1 if mode == "queue" else 0)


@pytest.mark.parametrize("mode", ["queue", "execute"])
@pytest.mark.parametrize("change", [{"qty": 2}, {"reason": "Different"}, {"deliver_to": "DEPOT-B"}])
def test_reused_key_with_changed_payload_is_an_explicit_conflict(context, tmp_path, mode, change):
    context = ServerContext(
        context.store, context.writes, context.settings.model_copy(update={"write_mode": mode})
    )
    first = _call(context, "order_parts", **ORDER)
    reopened = ServerContext(context.store, WriteStore(tmp_path / "outbox.db"), context.settings)
    with pytest.raises(ToolError) as raised:
        _call(reopened, "order_parts", **{**ORDER, **change})
    assert raised.value.code == "idempotency_conflict"
    assert _call(reopened, "order_parts", **ORDER) == first
    assert _write_counts(tmp_path / "outbox.db") == (1, 1 if mode == "queue" else 0)


def test_execute_eta_calendar_overflow_is_explicit_and_writes_nothing(context, tmp_path):
    context = ServerContext(
        context.store,
        context.writes,
        context.settings.model_copy(update={"write_mode": "execute", "demo_date": date.max}),
    )
    with pytest.raises(ToolError) as raised:
        _call(context, "order_parts", **ORDER)
    assert raised.value.code == "invalid_date"
    assert _write_counts(tmp_path / "outbox.db") == (0, 0)


def test_unrepresentable_total_is_explicit_and_writes_nothing(context, tmp_path):
    with pytest.raises(ToolError) as raised:
        _call(context, "order_parts", **{**ORDER, "qty": 10**400})
    assert raised.value.code == "invalid_total"
    assert _write_counts(tmp_path / "outbox.db") == (0, 0)


@pytest.mark.parametrize("isolated", [False, True])
def test_entry_point_supports_module_and_isolated_absolute_script(isolated):
    script = PROJECT_ROOT / "src" / "mcp_servers" / "parts" / "server.py"
    arguments = ["-I", "-B", str(script)] if isolated else ["-m", "mcp_servers.parts.server"]
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    result = subprocess.run(
        [sys.executable, *arguments, "--help"],
        cwd=PROJECT_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "--stdio" in result.stdout
    assert not result.stderr
