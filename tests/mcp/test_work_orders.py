"""Work-order tools read only temporary, real SQLite snapshots."""

import asyncio
import csv
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from mcp_servers.common.idempotency import WriteStore
from mcp_servers.common.models import GetVibrationTrendArgs, GetWorkOrdersArgs, ToolError
from mcp_servers.common.runtime import ServerContext, ServerSettings
from mcp_servers.common.seed_schema import SEED_COLUMNS
from mcp_servers.common.store import SqliteStore
from mcp_servers.work_orders.server import create_tools

SNAPSHOT_AT = "2026-10-27T18:00:00Z"
PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def context(tmp_path: Path):
    rows = {
        "assets": [
            ["PMP-003", "Pump 3", "HydroFlow P-300", "Riverside", "2020-04-06", "P-300 Manual"],
            ["PMP-EMPTY", "Unused pump", "HydroFlow P-300", "Riverside", "2020-01-01", "Manual"],
        ],
        "workorders": [
            [
                "WO-001",
                "PMP-003",
                "2026-11-17",
                "E42",
                "Latest seal",
                "Check alignment",
                '["SK-P300-02"]',
                "closed",
            ],
            [
                "WO-900",
                "PMP-003",
                "2026-08-11",
                "E42",
                "First seal",
                "No laser tool",
                '["SK-P300-02"]',
                "closed",
            ],
            [
                "WO-700",
                "PMP-003",
                "2026-09-08",
                "E17",
                "Bearing",
                "Over-temperature",
                "[]",
                "closed",
            ],
            [
                "WO-800",
                "PMP-003",
                "2026-09-08",
                "E42",
                "Seal",
                "Flush clear",
                '["SK-P300-02"]',
                "closed",
            ],
        ],
        "vibration": [
            ["PMP-003", month, value, "mm/s RMS"]
            for month, value in [
                ("2026-11", "4.4"),
                ("2026-06", "3.3"),
                ("2026-08", "3.4"),
                ("2026-10", "4.4"),
                ("2026-05", "3.2"),
                ("2026-09", "3.9"),
                ("2026-07", "3.4"),
            ]
        ],
    }
    seed = tmp_path / "seed"
    seed.mkdir()
    for table, columns in SEED_COLUMNS.items():
        with (seed / f"{table}.csv").open("w", encoding="utf-8", newline="") as output:
            csv.writer(output).writerows([columns, *rows.get(table, [])])
    with SqliteStore.from_csv(seed, tmp_path / "field.db", snapshot_at=SNAPSHOT_AT) as store:
        yield ServerContext(
            store, WriteStore(tmp_path / "outbox.db"), ServerSettings(data=tmp_path)
        )


def _call(context: ServerContext, name: str, **arguments):
    tool = next(tool for tool in create_tools(context) if tool.name == name)
    return tool.handler(tool.model.model_validate(arguments))


def test_asset_and_history_shapes_preserve_snapshot_without_writes(context, tmp_path):
    original = (tmp_path / "field.db").read_bytes()
    assert _call(context, "get_asset", asset_id="PMP-003") == {
        "asset_id": "PMP-003",
        "name": "Pump 3",
        "model": "HydroFlow P-300",
        "site": "Riverside",
        "installed": "2020-04-06",
        "manual": "P-300 Manual",
    }
    history = _call(context, "get_work_orders", asset_id="PMP-003")
    assert history["as_of"] == SNAPSHOT_AT
    assert [row["wo_id"] for row in history["items"]] == [
        "WO-900",
        "WO-700",
        "WO-800",
        "WO-001",
    ]
    assert set(history["items"][0]) == {
        "wo_id",
        "date",
        "fault_code",
        "summary",
        "tech_notes",
        "parts_used",
        "status",
    }
    assert history["items"][0]["parts_used"] == ["SK-P300-02"]
    assert (tmp_path / "field.db").read_bytes() == original


def test_history_combines_exact_fault_with_inclusive_since(context):
    history = _call(
        context, "get_work_orders", asset_id="PMP-003", fault_code="E42", since="2026-09-08"
    )
    assert [row["wo_id"] for row in history["items"]] == ["WO-800", "WO-001"]
    assert _call(context, "get_work_orders", asset_id="PMP-003", fault_code="e42") == {
        "items": [],
        "as_of": SNAPSHOT_AT,
    }
    assert _call(context, "get_work_orders", asset_id="PMP-EMPTY") == {
        "items": [],
        "as_of": SNAPSHOT_AT,
    }


