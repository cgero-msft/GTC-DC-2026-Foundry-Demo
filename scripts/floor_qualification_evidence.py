"""Fail-closed, read-only revalidation of one five-cold-run floor cohort.

This module imports only the standard library until validation is requested.
File hashes detect changed evidence; they are integrity bindings, not signatures
or a substitute for the operator's fresh portal observation.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

MODEL = "qwen2.5-7b-instruct-generic-gpu:4"
SCHEMA = 1


class EvidenceError(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise EvidenceError(reason)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise EvidenceError(f"Missing or corrupt evidence: {Path(path).name}") from error


def write(path, value):
    with Path(path).open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


def json_lines(path):
    try:
        return [json.loads(line) for line in Path(path).read_text("utf-8").splitlines()]
    except (OSError, ValueError) as error:
        raise EvidenceError(f"Missing or corrupt ledger: {Path(path).name}") from error


def identities(rows, *, allow_duplicates=False):
    require(isinstance(rows, list) and bool(rows), "Empty identities are not proof.")
    found = []
    for row in rows:
        require(isinstance(row, dict)
                and re.fullmatch(r"[0-9a-f]{32}", str(row.get("trace_id", "")))
                and re.fullmatch(r"[0-9a-f]{16}", str(row.get("span_id", ""))),
                "Invalid ledger/query identity.")
        found.append((row["trace_id"], row["span_id"]))
    require(allow_duplicates or len(found) == len(set(found)), "Duplicate ledger/query identities.")
    return set(found)


def aware(value):
    try:
        parsed = datetime.fromisoformat(value)
        require(parsed.tzinfo is not None and parsed.utcoffset().total_seconds() == 0,
                "An explicit UTC timestamp is required.")
        return parsed.astimezone(UTC)
    except (TypeError, ValueError, AttributeError) as error:
        raise EvidenceError("Invalid UTC timestamp.") from error


def number(value):
    return type(value) in (float, int) and math.isfinite(value)


def portal_detail_recorded(value):
    return isinstance(value, str) and bool(value.strip()) and value.strip().casefold() not in {
        "not recorded", "unknown", "unsure", "not sure",
    }


def network(row, state, target):
    from local_runtime.floor_network import RULE, classify_network

    require(isinstance(row, dict) and row.get("rule") == RULE
            and row.get("verified") is True and row.get("state") == state
            and row.get("target_sha256") == target
            and re.fullmatch(r"[0-9a-f]{64}", str(target))
            and row.get("adapters_changed") is False,
            "Network rule, target or verified state changed.")
    try:
        actual, _ = classify_network(row["physical"], row["probe"])
    except (KeyError, TypeError, AttributeError) as error:
        raise EvidenceError("Corrupt physical-link/ingestion observation.") from error
    require(actual == state and row["probe"].get("payload_sent") is False,
            "Raw network observations do not support the recorded state.")
    require(type(row.get("sample_started_ns")) is int
            and type(row.get("sample_completed_ns")) is int
            and 0 < row["sample_started_ns"] <= row["sample_completed_ns"],
            "Invalid network observation timing.")
    require(aware(row["utc_started"]) <= aware(row["utc_completed"]),
            "Network wall-clock interval is invalid.")


def clean_ownership(ready, cold, cleanup, worker, samples, model):
    from scripts.floor_proof import safety_reasons

    require(type(cold.get("pid")) is int and cold["pid"] > 0
            and number(cold.get("created")) and cold["created"] > 0,
            "Cold process creation-bound identity is missing.")
    require(ready.get("pid") == cold["pid"]
            and ready.get("model", {}).get("id") == model
            and ready["model"].get("is_cached") is True
            and ready["model"].get("is_loaded") is True
            and ready["model"].get("ep") == "WebGPUExecutionProvider",
            "Exact cached native model/provider ownership is unverified.")
    require(ready.get("health") == {"responsive": True, "model_verified": True},
            "Owned model endpoint health was not checked.")
    require(cleanup.get("returncode") == 0 and cleanup.get("endpoint_closed") is True
            and cleanup.get("forced_termination") is False
            and cleanup.get("safety_stop") == [], "Unclean or unsafe SDK shutdown.")
    owned = cleanup.get("owned_processes")
    require(isinstance(owned, list) and owned and all(
        type(p.get("pid")) is int and p["pid"] > 0
        and number(p.get("created")) and p["created"] > 0 and p.get("exited") is True
        for p in owned)
            and any(p.get("pid") == cold["pid"] and p.get("created") == cold["created"]
                    for p in owned)
            and type(cleanup.get("popen_pid")) is int
            and any(p["pid"] == cleanup["popen_pid"] for p in owned),
            "Owned SDK worker/launcher process exit is unverified.")
    require(worker.get("pid") == cold["pid"] and worker.get("server_stopped") is True
            and worker.get("loaded_after_unload") == [] and worker.get("manager_closed") is True
            and not any(k.endswith("error") for k in worker), "SDK unload/close failed.")
    require(isinstance(samples, list) and bool(samples)
            and all(not safety_reasons(sample) for sample in samples),
            "Actual commit/GPU safety observations failed; available RAM is record-only.")


def cache_coverage(records, capture):
    from local_runtime.span_ledger import envelope_identity

    expected = identities(records)
    require(capture.get("errors") == [] and bool(capture.get("files")),
            "Real cache coverage is missing or corrupt.")
    found = set()
    for file in capture["files"]:
        require(isinstance(file.get("name"), str) and file.get("envelopes"),
                "Invalid cache identity projection.")
        for envelope in file["envelopes"]:
            identity = envelope_identity(envelope)
            if identity:
                found.add(identity)
    require(expected <= found, "Finished pending IDs are absent from actual SDK cache.")


def check_pins(pins):
    require(isinstance(pins, dict) and bool(pins), "Source/snapshot pins are missing.")
    for path, expected in pins.items():
        require(isinstance(expected, str) and re.fullmatch(r"[0-9a-f]{64}", expected),
                "Invalid source/snapshot hash.")
        require(Path(path).is_file() and digest(path) == expected,
                "Frozen source, dependency or snapshot changed.")


def seal(directory):
    files = {str(path.relative_to(directory)): digest(path)
             for path in sorted(directory.rglob("*")) if path.is_file()}
    write(directory / "file-manifest.json", {"schema_version": SCHEMA, "files": files})


def verify_manifest(directory):
    manifest = read(directory / "file-manifest.json")
    require(manifest.get("schema_version") == SCHEMA and bool(manifest.get("files")),
            "Missing evidence hash bindings.")
    for name, expected in manifest["files"].items():
        path = directory / name
        require(path.resolve().is_relative_to(directory.resolve()) and not path.is_symlink()
                and path.is_file() and digest(path) == expected,
                "Evidence file is missing, changed or outside its bound directory.")
    actual = {str(p.relative_to(directory)) for p in directory.rglob("*") if p.is_file()
              and p.name != "file-manifest.json" and not p.name.startswith("finalization-receipt_")}
    require(actual == set(manifest["files"]), "Unbound evidence files were added or removed.")
    return digest(directory / "file-manifest.json")


def check_query(records, query, resource, window_start, window_end, target_model):
    from scripts.floor_observability import build_ledger_query, compare_ledger_rows

    require(query.get("status") == "success" and query.get("resource_id") == resource,
            "Query was partial, failed or used a different resource.")
    start, end = aware(query["start"]), aware(query["end"])
    require(start == aware(window_start) and end == aware(window_end)
            and query.get("query") == build_ledger_query(records, start, end),
            "Query window or exact trace-ID scope changed.")
    rows = query.get("rows")
    if rows == []:
        return compare_ledger_rows(records, [])
    require(identities(rows, allow_duplicates=True) <= identities(records),
            "Foreign query identities are not proof.")
    verdict = compare_ledger_rows(records, rows)
    support_prefix = ("fastapi.", "GET ", "POST ", "PUT ", "PATCH ", "DELETE ", "HEAD ", "OPTIONS ")
    support_names = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
    names = {(r["trace_id"], r["span_id"]): r["name"] for r in records}
    for row in rows:
        name = names[(row["trace_id"], row["span_id"])]
        if name not in support_names and not name.startswith(support_prefix):
            require(row.get("model") == target_model, "Arrived agent/model/tool model changed.")
    require(verdict["attribute_failures"] == 0, "Arrived agent attributes are invalid.")
    return verdict


def validate(directory, *, portal=None, allow_synthetic=False):
    """Recompute gates from bound observations, never saved pass booleans."""
    from local_runtime.floor_acceptance import evaluate_floor_series, evaluate_floor_turn
    from scripts.floor_observability import compare_ledger_rows

    directory = Path(directory)
    binding = verify_manifest(directory)
    proof = read(directory / "automated-proof.json")
    require(proof.get("schema_version") == SCHEMA
            and proof.get("state") == "awaiting_portal_confirmation"
            and proof.get("summary_enabled") is False and proof.get("model") == MODEL,
            "Not a completed summary-OFF cohort.")
    require(proof.get("synthetic") is False or allow_synthetic,
            "Synthetic test evidence can never qualify a real cohort.")
    check_pins(read(directory / "source-hashes.json"))
    check_pins(read(directory / "snapshot-hashes.json"))
    snapshot = Path(proof["snapshot"])
    require(set(read(directory / "snapshot-hashes.json")) == {
        str(snapshot / name) for name in ("field.db", "manuals.db", "snapshot.json")
    }, "Snapshot binding is incomplete.")
    records = json_lines(directory / "span-ledger.jsonl")
    all_ids = identities(records)
    require(all(isinstance(r.get("name"), str) and r["name"]
                and type(r.get("start_time_ns")) is int for r in records),
            "Invalid checked ledger content.")
    require(read(directory / "checked-ledger.json") == records, "Checked ledger changed.")
    for path in directory.glob("*.cache-errors.jsonl"):
        require(not path.read_text("utf-8").strip(), "Ledger/storage errors were recorded.")
    accepted = json_lines(directory / "span-ledger.sent.jsonl")
    require(identities(accepted) == all_ids, "Exporter acceptance does not cover the ledger.")
    preflight = read(directory / "preflight.json")
    require(preflight.get("resource_id") == proof["resource_id"],
            "Query resource differs from the prepared configuration.")
    target = proof["target_sha256"]
    reconnect = read(directory / "reconnect.json")
    last_offline, first_online = reconnect["last_offline"], reconnect["first_online"]
    network(last_offline, "OFFLINE", target)
    network(first_online, "ONLINE", target)
    earliest = last_offline["sample_started_ns"]
    require(earliest < first_online["sample_completed_ns"]
            and reconnect.get("earliest_ns") == earliest
            and reconnect.get("latest_ns") == first_online["sample_completed_ns"],
            "Reconnect uncertainty bracket is invalid.")
    history = json_lines(directory / "network-observations.jsonl")
    require(last_offline in history and first_online in history,
            "Reconnect bounds are not actual recorded probes.")
    online_index = history.index(first_online)
    first_offline_index = next((i for i, row in enumerate(history)
                                if row.get("verified") is True and row.get("state") == "OFFLINE"), -1)
    require(first_offline_index >= 1
            and not any(row.get("state") == "ONLINE"
                        for row in history[first_offline_index:online_index]),
            "An earlier reconnect was observed; this is not one offline window.")
    require([row for row in history[:online_index] if row.get("verified") is True
             and row.get("state") == "OFFLINE"][-1] == last_offline,
            "Reconnect does not use the last actual offline probe start.")
    query = read(directory / "arrival-query.json")
    acceptance = read(directory / "accepted-proof.json")
    require(type(acceptance.get("query_attempt")) is int and acceptance["query_attempt"] > 0
            and acceptance.get("accepted_observation_file") == f"accepted-observation-{acceptance['query_attempt']}.json",
            "Acceptance observation is not bound to the completing query.")
    accepted_observation = read(directory / acceptance["accepted_observation_file"])
    require(identities(accepted_observation.get("records")) == all_ids
            and query == read(directory / f"arrival-query-{acceptance['query_attempt']}.json")
            and type(query.get("started_ns")) is int
            and accepted_observation["completed_ns"] <= query["started_ns"] <= query["completed_ns"],
            "Actual exporter acceptance must precede the isolated arrival query.")
    scope = read(directory / "query-scope.json")
    require(scope.get("records") == records and scope.get("resource_id") == proof["resource_id"]
            and scope.get("start") == proof["query_start"] and scope.get("end") == proof["query_end"],
            "Query input is not bound to the checked ledger and configured resource.")
    expected_start = datetime.fromtimestamp(min(r["start_time_ns"] for r in records) / 1e9, UTC) - timedelta(seconds=1)
    require(aware(proof["query_start"]) == expected_start
            and aware(proof["query_end"]) == aware(first_online["utc_completed"]) + timedelta(seconds=1)
            and max(r["start_time_ns"] for r in records) / 1e9 < aware(proof["query_end"]).timestamp(),
            "Actual query window does not narrowly cover the checked spans.")
    verdict = check_query(records, query, proof["resource_id"], proof["query_start"],
                          proof["query_end"], MODEL)
    require(verdict["complete"], "Accepted or partially arrived spans are not delivery.")
    completed = query.get("completed_ns")
    require(type(completed) is int and first_online["sample_completed_ns"] <= completed,
            "Query completion timing is missing or predates ONLINE.")
    seconds = (completed - earliest) / 1e9
    require(0 <= seconds <= 300, "Actual query completion exceeded conservative 300-second bound.")
    require(aware(query["completed_at"]) >= aware(first_online["utc_completed"]),
            "Query wall-clock timing is invalid.")
    wall_seconds = (aware(query["completed_at"]) - aware(last_offline["utc_started"])).total_seconds()
    require(0 <= wall_seconds <= 300
            and aware(first_online["utc_completed"]) <= aware(query["started_at"]) <= aware(query["completed_at"]),
            "Actual query UTC completion contradicts the conservative five-minute interval.")
    rows = query["rows"]
    cohort_roots = {r["trace_id"] for r in records if r["name"].startswith("invoke_agent")}
    if portal is not None:
        require(portal.get("confirmed") is True
                and portal.get("within_five_minutes") is True
                and portal.get("view") in {"agent_traces", "observability_traces"}
                and portal.get("trace_id") in cohort_roots
                and portal_detail_recorded(portal.get("first_seen")),
                "Fresh human confirmation for this cohort's agent root is required.")
    cases, used, cold_ids, roots = [], set(), set(), set()
    previous_end = 0
    require(proof.get("case_count") == 5, "Exactly five cold cases are required.")
    require({p.name for p in directory.glob("case-*")} == {f"case-{i}" for i in range(1, 6)},
            "Unexpected or missing cold cases.")
    for index in range(1, 6):
        case = directory / f"case-{index}"
        timing = read(case / "lifecycle.json")
        cold = read(case / "cold-identity.json")
        ready = read(case / "verified-ready.json")
        cleanup = read(case / "ownership-cleanup.json")
        clean_ownership(ready, cold, cleanup, read(case / "worker-cleanup.json"),
                        read(case / "memory.json"), MODEL)
        identity = (cold["pid"], cold["created"])
        require(identity not in cold_ids, "Cold SDK instance identity was reused.")
        cold_ids.add(identity)
        require(previous_end < timing["sdk_start_ns"] < timing["question_start_ns"]
                < timing["question_end_ns"] <= timing["cleanup_completed_ns"],
                "Cold SDK lifetimes overlap or timing is invalid.")
        previous_end = timing["cleanup_completed_ns"]
        before_sdk = read(case / "network-before-sdk.json")
        before, after = read(case / "network-before.json"), read(case / "network-after.json")
        after_cleanup = read(case / "network-after-cleanup.json")
        for observation in (before_sdk, before, after, after_cleanup):
            network(observation, "OFFLINE", target)
            require(observation in history, "Case network probe is not in the cohort history.")
        require(before_sdk["sample_completed_ns"] <= timing["sdk_start_ns"]
                and timing["sdk_start_ns"] < before["sample_started_ns"]
                and before["sample_completed_ns"] <= timing["question_start_ns"]
                and timing["question_end_ns"] <= after["sample_started_ns"]
                and after["sample_completed_ns"] <= timing["cleanup_completed_ns"]
                and timing["cleanup_completed_ns"] <= after_cleanup["sample_started_ns"]
                and after_cleanup["sample_completed_ns"] <= first_online["sample_started_ns"],
                "Required fresh offline observations do not bracket SDK/turn.")
        hypothesis = read(case / "hypothesis.json")
        require(aware(hypothesis["at"]) <= aware(before_sdk["utc_started"]),
                "Hypothesis was not recorded before this case.")
        subset = read(case / "ledger-records.json")
        subset_ids = identities(subset)
        require(subset_ids <= all_ids and not used & subset_ids
                and all(row in records for row in subset), "Case ledger attribution is invalid.")
        used |= subset_ids
        cache_coverage(subset, read(case / "offline-cache.json"))
        state = read(case / "offline-ledger-status.json")
        require(state.get("sent_spans") == 0 and state.get("cache_read_errors") == 0
                and state.get("ledger_error") is None and state.get("storage_error") is None
                and state.get("cache_snapshot_raced") is False,
                "Offline ledger/storage status was unsafe.")
        agent_roots = [r for r in subset if r["name"].startswith("invoke_agent")]
        require(len(agent_roots) == 1, "Exactly one invoke_agent root per cold case is required.")
        roots.add(agent_roots[0]["trace_id"])
        turn = read(case / "turn-private.json")
        require(turn.get("model") == MODEL and turn.get("error") is None
                and turn.get("summary", {}).get("enabled") is False
                and turn.get("requests") and turn.get("raw_responses")
                and turn.get("native_tool_calls"), "Incomplete native summary-OFF turn capture.")
        per_rows = [r for r in rows if (r["trace_id"], r["span_id"]) in subset_ids]
        delivery = compare_ledger_rows(subset, per_rows)
        delivery.update(scope="real-adapter-offline", seconds_after_reconnect=seconds,
                        reason="Bound ledger/query arrival and fresh human portal observation required.")
        if portal is not None:
            delivery["portal_view"] = portal["view"]
        assessment = evaluate_floor_turn(turn, cold_started=True, adapters_before=before,
                                         adapters_after=after, snapshot=snapshot,
                                         trace_proof=delivery)
        require(all(assessment["gates"][g]["status"] == "pass" for g in ("F1", "F2a", "F2b")),
                "Recomputed F1/F2 failed; failed runs cannot be rescored away.")
        cases.append({**assessment, "index": index})
    require(used == all_ids and len(roots) == 5, "Cohort ledger/agent-root coverage is incomplete.")
    require(previous_end <= first_online["sample_started_ns"],
            "A model was still owned when reconnect observation began.")
    require(roots == cohort_roots, "Agent roots are not bound to all five cold cases.")
    return {"schema_version": SCHEMA, "evidence_manifest_sha256": binding,
            "synthetic": proof["synthetic"],
            "query_duplicate_rows": verdict["duplicate_rows"],
            "model": MODEL, "agent_root_trace_ids": sorted(roots), "cases": cases,
            "seconds_after_reconnect_conservative": seconds,
            **evaluate_floor_series(cases), "final_acceptance_awarded": False,
            "backup_clip": "separately required; not verified by this runner",
            "scope": proof["scope"]}
