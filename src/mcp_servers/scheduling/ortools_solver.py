"""Mandatory-job vehicle routing with service, skill, travel and finish constraints."""

from datetime import date as Date

from mcp_servers.common.models import ScheduleRequest, ToolError
from mcp_servers.common.store import Store
from mcp_servers.scheduling import MIN_VEHICLES, clock_time, validate_schedule


def solve_schedule(store: Store, date: Date, requests: list[ScheduleRequest]) -> dict[str, object]:
    problem = validate_schedule(store, date, requests)
    try:
        from ortools.constraint_solver import pywrapcp, routing_enums_pb2
    except (ImportError, OSError) as error:
        raise ToolError(
            "dependency_unavailable",
            "OR-Tools 9.15.6755 is unavailable in this interpreter. Native Windows ARM64 "
            "execution is a Phase 8 blocker; use the approved x64 environment for development.",
        ) from error

    crew, jobs, travel = problem.crew, problem.jobs, problem.travel
    homes = list(range(len(jobs), len(jobs) + len(crew)))
    locations = [job.row["location_id"] for job in jobs] + [tech["location_id"] for tech in crew]
    manager = pywrapcp.RoutingIndexManager(len(locations), len(crew), homes, homes)
    routing = pywrapcp.RoutingModel(manager)

    def transit(from_index: int, to_index: int) -> int:
        start, end = manager.IndexToNode(from_index), manager.IndexToNode(to_index)
        service = jobs[start].row["minutes"] if start < len(jobs) else 0
        return service + travel[locations[start], locations[end]]

    callback = routing.RegisterTransitCallback(transit)
    routing.SetArcCostEvaluatorOfAllVehicles(callback)
    horizon = max(tech["shift_end"] for tech in crew)
    routing.AddDimension(callback, horizon, horizon, False, "Time")
    time = routing.GetDimensionOrDie("Time")
    # A minute of requested-job delay outweighs every possible route's travel cost.
    priority = (len(jobs) + len(crew)) * max(travel.values()) + 1
    for node, job in enumerate(jobs):
        index = manager.NodeToIndex(node)
        # 9.15's SetAllowedVehiclesForIndex rejects Python lists (absl::Span binding).
        routing.VehicleVar(index).SetValues(list(job.allowed))
        time.CumulVar(index).SetRange(job.earliest, job.latest - job.row["minutes"])
        if job.requested:
            time.SetCumulVarSoftUpperBound(index, job.earliest, priority)
    for vehicle, tech in enumerate(crew):
        for index in (routing.Start(vehicle), routing.End(vehicle)):
            time.CumulVar(index).SetRange(tech["shift_start"], tech["shift_end"])
    routing.solver().Add(
        routing.solver().Sum([routing.ActiveVehicleVar(v) for v in range(len(crew))])
        >= MIN_VEHICLES
    )
    for node in sorted(range(len(jobs)), key=lambda node: not jobs[node].requested):
        routing.AddVariableMinimizedByFinalizer(time.CumulVar(manager.NodeToIndex(node)))
    for vehicle in range(len(crew)):
        routing.AddVariableMinimizedByFinalizer(time.CumulVar(routing.Start(vehicle)))
        routing.AddVariableMinimizedByFinalizer(time.CumulVar(routing.End(vehicle)))

    parameters = pywrapcp.DefaultRoutingSearchParameters()
    parameters.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    parameters.local_search_metaheuristic = (
        routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    )
    parameters.time_limit.FromMilliseconds(1000)
    solution = routing.SolveWithParameters(parameters)
    if solution is None:
        status = routing.status()
        unsatisfiable = status in {
            routing_enums_pb2.RoutingSearchStatus.ROUTING_FAIL,
            routing_enums_pb2.RoutingSearchStatus.ROUTING_INFEASIBLE,
        }
        raise ToolError(
            "infeasible" if unsatisfiable else "solver_failed",
            f"No complete crew schedule found by OR-Tools (status {status})",
        )

    assignments = []
    for vehicle, tech in enumerate(crew):
        index = solution.Value(routing.NextVar(routing.Start(vehicle)))
        while not routing.IsEnd(index):
            job = jobs[manager.IndexToNode(index)].row
            start = solution.Value(time.CumulVar(index))
            assignments.append(
                {
                    "job_id": job["job_id"],
                    "tech_id": tech["tech_id"],
                    "tech": tech["tech"],
                    "site": job["site"],
                    "start": clock_time(start),
                    "end": clock_time(start + job["minutes"]),
                }
            )
            index = solution.Value(routing.NextVar(index))
    assignments.sort(key=lambda assignment: assignment["job_id"])
    initial = {job.row["job_id"]: job.row for job in jobs}
    tech_names = {tech["tech_id"]: tech["tech"] for tech in crew}
    changes = []
    for assignment in assignments:
        job = initial[assignment["job_id"]]
        old_start = clock_time(job["initial_start"]) if job["initial_start"] is not None else None
        if job["initial_tech"] != assignment["tech_id"] or old_start != assignment["start"]:
            changes.append(
                {
                    "job_id": job["job_id"],
                    "from_tech": tech_names.get(job["initial_tech"]),
                    "to_tech": assignment["tech"],
                    "from_start": old_start,
                    "to_start": assignment["start"],
                }
            )
    return {"solver": "ortools", "assignments": assignments, "changes": changes}
