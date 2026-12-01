"""Scheduling domain validation, independent of either solver or native libraries."""

from dataclasses import dataclass
from datetime import date as Date

from mcp_servers.common.models import ScheduleRequest, ToolError
from mcp_servers.common.store import Store

DAY_START = 8 * 60
MIN_VEHICLES = 3


@dataclass(frozen=True)
class SchedulingJob:
    row: dict[str, object]
    earliest: int
    latest: int
    allowed: tuple[int, ...]
    requested: bool


@dataclass(frozen=True)
class SchedulingProblem:
    crew: list[dict[str, object]]
    jobs: list[SchedulingJob]
    travel: dict[tuple[int, int], int]


def clock_time(minutes: int) -> str:
    hours, minute = divmod(DAY_START + minutes, 60)
    return f"{hours:02d}:{minute:02d}"


def _minutes(value: str) -> int:
    hours, minute = map(int, value.split(":"))
    return hours * 60 + minute - DAY_START


def _preferred_vehicle(crew: list[dict[str, object]], value: str) -> int:
    name = value.strip().casefold()
    matches = [
        index
        for index, tech in enumerate(crew)
        if name in {tech["tech_id"].casefold(), tech["tech"].casefold()}
    ]
    if not matches:
        matches = [
            index for index, tech in enumerate(crew) if name == tech["tech"].split()[0].casefold()
        ]
    if len(matches) != 1:
        detail = "ambiguous" if matches else "unknown"
        raise ToolError("invalid_request", f"Preferred technician is {detail}: {value}")
    return matches[0]


def validate_schedule(
    store: Store, date: Date, requests: list[ScheduleRequest]
) -> SchedulingProblem:
    """Preflight every job without loading a solver; queueing does not claim feasibility."""
    requested = {}
    for request in requests:
        if request.job_id in requested:
            raise ToolError("invalid_request", f"Duplicate job request: {request.job_id}")
        row = store.get("jobs", {"job_id": request.job_id})
        if row is None:
            raise ToolError("not_found", f"Unknown job: {request.job_id}", reason="unknown_job")
        if row["date"] != date.isoformat():
            raise ToolError("invalid_request", f"Job {request.job_id} is not on {date.isoformat()}")
        requested[request.job_id] = request
    if not requested:
        raise ToolError("invalid_request", "At least one job request is required")
    rows = store.list_rows("jobs", {"date": date.isoformat()})
    crew = store.list_rows("crew")
    if not rows:
        raise ToolError("not_found", f"No jobs on {date.isoformat()}")
    if min(len(crew), len(rows)) < MIN_VEHICLES:
        raise ToolError("infeasible", "The schedule requires at least three working technicians")

    travel = {}
    for row in store.list_rows("travel"):
        if row["minutes"] < 0:
            raise ToolError("invalid_data", "Travel times cannot be negative")
        travel[row["from_id"], row["to_id"]] = row["minutes"]
    locations = {row["location_id"] for row in [*crew, *rows]}
    if any((start, end) not in travel for start in locations for end in locations):
        raise ToolError("invalid_data", "The travel matrix is incomplete for this schedule")
    for tech in crew:
        if not 0 <= tech["shift_start"] < tech["shift_end"] < 24 * 60 - DAY_START:
            raise ToolError("invalid_data", f"Invalid shift for {tech['tech']}")

    jobs = []
    for row in rows:
        job_id = row["job_id"]
        if not (row["minutes"] > 0 and 0 <= row["earliest"] <= row["latest"] < 24 * 60 - DAY_START):
            raise ToolError("invalid_data", f"Invalid service duration or window for {job_id}")
        request = requested.get(job_id)
        skills = {row["required_skill"].casefold()}
        earliest, latest = row["earliest"], row["latest"]
        preferred = None
        if request is not None:
            if request.required_skill is not None:
                skills.add(request.required_skill.casefold())
            if request.preferred_tech is not None:
                preferred = _preferred_vehicle(crew, request.preferred_tech)
            if request.earliest is not None:
                earliest = max(earliest, _minutes(request.earliest))
            if request.latest is not None:
                latest = min(latest, _minutes(request.latest))
        allowed = []
        for vehicle, tech in enumerate(crew):
            if preferred is not None and vehicle != preferred:
                continue
            if not skills.issubset({skill.casefold() for skill in tech["skills"]}):
                continue
            home, site = tech["location_id"], row["location_id"]
            first = max(earliest, tech["shift_start"] + travel[home, site])
            last = min(
                latest - row["minutes"],
                tech["shift_end"] - row["minutes"] - travel[site, home],
            )
            if first <= last:
                allowed.append(vehicle)
        if not allowed:
            raise ToolError(
                "infeasible",
                f"No technician can serve {job_id} with its skills, preference, travel and window",
            )
        jobs.append(SchedulingJob(row, earliest, latest, tuple(allowed), request is not None))
    if len({vehicle for job in jobs for vehicle in job.allowed}) < MIN_VEHICLES:
        raise ToolError("infeasible", "The requests cannot use at least three technicians")
    return SchedulingProblem(crew, jobs, travel)
