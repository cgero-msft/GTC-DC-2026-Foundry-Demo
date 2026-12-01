"""Bounded internal cuOpt HTTP routing with a reported CPU fallback.

Contract: https://docs.nvidia.com/cuopt/user-guide/latest/_static/cuopt_spec.yaml
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from datetime import date as Date
from urllib.parse import urlsplit

import httpx

from mcp_servers.common.models import ScheduleRequest, ToolError
from mcp_servers.common.store import Store
from mcp_servers.scheduling import (
    MIN_VEHICLES,
    SchedulingProblem,
    clock_time,
    validate_schedule,
)

LOGGER = logging.getLogger(__name__)
TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 1_048_576


class CuoptFailure(Exception):
    """Fixed diagnostic codes only; never provider bodies or configured URLs."""


def _configuration() -> tuple[str, int]:
    url = os.getenv("CUOPT_URL", "")
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        loopback = host in {"127.0.0.1", "localhost", "::1"}
        internal = re.fullmatch(
            r"ca-cuopt\.internal\.[a-z0-9][a-z0-9.-]*\.azurecontainerapps\.io", host
        )
        valid = (
            parsed.scheme == "http" and (loopback or internal)
            and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment
            and parsed.path in {"", "/"}
            and (parsed.port in (None, 80, 5000) or loopback)
        )
    except ValueError:
        valid = False
    limit = os.getenv("CUOPT_TIME_LIMIT", "2")
    if not valid or limit not in {"1", "2"}:
        raise ToolError(
            "invalid_configuration",
            "cuOpt requires a loopback or internal ca-cuopt HTTP endpoint and "
            "CUOPT_TIME_LIMIT of 1 or 2 seconds.",
        )
    return url.rstrip("/"), int(limit)


def build_request(problem: SchedulingProblem, time_limit: int = 2) -> dict:
    if type(time_limit) is not int or time_limit not in (1, 2):
        raise ValueError("cuOpt time limit must be 1 or 2 seconds")
    locations = sorted({
        row["location_id"] for row in [
            *problem.crew, *(job.row for job in problem.jobs),
        ]
    })
    index = {location: i for i, location in enumerate(locations)}
    matrix = [[problem.travel[start, end] for end in locations] for start in locations]
    return {
        "cost_matrix_data": {"data": {"0": matrix}},
        "travel_time_matrix_data": {"data": {"0": matrix}},
        "fleet_data": {
            "vehicle_ids": [tech["tech_id"] for tech in problem.crew],
            "vehicle_locations": [
                [index[tech["location_id"]], index[tech["location_id"]]]
                for tech in problem.crew
            ],
            "vehicle_time_windows": [
                [tech["shift_start"], tech["shift_end"]] for tech in problem.crew
            ],
            "min_vehicles": MIN_VEHICLES,
        },
        "task_data": {
            "task_ids": [job.row["job_id"] for job in problem.jobs],
            "task_locations": [index[job.row["location_id"]] for job in problem.jobs],
            # cuOpt bounds service starts; the public contract bounds finishes.
            "task_time_windows": [
                [job.earliest, job.latest - job.row["minutes"]] for job in problem.jobs
            ],
            "service_times": [job.row["minutes"] for job in problem.jobs],
            "order_vehicle_match": [
                {"order_id": i, "vehicle_ids": list(job.allowed)}
                for i, job in enumerate(problem.jobs)
            ],
        },
        "solver_config": {"time_limit": time_limit},
    }


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CuoptFailure("timeout")
    return remaining


def _json_pairs(pairs: list[tuple[str, object]]) -> dict:
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON member")
        value[key] = item
    return value


def _request(
    client: httpx.Client, method: str, url: str, deadline: float, body: dict | None = None
) -> dict:
    try:
        with client.stream(
            method, url, json=body,
            headers={"CLIENT-VERSION": "custom", "Accept-Encoding": "identity"},
            timeout=_remaining(deadline) / 4, follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise CuoptFailure("http_error")
            if response.headers.get("content-encoding", "identity") != "identity":
                raise CuoptFailure("compressed_response")
            content = bytearray()
            for chunk in response.iter_bytes():
                _remaining(deadline)
                if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise CuoptFailure("oversized_response")
                content.extend(chunk)
        _remaining(deadline)
        value = json.loads(content, object_pairs_hook=_json_pairs)
    except (httpx.HTTPError, OSError):
        raise CuoptFailure("transport_error") from None
    except (ValueError, UnicodeError):
        raise CuoptFailure("invalid_json") from None
    if not isinstance(value, dict):
        raise CuoptFailure("invalid_response")
    return value


def _minute(value: object) -> int:
    try:
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError
        minute = round(value)
        if value < 0 or abs(value - minute) > 0.0001 or minute >= 16 * 60:
            raise ValueError
    except (ValueError, OverflowError):
        raise CuoptFailure("invalid_arrival") from None
    return minute


def parse_solution(problem: SchedulingProblem, value: dict) -> dict[str, object]:
    response = value.get("response")
    if not isinstance(response, dict) or not isinstance(response.get("solver_response"), dict):
        raise CuoptFailure("invalid_solution")
    solution = response["solver_response"]
    if type(solution.get("status")) is not int or solution["status"] != 0:
        raise CuoptFailure("solver_unsuccessful")
    dropped = solution.get("dropped_tasks", {})
    if (
        not isinstance(dropped, dict)
        or any(dropped.get(key) for key in ("task_id", "task_index"))
    ):
        raise CuoptFailure("dropped_jobs")
    vehicles = solution.get("vehicle_data")
    if not isinstance(vehicles, dict):
        raise CuoptFailure("invalid_routes")
    crew_ids = {tech["tech_id"] for tech in problem.crew}
    if set(vehicles) - crew_ids:
        raise CuoptFailure("unknown_vehicle")
    jobs = {job.row["job_id"]: job for job in problem.jobs}
    assignments = []
    seen = set()
    active = 0
    for vehicle, tech in enumerate(problem.crew):
        route = vehicles.get(tech["tech_id"])
        if route is None:
            continue
        if not isinstance(route, dict):
            raise CuoptFailure("invalid_route")
        task_ids, stamps, types = (
            route.get("task_id"), route.get("arrival_stamp"), route.get("type")
        )
        if (
            not isinstance(task_ids, list) or not isinstance(stamps, list)
            or not isinstance(types, list) or len(task_ids) != len(stamps)
            or len(task_ids) != len(types) or len(task_ids) > len(jobs) + 2
        ):
            raise CuoptFailure("invalid_route")
        location, available = tech["location_id"], tech["shift_start"]
        service_count = 0
        for i, (identifier, arrival, kind) in enumerate(zip(task_ids, stamps, types, strict=True)):
            start = _minute(arrival)
            if kind == "Depot":
                if i not in (0, len(task_ids) - 1):
                    raise CuoptFailure("invalid_depot")
                if i == 0:
                    if start < available or start > tech["shift_end"]:
                        raise CuoptFailure("invalid_shift")
                    available = start
                elif available + problem.travel[location, tech["location_id"]] > start:
                    raise CuoptFailure("invalid_return")
                if start > tech["shift_end"]:
                    raise CuoptFailure("invalid_shift")
                continue
            if kind != "Delivery" or not isinstance(identifier, str) or identifier not in jobs:
                raise CuoptFailure("unknown_job")
            job = jobs[identifier]
            row = job.row
            end = start + row["minutes"]
            if (
                identifier in seen or vehicle not in job.allowed
                or start < job.earliest or end > job.latest
                or start < available + problem.travel[location, row["location_id"]]
                or end + problem.travel[row["location_id"], tech["location_id"]] > tech["shift_end"]
            ):
                raise CuoptFailure("invalid_assignment")
            seen.add(identifier)
            service_count += 1
            assignments.append({
                "job_id": identifier, "tech_id": tech["tech_id"], "tech": tech["tech"],
                "site": row["site"], "start": clock_time(start), "end": clock_time(end),
            })
            location, available = row["location_id"], end
        active += int(service_count > 0)
    if seen != set(jobs) or active < MIN_VEHICLES:
        raise CuoptFailure("incomplete_schedule")
    assignments.sort(key=lambda item: item["job_id"])
    names = {tech["tech_id"]: tech["tech"] for tech in problem.crew}
    changes = []
    for assignment in assignments:
        original = jobs[assignment["job_id"]].row
        old_start = (
            clock_time(original["initial_start"]) if original["initial_start"] is not None else None
        )
        if original["initial_tech"] != assignment["tech_id"] or old_start != assignment["start"]:
            changes.append({
                "job_id": original["job_id"], "from_tech": names.get(original["initial_tech"]),
                "to_tech": assignment["tech"], "from_start": old_start,
                "to_start": assignment["start"],
            })
    return {"solver": "cuopt", "assignments": assignments, "changes": changes}


def solve_schedule(store: Store, date: Date, requests: list[ScheduleRequest]) -> dict[str, object]:
    problem = validate_schedule(store, date, requests)
    endpoint, limit = _configuration()
    payload = build_request(problem, limit)
    deadline = time.monotonic() + TIMEOUT_SECONDS
    try:
        with httpx.Client(
            transport=httpx.HTTPTransport(retries=0), follow_redirects=False, trust_env=False
        ) as client:
            result = _request(client, "POST", endpoint + "/cuopt/request", deadline, payload)
            identifier = result.get("reqId")
            if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identifier):
                raise CuoptFailure("invalid_request_id")
            while "response" not in result or result["response"] is None:
                result = _request(
                    client, "GET", endpoint + "/cuopt/solution/" + identifier, deadline
                )
                if result.get("reqId") != identifier:
                    raise CuoptFailure("mismatched_request_id")
                if "response" not in result or result["response"] is None:
                    time.sleep(min(0.1, _remaining(deadline)))
            _remaining(deadline)
            return parse_solution(problem, result)
    except CuoptFailure as error:
        LOGGER.warning("cuOpt unavailable (%s); falling back to OR-Tools.", str(error))
        from mcp_servers.scheduling.ortools_solver import solve_schedule as cpu_solve

        return cpu_solve(store, date, requests)
