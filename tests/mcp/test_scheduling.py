"""Real CPU routing and durable scheduling; all artifacts stay inside the project."""

import builtins
import hashlib
import importlib.util
import json
import sqlite3
from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest

from mcp_servers.common.idempotency import WriteStore
from mcp_servers.common.models import (
    GetCrewScheduleArgs,
    ScheduleCrewArgs,
    ScheduleRequest,
    ToolError,
)
from mcp_servers.common.runtime import ServerContext, ServerSettings
from mcp_servers.common.store import SqliteStore
from mcp_servers.scheduling import validate_schedule
from mcp_servers.scheduling.server import create_tools

ROOT = Path(__file__).resolve().parents[2]
DATE = date(2026, 11, 19)
requires_ortools = pytest.mark.skipif(
    importlib.util.find_spec("ortools") is None,
    reason="requires_ortools_9_15_6755: install the scheduler extra in a compatible x64 CPU environment, not the model SDK environment",
)


@pytest.fixture
def scheduling_context(tmp_path_factory):
    stores = []
    root = tmp_path_factory.getbasetemp() / ("sc" + uuid4().hex[:8])

    def create(*, write_mode="execute", scheduler="ortools"):
        case = root / str(len(stores))
        store = SqliteStore.from_csv(ROOT / "data" / "seed", case / "field.db")
        stores.append(store)
        settings = ServerSettings(
            data=case / "field.db",
            outbox=case / "outbox",
            write_mode=write_mode,
            scheduler=scheduler,
        )
        return ServerContext(store, WriteStore(settings.outbox / "outbox.db"), settings)

    yield create
    for store in stores:
        store.close()


def _tools(context):
    return {tool.name: tool.handler for tool in create_tools(context)}


def _args(requests=None, *, day=DATE, key="alignment"):
    return ScheduleCrewArgs(
        date=day,
        requests=requests or [{"job_id": "J-501", "preferred_tech": "Dana"}],
        idempotency_key=key,
    )


def _minute(value):
    hours, minutes = map(int, value.split(":"))
    return hours * 60 + minutes - 8 * 60


def test_local_queue_discovers_unassigned_job_by_asset_and_task(scheduling_context, monkeypatch):
    context = scheduling_context(write_mode="queue")
    tools = _tools(context)
    args = GetCrewScheduleArgs(date=DATE)
    initial = tools["get_crew_schedule"](args)
    target = next(
        job for job in initial["jobs"]
        if job["asset_id"] == "PMP-003" and "laser alignment" in job["work"]
    )
    assert target == {
        "job_id": "J-501", "asset_id": "PMP-003",
        "work": "PMP-003 seal replacement and laser alignment",
        "site": "Riverside Substation", "minutes": 120,
        "required_skill": "laser-alignment", "earliest": "08:00", "latest": "12:00",
        "assigned": False,
    }
    assert target["job_id"] not in {
        assignment["job_id"] for tech in initial["techs"] for assignment in tech["assignments"]
    }
    assert tools["get_crew_schedule"](GetCrewScheduleArgs(date=date(2026, 11, 20)))["jobs"] == []
    monkeypatch.setattr(context.writes, "get_schedule", lambda _day: {
        "assignments": [{
            "job_id": target["job_id"], "tech_id": "dana", "site": target["site"],
            "start": "08:00", "end": "10:00",
        }],
    })
    saved = tools["get_crew_schedule"](args)
    assert next(job for job in saved["jobs"] if job["job_id"] == target["job_id"])["assigned"]
    assert len(next(tech for tech in saved["techs"] if tech["tech"].startswith("Dana"))[
        "assignments"
    ]) == 2


def test_cloud_schedule_read_contract_is_unchanged(scheduling_context):
    context = scheduling_context()
    cloud = ServerContext(context.store, context.writes, ServerSettings(
        backend="tables", write_mode="execute",
        storage_table_endpoint="https://syntheticstorage.table.core.windows.net",
    ))
    local_tools, cloud_tools = create_tools(context), create_tools(cloud)
    before = local_tools[0].handler(GetCrewScheduleArgs(date=DATE))
    after = cloud_tools[0].handler(GetCrewScheduleArgs(date=DATE))
    assert after == before
    assert set(after) == {"date", "techs"}
    assert [tool.description for tool in cloud_tools] == [tool.description for tool in local_tools]


