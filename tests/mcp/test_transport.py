import asyncio
import importlib
import importlib.util
import json
import os
import sqlite3
import sys
import xml.etree.ElementTree as ET
from contextlib import AsyncExitStack
from datetime import date
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from statistics import median

import httpx2
import pytest
from mcp import Client, ClientSession, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

from mcp_servers.common.runtime import build_http_app, build_server

ROOT = Path(__file__).resolve().parents[2]
HAS_ORTOOLS = importlib.util.find_spec("ortools") is not None
EXPECTED_TOOLS = {
    "work_orders": {"get_asset", "get_work_orders", "get_vibration_trend"},
    "parts": {"find_part", "check_stock", "order_parts"},
    "scheduling": {"get_crew_schedule", "schedule_crew"},
}


def _value(result):
    value = result.model_dump(by_alias=True)["structuredContent"]
    assert isinstance(value, dict)
    assert json.loads(result.content[0].text) == value
    return value


def _is_error(result):
    return result.model_dump(by_alias=True)["isError"]


def _server_params(name, context):
    return StdioServerParameters(
        command=sys.executable,
        args=[
            "-I",
            "-B",
            str(ROOT / "src" / "mcp_servers" / name / "server.py"),
            "--stdio",
            "--backend",
            "sqlite",
            "--write-mode",
            context.settings.write_mode,
            "--data",
            str(context.settings.data),
            "--outbox",
            str(context.settings.outbox),
        ],
        env={
            "DEMO_DATE": "2026-11-18",
            "SCHEDULER": "ortools",
            **{
                name: os.environ[name]
                for name in ("PATH", "SYSTEMROOT", "TEMP")
                if name in os.environ
            },
        },
        cwd=context.settings.outbox,
    )