def test_vibration_takes_latest_readings_then_orders_chronologically(context):
    trend = _call(context, "get_vibration_trend", asset_id="PMP-003", months=3)
    assert trend == {
        "asset_id": "PMP-003",
        "unit": "mm/s RMS",
        "points": [
            {"month": "2026-09", "avg": 3.9},
            {"month": "2026-10", "avg": 4.4},
            {"month": "2026-11", "avg": 4.4},
        ],
        "as_of": SNAPSHOT_AT,
    }
    default = _call(context, "get_vibration_trend", asset_id="PMP-003")
    assert [point["month"] for point in default["points"]] == [
        "2026-06",
        "2026-07",
        "2026-08",
        "2026-09",
        "2026-10",
        "2026-11",
    ]
    assert len(_call(context, "get_vibration_trend", asset_id="PMP-003", months=99)["points"]) == 7
    assert _call(context, "get_vibration_trend", asset_id="PMP-EMPTY")["points"] == []


@pytest.mark.parametrize("name", ["get_asset", "get_work_orders", "get_vibration_trend"])
def test_unknown_asset_is_not_an_empty_success(context, name):
    with pytest.raises(ToolError) as raised:
        _call(context, name, asset_id="ABSENT")
    assert raised.value.code == "not_found"


@pytest.mark.parametrize("months", [0, -1, 1.5, "3", True])
def test_vibration_arguments_require_positive_integer_months(months):
    with pytest.raises(ValidationError):
        GetVibrationTrendArgs.model_validate({"asset_id": "PMP-003", "months": months})


@pytest.mark.parametrize("since", ["2026-02-30", "not-a-date"])
def test_history_rejects_invalid_since_dates(since):
    with pytest.raises(ValidationError):
        GetWorkOrdersArgs.model_validate({"asset_id": "PMP-003", "since": since})


@pytest.mark.parametrize("isolated", [False, True])
def test_entry_point_supports_module_and_isolated_absolute_script(isolated):
    script = PROJECT_ROOT / "src" / "mcp_servers" / "work_orders" / "server.py"
    arguments = (
        ["-I", "-B", str(script)]
        if isolated
        else [
            "-m",
            "mcp_servers.work_orders.server",
        ]
    )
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


def test_local_mcp_async_dispatch_preserves_sqlite_reads(context, monkeypatch):
    from mcp.types import CallToolRequestParams

    from mcp_servers.common import runtime

    callbacks = {}
    monkeypatch.setattr(runtime, "Server", lambda _name, **kwargs: callbacks.update(kwargs))
    tools = create_tools(context)
    assert [tool.name for tool in tools] == [
        "get_asset", "get_work_orders", "get_vibration_trend"
    ]
    runtime.build_server("work-orders", tools)

    async def scenario():
        for tool in tools:
            result = await callbacks["on_call_tool"](
                None, CallToolRequestParams(name=tool.name, arguments={"asset_id": "PMP-003"})
            )
            value = result.model_dump(by_alias=True)
            assert not value["isError"]
            assert value["structuredContent"] == _call(context, tool.name, asset_id="PMP-003")

    asyncio.run(scenario())


def test_local_read_queue_startup_and_tools_never_import_cloud_sdks(context):
    script = """
import importlib.abc, sys, asyncio
class BlockCloud(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'azure', 'agent_framework', 'agent_framework_foundry', 'openai'}:
            raise AssertionError('Forbidden cloud import: ' + fullname)
sys.meta_path.insert(0, BlockCloud())
from mcp_servers.common import runtime
from mcp_servers.work_orders.server import create_tools
from mcp.types import CallToolRequestParams
callbacks = {}
runtime.Server = lambda name, **kwargs: callbacks.update(kwargs)
import uvicorn
def serve(*args, **kwargs):
    async def calls():
        for name in ('get_asset', 'get_work_orders', 'get_vibration_trend'):
            result = await callbacks['on_call_tool'](
                None, CallToolRequestParams(name=name, arguments={'asset_id': 'PMP-003'})
            )
            assert not result.model_dump(by_alias=True)['isError']
    asyncio.run(calls())
uvicorn.run = serve
assert runtime.run_server('work-orders', create_tools, [
    '--backend', 'sqlite', '--write-mode', 'queue', '--data', sys.argv[1], '--outbox', sys.argv[2]
]) == 0
assert not any(name.startswith(('azure.', 'agent_framework.', 'openai.')) for name in sys.modules)
"""
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    environment["MCP_DIAGNOSIS_ENABLED"] = "0"
    environment["MCP_API_KEY"] = "synthetic-test-key"
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(context.settings.data),
         str(context.settings.data / "isolated-outbox")],
        cwd=PROJECT_ROOT, env=environment, capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