def _assert_routes(store, assignments):
    jobs = {row["job_id"]: row for row in store.list_rows("jobs", {"date": DATE.isoformat()})}
    crew = {row["tech_id"]: row for row in store.list_rows("crew")}
    travel = {(row["from_id"], row["to_id"]): row["minutes"] for row in store.list_rows("travel")}
    assert len(assignments) == len(jobs)
    assert {item["job_id"] for item in assignments} == set(jobs)
    assert len({item["tech_id"] for item in assignments}) >= 3
    for tech_id, tech in crew.items():
        location, available = tech["location_id"], tech["shift_start"]
        route = sorted(
            [item for item in assignments if item["tech_id"] == tech_id],
            key=lambda item: item["start"],
        )
        for item in route:
            job = jobs[item["job_id"]]
            start, end = _minute(item["start"]), _minute(item["end"])
            assert item["tech"] == tech["tech"]
            assert item["site"] == job["site"]
            assert job["required_skill"] in tech["skills"]
            assert job["earliest"] <= start
            assert end == start + job["minutes"] <= job["latest"]
            assert available + travel[location, job["location_id"]] <= start
            location, available = job["location_id"], end
        assert available + travel[location, tech["location_id"]] <= tech["shift_end"]


def _assert_unwritten(context, args):
    assert context.writes.get_schedule(args.date.isoformat()) is None
    assert (
        context.writes.replay(
            "schedule_crew",
            args.idempotency_key,
            args.model_dump(mode="json", exclude={"idempotency_key"}),
        )
        is None
    )
    with sqlite3.connect(context.settings.outbox / "outbox.db") as connection:
        assert connection.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


@requires_ortools
def test_real_solver_acceptance_persisted_replay_and_schedule_overlay(
    scheduling_context, monkeypatch
):
    context = scheduling_context()
    before = hashlib.sha256(context.settings.data.read_bytes()).digest()
    tools = _tools(context)
    initial = tools["get_crew_schedule"](GetCrewScheduleArgs(date=DATE))
    assert sum(len(tech["assignments"]) for tech in initial["techs"]) == 3
    args = _args()
    result = tools["schedule_crew"](args)
    assert result["status"] == "scheduled"
    assert result["solver"] == "ortools"
    _assert_routes(context.store, result["assignments"])
    alignment = next(item for item in result["assignments"] if item["job_id"] == "J-501")
    assert (alignment["tech"], alignment["start"], alignment["end"]) == (
        "Dana Whitfield",
        "08:00",
        "10:00",
    )
    moved = next(item for item in result["changes"] if item["job_id"] == "J-502")
    assert moved["from_tech"] == "Dana Whitfield"
    assert moved["to_tech"] == "Mei Chen"
    assert moved["from_start"] == "08:00"
    assert moved["to_start"] == next(
        item["start"] for item in result["assignments"] if item["job_id"] == "J-502"
    )
    reopened = ServerContext(
        context.store, WriteStore(context.settings.outbox / "outbox.db"), context.settings
    )
    from mcp_servers.scheduling import ortools_solver

    def unexpected_solve(*_):
        raise AssertionError("A durable replay must not solve again")

    monkeypatch.setattr(ortools_solver, "solve_schedule", unexpected_solve)
    assert _tools(reopened)["schedule_crew"](args) == result
    saved = _tools(reopened)["get_crew_schedule"](GetCrewScheduleArgs(date=DATE))
    assert sum(len(tech["assignments"]) for tech in saved["techs"]) == 4
    for tech in saved["techs"]:
        assert tech["assignments"] == sorted(
            [
                {key: item[key] for key in ("job_id", "site", "start", "end")}
                for item in result["assignments"]
                if item["tech"] == tech["tech"]
            ],
            key=lambda item: (item["start"], item["job_id"]),
        )
    with pytest.raises(ToolError) as error:
        tools["schedule_crew"](_args([{"job_id": "J-501", "earliest": "09:00"}]))
    assert error.value.code == "idempotency_conflict"
    assert context.writes.get_schedule(DATE.isoformat()) == result
    assert hashlib.sha256(context.settings.data.read_bytes()).digest() == before