async def _exercise_tools(client, server_name):
    tools = (await client.list_tools()).tools
    assert {tool.name for tool in tools} == EXPECTED_TOOLS[server_name]
    for tool in tools:
        schema = tool.model_dump(by_alias=True)["inputSchema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert tool.description
    if server_name == "work_orders":
        asset = _value(await client.call_tool("get_asset", {"asset_id": "PMP-003"}))
        assert asset["manual"] == "P-300 Service Manual"
        history = _value(
            await client.call_tool(
                "get_work_orders",
                {
                    "asset_id": "PMP-003",
                    "fault_code": "E42",
                    "since": "2026-08-11",
                },
            )
        )
        assert len(history["items"]) == 8
        trend = _value(await client.call_tool("get_vibration_trend", {"asset_id": "PMP-003"}))
        assert trend["points"][-1] == {"month": "2026-11", "avg": 4.4}
    elif server_name == "parts":
        parts = _value(
            await client.call_tool("find_part", {"asset_model": "P-300", "keyword": "seal"})
        )
        assert parts["items"][0]["part_number"] == "SK-P300-02"
        stock = _value(await client.call_tool("check_stock", {"part_number": "SK-P300-02"}))
        assert {item["location"]: item["qty"] for item in stock["stock"]}["DEPOT-B"] == 4
        payload = {
            "part_number": "SK-P300-02",
            "qty": 1,
            "deliver_to": "TRUCK-12",
            "reason": "E42 on PMP-003",
            "idempotency_key": "stdio-seal-order",
        }
        first = _value(await client.call_tool("order_parts", payload))
        assert first["status"] == "queued"
        assert _value(await client.call_tool("order_parts", payload)) == first
        approval = _value(
            await client.call_tool(
                "order_parts",
                {
                    **payload,
                    "part_number": "MTR-T200",
                    "qty": 3,
                    "idempotency_key": "stdio-approval",
                },
            )
        )
        assert approval == {"status": "needs_approval", "total": 3720.0}
    else:
        current = _value(await client.call_tool("get_crew_schedule", {"date": "2026-11-19"}))
        assert len(current["techs"]) == 3
        payload = {
            "date": "2026-11-19",
            "requests": [{"job_id": "J-501", "preferred_tech": "Dana"}],
            "idempotency_key": "stdio-crew",
        }
        queued = _value(await client.call_tool("schedule_crew", payload))
        assert queued["status"] == "queued"
        assert queued["assignments"] == []
        assert _value(await client.call_tool("schedule_crew", payload)) == queued
    return tools


@pytest.mark.parametrize("name", EXPECTED_TOOLS)
def test_all_tools_over_real_stdio_without_pythonpath(name, context_factory):
    context = context_factory()

    async def scenario():
        async with Client(_server_params(name, context), read_timeout_seconds=20) as client:
            await _exercise_tools(client, name)
            wrong = await client.call_tool(next(iter(EXPECTED_TOOLS[name])), {"unexpected": True})
            assert _is_error(wrong)
            assert _value(wrong)["error"]["code"] == "invalid_arguments"

    asyncio.run(asyncio.wait_for(scenario(), 60))


@pytest.mark.parametrize("name", EXPECTED_TOOLS)
def test_all_tools_over_authenticated_streamable_http(name, context_factory):
    context = context_factory()
    module = importlib.import_module(f"mcp_servers.{name}.server")
    app = build_http_app(build_server(name, module.create_tools(context)), context.settings)

    async def scenario():
        async with (
            app.app.router.lifespan_context(app.app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                headers={"x-api-key": "synthetic-test-key"},
            ) as http_client,
            streamable_http_client("http://localhost/mcp", http_client=http_client) as streams,
            ClientSession(*streams, read_timeout_seconds=20) as client,
        ):
            await client.initialize()
            await _exercise_tools(client, name)

    asyncio.run(asyncio.wait_for(scenario(), 60))


@pytest.mark.skipif(
    not HAS_ORTOOLS, reason="OR-Tools is not installed; native Windows ARM64 has no distribution, so use an x64 CPU environment"
)
def test_real_schedule_execution_and_replay_over_stdio(context_factory):
    context = context_factory(write_mode="execute")

    async def scenario():
        async with Client(_server_params("scheduling", context), read_timeout_seconds=20) as client:
            payload = {
                "date": "2026-11-19",
                "requests": [{"job_id": "J-501", "preferred_tech": "Dana"}],
                "idempotency_key": "execute-crew",
            }
            first = _value(await client.call_tool("schedule_crew", payload))
            assert first["status"] == "scheduled"
            assert first["solver"] == "ortools"
            assignment = next(item for item in first["assignments"] if item["job_id"] == "J-501")
            assert assignment["tech"] == "Dana Whitfield"
            assert assignment["start"] == "08:00"
            assert _value(await client.call_tool("schedule_crew", payload)) == first
            schedule = _value(await client.call_tool("get_crew_schedule", {"date": "2026-11-19"}))
            assert sum(len(tech["assignments"]) for tech in schedule["techs"]) == 4

    asyncio.run(asyncio.wait_for(scenario(), 60))
    with sqlite3.connect(context.settings.outbox / "outbox.db") as connection:
        assert connection.execute("SELECT COUNT(*) FROM idempotency").fetchone()[0] == 1


def test_order_execution_survives_server_restart_and_conflicts_are_explicit(context_factory):
    context = context_factory(write_mode="execute")
    payload = {
        "part_number": "SK-P300-02",
        "qty": 1,
        "deliver_to": "TRUCK-12",
        "reason": "E42 on PMP-003",
        "idempotency_key": "restart-order",
    }

    async def scenario():
        async with Client(_server_params("parts", context), read_timeout_seconds=20) as client:
            first = _value(await client.call_tool("order_parts", payload))
            assert first["status"] == "placed"
            assert first["po_number"]
        async with Client(_server_params("parts", context), read_timeout_seconds=20) as client:
            assert _value(await client.call_tool("order_parts", payload)) == first
            conflict = await client.call_tool("order_parts", {**payload, "qty": 2})
            assert _is_error(conflict)
            assert _value(conflict)["error"]["code"] == "idempotency_conflict"

    asyncio.run(asyncio.wait_for(scenario(), 60))
    with sqlite3.connect(context.settings.outbox / "outbox.db") as connection:
        assert connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


def test_readonly_evaluation_reference_answers_are_derived_from_real_tools(context_factory):
    context = context_factory()

    async def scenario():
        async with AsyncExitStack() as stack:
            clients = {
                name: await stack.enter_async_context(
                    Client(_server_params(name, context), read_timeout_seconds=20)
                )
                for name in EXPECTED_TOOLS
            }

            async def read(server, tool, arguments):
                result = await clients[server].call_tool(tool, arguments)
                assert not _is_error(result)
                return _value(result)

            pump = await read("work_orders", "get_asset", {"asset_id": "PMP-003"})
            fan = await read("work_orders", "get_asset", {"asset_id": "FAN-201"})
            yaw = await read("work_orders", "get_asset", {"asset_id": "YAW-W12"})

            async def part(model, keyword):
                matches = await read(
                    "parts", "find_part", {"asset_model": model, "keyword": keyword}
                )
                assert len(matches["items"]) == 1
                return await read(
                    "parts", "check_stock", {"part_number": matches["items"][0]["part_number"]}
                )

            seal = await part(pump["model"], "seal")
            bearing = await part(pump["model"], "bearing")
            motor = await part(fan["model"], "motor")
            brake = await part(yaw["model"], "brake")
            history = await read(
                "work_orders",
                "get_work_orders",
                {
                    "asset_id": "PMP-003",
                    "fault_code": "E42",
                    "since": "2026-08-11",
                },
            )
            trend = await read("work_orders", "get_vibration_trend", {"asset_id": "PMP-003"})
            crew = await read("scheduling", "get_crew_schedule", {"date": "2026-11-19"})
            seal_stock = {row["location"]: row["qty"] for row in seal["stock"]}
            brake_stock = {row["location"]: row["qty"] for row in brake["stock"]}
            dates = sorted(date.fromisoformat(row["date"]) for row in history["items"])
            vibration = {row["month"]: row["avg"] for row in trend["points"]}
            alignment = [
                tech["tech"]
                for tech in crew["techs"]
                if "laser-alignment" in tech["skills"]
                and any(job["site"] != pump["site"] for job in tech["assignments"])
            ]
            assert len(alignment) == 1
            answers = [
                str(max(seal_stock["DEPOT-A"], seal_stock["DEPOT-B"])),
                str(int(median((right - left).days for left, right in pairwise(dates)))),
                str(round((vibration["2026-11"] / vibration["2026-08"] - 1) * 100)),
                str(sum(row["qty"] for row in bearing["stock"])),
                f"{Decimal(str(motor['unit_price'])) * 3:.2f}",
                alignment[0],
                next(
                    location for location in ("TRUCK-12", "TRUCK-15") if seal_stock[location] == 1
                ),
                next(location for location in ("DEPOT-A", "DEPOT-B") if brake_stock[location] == 2),
                f"{Decimal(str(seal['unit_price'])) * seal_stock['DEPOT-B']:.2f}",
                max(day for day in dates if day.strftime("%Y-%m") == max(vibration)).isoformat(),
            ]
            reference = ET.parse(Path(__file__).with_name("evaluation.xml")).getroot()
            assert answers == [item.findtext("answer") for item in reference.findall("qa_pair")]
            assert len(answers) == 10

    asyncio.run(asyncio.wait_for(scenario(), 90))
