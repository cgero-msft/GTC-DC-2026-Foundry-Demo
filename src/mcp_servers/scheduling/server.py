"""Crew schedule reads and idempotent scheduling writes over the shared MCP runtime."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mcp_servers.common.models import GetCrewScheduleArgs, ScheduleCrewArgs
from mcp_servers.common.runtime import ServerContext, ToolSpec, run_server
from mcp_servers.scheduling import clock_time, validate_schedule


def create_tools(context: ServerContext) -> list[ToolSpec]:
    local_queue = context.settings.backend == "sqlite" and context.settings.write_mode == "queue"

    def get_crew_schedule(args: GetCrewScheduleArgs) -> dict[str, object]:
        crew = context.store.list_rows("crew")
        jobs = context.store.list_rows("jobs", {"date": args.date.isoformat()})
        assignments = {}
        for job in jobs:
            if job["initial_tech"] is not None and job["initial_start"] is not None:
                assignments[job["job_id"]] = {
                    "job_id": job["job_id"],
                    "tech_id": job["initial_tech"],
                    "site": job["site"],
                    "start": clock_time(job["initial_start"]),
                    "end": clock_time(job["initial_start"] + job["minutes"]),
                }
        overlay = context.writes.get_schedule(args.date.isoformat())
        if overlay is not None:
            assignments.update({item["job_id"]: item for item in overlay["assignments"]})
        result = {
            "date": args.date.isoformat(),
            "techs": [
                {
                    "tech": tech["tech"],
                    "skills": tech["skills"],
                    "assignments": [
                        {key: item[key] for key in ("job_id", "site", "start", "end")}
                        for item in sorted(
                            assignments.values(), key=lambda item: (item["start"], item["job_id"])
                        )
                        if item.get("tech_id", item.get("tech")) in {tech["tech_id"], tech["tech"]}
                    ],
                }
                for tech in crew
            ],
        }
        if local_queue:
            result["jobs"] = [
                {
                    **{key: job[key] for key in (
                        "job_id", "asset_id", "work", "site", "minutes", "required_skill",
                    )},
                    "earliest": clock_time(job["earliest"]),
                    "latest": clock_time(job["latest"]),
                    "assigned": job["job_id"] in assignments,
                }
                for job in sorted(jobs, key=lambda job: job["job_id"])
            ]
        return result

    def schedule_crew(args: ScheduleCrewArgs) -> dict[str, object]:
        payload = args.model_dump(mode="json", exclude={"idempotency_key"})
        replay = context.writes.replay("schedule_crew", args.idempotency_key, payload)
        if replay is not None:
            return replay
        validate_schedule(context.store, args.date, args.requests)
        if context.settings.write_mode == "queue":
            return context.writes.queue(
                "schedule_crew",
                args.idempotency_key,
                payload,
                {"solver": context.settings.scheduler, "assignments": [], "changes": []},
            )
        if context.settings.scheduler == "cuopt":
            from mcp_servers.scheduling.cuopt_client import solve_schedule
        else:
            from mcp_servers.scheduling.ortools_solver import solve_schedule
        result = solve_schedule(context.store, args.date, args.requests)
        return context.writes.record_schedule(args.idempotency_key, payload, result)

    return [
        ToolSpec(
            "get_crew_schedule",
            "Read the crew's assignments and skills for an ISO date, including saved reschedules."
            + (
                " Also returns all jobs, including unassigned work, with job_id, asset_id, work, "
                "required_skill and service windows. Match the requested asset and task in jobs; "
                "use its job_id for schedule_crew. A work-order ID is not a scheduling job ID."
                if local_queue else ""
            ),
            GetCrewScheduleArgs,
            get_crew_schedule,
        ),
        ToolSpec(
            "schedule_crew",
            "Reschedule every job on an ISO date with skills, finish deadlines, travel and at "
            "least three technicians. A preferred technician is a hard requirement. Offline "
            "queue mode records the request without assigning jobs; reuse the action key only "
            "for identical inputs."
            + (
                " First get_crew_schedule for the date and select the matching jobs[].job_id "
                "by asset_id and work. Never invent a job ID or substitute a work-order ID."
                if local_queue else ""
            ),
            ScheduleCrewArgs,
            schedule_crew,
            write=True,
        ),
    ]


def main(argv: Sequence[str] | None = None) -> int:
    return run_server("scheduling", create_tools, argv)


if __name__ == "__main__":
    raise SystemExit(main())