@requires_ortools
def test_real_solver_respects_tightened_windows_and_additional_skill(scheduling_context):
    context = scheduling_context()
    result = _tools(context)["schedule_crew"](
        _args(
            [
                {"job_id": "J-501", "earliest": "09:00", "latest": "11:00"},
                {
                    "job_id": "J-502",
                    "required_skill": "laser-alignment",
                    "earliest": "12:00",
                    "latest": "16:00",
                },
            ]
        )
    )
    _assert_routes(context.store, result["assignments"])
    assignments = {item["job_id"]: item for item in result["assignments"]}
    assert assignments["J-501"]["start"] == "09:00"
    assert assignments["J-502"]["tech"] == "Dana Whitfield"
    assert "12:00" <= assignments["J-502"]["start"]
    assert assignments["J-502"]["end"] <= "16:00"


@pytest.mark.parametrize("scheduler", ["ortools", "cuopt"])
def test_queue_and_reads_never_import_a_solver_and_replay_is_durable(
    scheduling_context, monkeypatch, scheduler
):
    context = scheduling_context(write_mode="queue", scheduler=scheduler)
    original_import = builtins.__import__

    def no_solver_import(name, *args, **kwargs):
        if name.startswith("ortools") or name.endswith((".ortools_solver", ".cuopt_client")):
            raise AssertionError(f"Queue/read attempted solver import: {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_solver_import)
    tools = _tools(context)
    args = _args()
    result = tools["schedule_crew"](args)
    assert result["status"] == "queued"
    assert result["solver"] == scheduler
    assert result["assignments"] == result["changes"] == []
    assert context.writes.get_schedule(DATE.isoformat()) is None
    baseline = tools["get_crew_schedule"](GetCrewScheduleArgs(date=DATE))
    assert sum(len(tech["assignments"]) for tech in baseline["techs"]) == 3
    empty = tools["get_crew_schedule"](GetCrewScheduleArgs(date=date(2026, 11, 20)))
    assert len(empty["techs"]) == len(context.store.list_rows("crew"))
    assert all(tech["assignments"] == [] for tech in empty["techs"])
    with sqlite3.connect(context.settings.outbox / "outbox.db") as connection:
        rows = connection.execute("SELECT outbox_id,kind,payload FROM outbox").fetchall()
    assert len(rows) == 1
    assert rows[0][0:2] == (result["outbox_id"], "schedule_crew")
    assert json.loads(rows[0][2]) == args.model_dump(mode="json", exclude={"idempotency_key"})
    reopened = ServerContext(
        context.store, WriteStore(context.settings.outbox / "outbox.db"), context.settings
    )

    def unexpected_read(*_):
        raise AssertionError("Replay must happen before any validation or snapshot read")

    monkeypatch.setattr(context.store, "get", unexpected_read)
    monkeypatch.setattr(context.store, "list_rows", unexpected_read)
    assert _tools(reopened)["schedule_crew"](args) == result


@pytest.mark.parametrize("write_mode", ["queue", "execute"])
@pytest.mark.parametrize(
    "requests,day,code",
    [
        ([{"job_id": "J-501", "earliest": "11:00", "latest": "12:00"}], DATE, "infeasible"),
        ([{"job_id": "J-502", "preferred_tech": "Mei", "earliest": "14:00"}], DATE, "infeasible"),
        ([{"job_id": "J-501", "required_skill": "welding"}], DATE, "infeasible"),
        (
            [{"job_id": "J-501", "required_skill": "mechanical", "preferred_tech": "Mei"}],
            DATE,
            "infeasible",
        ),
        ([{"job_id": "J-501", "preferred_tech": "Nobody"}], DATE, "invalid_request"),
        ([{"job_id": "J-501"}, {"job_id": "J-501"}], DATE, "invalid_request"),
        ([{"job_id": "J-999"}], DATE, "not_found"),
        ([{"job_id": "J-501"}], date(2026, 11, 20), "invalid_request"),
        (
            [
                {"job_id": "J-502", "preferred_tech": "Dana"},
                {"job_id": "J-504", "preferred_tech": "Dana"},
            ],
            DATE,
            "infeasible",
        ),
    ],
)
def test_invalid_requests_never_enqueue_or_execute(
    scheduling_context, requests, day, code, write_mode
):
    context = scheduling_context(write_mode=write_mode)
    args = _args(requests, day=day)
    with pytest.raises(ToolError) as error:
        _tools(context)["schedule_crew"](args)
    assert error.value.code == code
    _assert_unwritten(context, args)


def test_preferred_technician_resolution_and_ambiguous_names(scheduling_context, monkeypatch):
    context = scheduling_context(write_mode="queue")
    for name in ("DANA", "dAnA wHiTfIeLd", "Dana"):
        problem = validate_schedule(
            context.store, DATE, [ScheduleRequest(job_id="J-501", preferred_tech=name)]
        )
        job = next(job for job in problem.jobs if job.row["job_id"] == "J-501")
        assert [problem.crew[index]["tech_id"] for index in job.allowed] == ["dana"]
    original_list = context.store.list_rows

    def with_namesake(table, filters=None):
        rows = original_list(table, filters)
        if table == "crew":
            rows.append({**rows[0], "tech_id": "dana-other", "tech": "Dana Other"})
        return rows

    monkeypatch.setattr(context.store, "list_rows", with_namesake)
    # Exact IDs take precedence over first names; full names remain unambiguous.
    for name in ("dana", "Dana Whitfield"):
        validate_schedule(
            context.store, DATE, [ScheduleRequest(job_id="J-501", preferred_tech=name)]
        )

    # Use a distinct shared first name: "dana" is already an exact technician ID.
    def ambiguous_crew(table, filters=None):
        rows = with_namesake(table, filters)
        if table == "crew":
            return [{**row, "tech": row["tech"].replace("Dana", "Alex")} for row in rows]
        return rows

    monkeypatch.setattr(context.store, "list_rows", ambiguous_crew)
    args = _args([{"job_id": "J-501", "preferred_tech": "Alex"}])
    with pytest.raises(ToolError, match="ambiguous"):
        _tools(context)["schedule_crew"](args)
    _assert_unwritten(context, args)


@requires_ortools
def test_real_solver_reports_joint_infeasibility_without_partial_writes(scheduling_context):
    context = scheduling_context()
    args = _args(
        [
            {"job_id": "J-501", "latest": "10:00"},
            {"job_id": "J-504", "preferred_tech": "Dana", "latest": "09:00"},
        ]
    )
    # Each job is individually possible, but Dana cannot do both at 08:00.
    validate_schedule(context.store, DATE, args.requests)
    with pytest.raises(ToolError) as error:
        _tools(context)["schedule_crew"](args)
    assert error.value.code == "infeasible"
    _assert_unwritten(context, args)


@pytest.mark.parametrize("scheduler", ["ortools", "cuopt"])
def test_unavailable_solver_is_explicit_and_never_writes(
    scheduling_context, monkeypatch, scheduler
):
    context = scheduling_context(scheduler=scheduler)
    original_import = builtins.__import__

    def missing_ortools(name, *args, **kwargs):
        if name.startswith("ortools"):
            raise ModuleNotFoundError("Simulated native ARM64 environment")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_ortools)
    monkeypatch.delenv("CUOPT_URL", raising=False)
    args = _args()
    with pytest.raises(ToolError) as error:
        _tools(context)["schedule_crew"](args)
    if scheduler == "cuopt":
        assert error.value.code == "invalid_configuration"
        assert "internal ca-cuopt" in error.value.message
    else:
        assert error.value.code == "dependency_unavailable"
        assert "ARM64" in error.value.message
        assert "Phase 8" in error.value.message
    _assert_unwritten(context, args)
