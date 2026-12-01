"""Operator-controlled five-cold-run qualification; default is ONLINE preflight only.

No adapter commands, downloads, sign-ins, retuning or automatic G2 award. The
automated half ends awaiting a fresh human portal observation. Raw synthetic
business captures remain local. The exercised path is core CLI, not browser UI.
Imports and argument registration deliberately require only the standard library.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter_ns
from uuid import uuid4

ROOT = Path(__file__).parent.parent
PROJECT = ROOT
SOURCE = ROOT
MODEL = "qwen2.5-7b-instruct-generic-gpu:4"
SCOPE = "core CLI run_floor/native tools; browser FieldConsole UI NOT exercised"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--sdk-root", type=Path, default=PROJECT / ".runtime" / "sdk")
    parser.add_argument("--snapshot", type=Path, default=PROJECT / ".runtime" / "snapshot")
    parser.add_argument("--evidence-root", type=Path, default=PROJECT / ".runtime" / "qualification")
    parser.add_argument("--project-env-file", type=Path, help="Existing .env; otherwise resolve the registered source's defaultEnvironment.")
    parser.add_argument("--network-target-file", type=Path, default=PROJECT / ".runtime" / "network-target.json")
    parser.add_argument("--variant", default=MODEL, choices=(MODEL,))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--run", action="store_true", help="Arm exactly five fresh cold cases inside ONE human-controlled offline window; never changes adapters.")
    modes.add_argument("--check-only", action="store_true", help="ONLINE configuration and real SDK cache persistence probe only (also the default); NO model.")
    modes.add_argument("--finalize", type=Path, metavar="EVIDENCEDIR", help="Revalidate bound raw evidence and attach a fresh human portal observation; NO model.")
    parser.add_argument("--offline-wait-seconds", type=int, default=600)
    parser.add_argument("--reconnect-wait-seconds", type=int, default=600)
    parser.add_argument("--portal-confirmed", action="store_true")
    parser.add_argument("--portal-within-five-minutes", action="store_true", help="Human explicitly confirms this cohort's portal trace was visible within five minutes of reconnect; unknown/late is not a pass.")
    parser.add_argument("--portal-view", choices=("agent_traces", "observability_traces"))
    parser.add_argument("--portal-trace-id", help="One invoke_agent root from THIS NEW cohort, not G1.")
    parser.add_argument("--portal-first-seen", help="Human observation/estimate verbatim; unknown or not-recorded timing cannot qualify.")
    parser.add_argument("--portal-screenshot", type=Path, help="Optional existing screenshot; only its path/hash are recorded in the new receipt.")


@contextmanager
def environment(values):
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update({key: str(value) for key, value in values.items()})
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def now():
    return datetime.now(UTC).isoformat()


def append(path, value):
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def fresh_directory(root, content="floor-qualification"):
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    for version in range(1, 100000):
        directory = root / f"contoso-field-agent_{content}_v{version}_{stamp}"
        try:
            directory.mkdir()
            return directory
        except FileExistsError:
            continue
    raise RuntimeError("Evidence directory version range exhausted.")


def resolve_environment_file(explicit=None):
    from scripts.floor_qualification_evidence import read, require

    if explicit is not None:
        path = explicit.resolve()
    else:
        name = read(SOURCE / ".azure" / "config.json").get("defaultEnvironment")
        require(isinstance(name, str) and name and Path(name).name == name
                and name not in {".", ".."}, "Registered defaultEnvironment is invalid.")
        path = SOURCE / ".azure" / name / ".env"
    require(path.is_file(), "The existing project environment file is unavailable.")
    return path


def resource_id(environment_file):
    from scripts.floor_qualification_evidence import require

    value = os.environ.get("APPLICATIONINSIGHTS_RESOURCE_ID", "").strip()
    if not value:
        for line in environment_file.read_text("utf-8-sig").splitlines():
            key, separator, raw = line.partition("=")
            if separator and key.strip() == "APPLICATIONINSIGHTS_RESOURCE_ID":
                raw = raw.strip()
                value = json.loads(raw) if raw.startswith('"') else raw.strip("'")
    require(isinstance(value, str) and value.startswith("/subscriptions/")
            and "/providers/microsoft.insights/components/" in value.casefold(),
            "Configured APPLICATIONINSIGHTS_RESOURCE_ID is required; no discovery/fallback.")
    return value


async def joined_thread(operation, *, cancel=None):
    """Never race an abandoned start/flush thread against owned cleanup."""
    task = asyncio.create_task(asyncio.to_thread(operation))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if cancel is not None:
            cancel()
        try:
            await asyncio.shield(task)
        except Exception as error:  # noqa: BLE001 - cancellation remains primary; caller persists abort.
            print(json.dumps({"cancelled_operation_error_type": type(error).__name__,
                              "detail": "Owned operation joined before cleanup; no external body logged."}), file=sys.stderr)
        raise


async def joined_cleanup(operation):
    task = asyncio.create_task(operation())
    interrupted = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            interrupted = True
            if task.done():
                raise
    if interrupted:
        raise asyncio.CancelledError
    return result


class Components:
    """External boundaries; tests replace observations, SDK and transport only."""

    synthetic = False
    sleep = staticmethod(asyncio.sleep)

    def pins(self, args):
        from importlib.metadata import distribution

        from scripts.floor_qualification_evidence import digest, require

        files = [p for base in (ROOT / "src", ROOT / "scripts") for p in base.rglob("*")
                 if p.is_file() and p.suffix in {".py", ".md", ".html", ".js", ".css"}]
        files += [ROOT / "pyproject.toml", args.sdk_root / "map.py",
                  args.sdk_root / "requirements.txt"]
        for package in ("agent-framework-core", "agent-framework-openai", "openai", "httpx",
                        "httpx2", "opentelemetry-sdk", "opentelemetry-api", "azure-core",
                        "azure-identity", "azure-ai-projects", "azure-monitor-query",
                        "azure-monitor-opentelemetry-exporter", "psutil"):
            installed = distribution(package)
            files.extend(Path(installed.locate_file(p)) for p in installed.files or []
                         if str(p).endswith(".py") or Path(p).name == "METADATA")
        sdk_site = args.sdk_root / ".venv" / "Lib" / "site-packages"
        files.extend((sdk_site / "foundry_local_sdk").rglob("*.py"))
        files.extend(p / "METADATA" for p in sdk_site.glob("foundry_local_sdk-*.dist-info"))
        require((sdk_site / "foundry_local_sdk").is_dir(), "Existing isolated SDK is missing.")
        return {str(p.resolve()): digest(p) for p in sorted(set(files))}

    def prepare(self, args):
        from urllib.parse import urlsplit

        from local_runtime.telemetry_storage import prepare_telemetry_storage
        from scripts.floor_observability import prepare_offline_configuration
        from scripts.floor_qualification_evidence import require

        env = resolve_environment_file(args.project_env_file)
        prepared = prepare_offline_configuration(env, args.network_target_file)
        parts = {key.casefold(): value for item in prepared.connection_string.split(";") if "=" in item
                 for key, value in [item.split("=", 1)]}
        endpoint = urlsplit(parts.get("ingestionendpoint", ""))
        require(endpoint.scheme == "https" and endpoint.hostname == prepared.ingestion_host
                and not endpoint.username and not endpoint.password,
                "Saved probe target does not match the current in-memory ingestion configuration.")
        storage = prepare_telemetry_storage(PROJECT)
        return prepared, storage, env, resource_id(env)

    async def network(self, host):
        from local_runtime.floor_network import read_floor_network

        return await joined_thread(lambda: read_floor_network(host))

    def configure(self, connection, directory):
        from local_runtime.floor_transport import ObservedIngestionTransport
        from local_runtime.telemetry import configure_local_telemetry

        private = (connection, *[p.split("=", 1)[1] for p in connection.split(";") if "=" in p])
        transport = ObservedIngestionTransport(directory / "ingestion-http.jsonl", private_values=private)
        try:
            telemetry = configure_local_telemetry(connection_string=connection, transport=transport)
        except BaseException:
            transport.close()
            raise
        return telemetry, transport

    def server(self, args, directory):
        from scripts.floor_proof import OwnedServer

        return OwnedServer(args.sdk_root, directory, args.variant)

    def cold_identity(self, ready):
        import psutil

        return {"pid": ready["pid"], "created": psutil.Process(ready["pid"]).create_time()}

    async def turn(self, **kwargs):
        from field_agent.floor_agent import run_floor

        return await run_floor(**kwargs)

    async def query(self, payload, seconds):
        return await query_process(payload, seconds)


def cache_projection(ledger):
    """Persist actual cached envelope identities, not secrets or a cache-empty inference."""
    from local_runtime.span_ledger import envelope_identity

    files, errors = [], []
    for path in sorted(ledger.storage_directory.glob("*.blob*")):
        if path.name.endswith(".tmp") or not path.is_file():
            continue
        envelopes = []
        try:
            for line in path.read_text("utf-8").splitlines():
                envelope = json.loads(line)
                identity = envelope_identity(envelope)
                if identity is not None:
                    envelopes.append({"tags": {"ai.operation.id": identity[0]},
                                      "data": {"baseData": {"id": identity[1]}}})
            files.append({"name": path.name, "envelopes": envelopes})
        except (OSError, ValueError, TypeError, AttributeError) as error:
            errors.append({"name": path.name, "error_type": type(error).__name__})
    return {"scope": "Identity-only projection parsed from real SDK cache while OFFLINE; no iKey/body/config copied",
            "files": files, "errors": errors}


async def observe(components, host, directory):
    started = now()
    observation = await components.network(host)
    observation = {**observation, "utc_started": started, "utc_completed": now()}
    append(directory / "network-observations.jsonl", observation)
    return observation


async def wait_state(components, host, directory, state, target, timeout):
    from scripts.floor_qualification_evidence import network, require

    deadline = perf_counter_ns() + timeout * 1_000_000_000
    last_offline = None
    while perf_counter_ns() < deadline:
        observation = await observe(components, host, directory)
        require(observation.get("target_sha256") == target, "Ingestion probe target changed.")
        if observation.get("verified") is True and observation.get("state") == "OFFLINE":
            network(observation, "OFFLINE", target)
            last_offline = observation
        if observation.get("verified") is True and observation.get("state") == state:
            network(observation, state, target)
            return observation, last_offline
        await components.sleep(2)
    raise TimeoutError(f"Timed out waiting for human-controlled verified {state}.")


async def one_case(args, components, directory, index, telemetry, transport, host, target, seen):
    from local_runtime.floor_acceptance import evaluate_floor_turn
    from scripts.floor_qualification_evidence import (
        cache_coverage,
        check_pins,
        clean_ownership,
        identities,
        network,
        read,
        require,
        write,
    )
    from scripts.local_rehearsal import COLD

    case = directory / f"case-{index}"
    case.mkdir()
    check_pins(read(directory / "source-hashes.json"))
    check_pins(read(directory / "snapshot-hashes.json"))
    write(case / "hypothesis.json", {
        "at": now(), "case": index,
        "hypothesis": "The unchanged cached stage model cold-starts offline and answers the complete question using native current-turn tools.",
        "prediction": "F1/F2 pass; all finished pending span IDs are really cached; clean SDK unload/exit.",
        "if_true": "Continue this fresh five-case cohort, then reconnect/query and await human portal confirmation.",
        "if_false": "Stop immediately, retain evidence; do not retune, restart or splice G1.",
        "speed": "Record only; 20 seconds is a target, not an F1-F4 gate.",
    })
    before_sdk = await observe(components, host, directory)
    write(case / "network-before-sdk.json", before_sdk)
    network(before_sdk, "OFFLINE", target)
    previous = telemetry.ledger.records()
    old_ids = identities(previous) if previous else set()
    server = components.server(args, case)
    lifecycle = {"sdk_start_ns": perf_counter_ns()}
    transport.set_phase(f"offline-case-{index}", blocked=False)
    ready = cold = None
    try:
        def cancel_start():
            server.unsafe = ["operator_cancelled"]
            server.send({"action": "stop"})

        ready = await joined_thread(server.start, cancel=cancel_start)
        write(case / "verified-ready.json", ready)
        cold = components.cold_identity(ready)
        write(case / "cold-identity.json", cold)
        require((cold["pid"], cold["created"]) not in seen, "An SDK instance was reused.")
        seen.add((cold["pid"], cold["created"]))
        before = await observe(components, host, directory)
        write(case / "network-before.json", before)
        network(before, "OFFLINE", target)
        lifecycle["question_start_ns"] = perf_counter_ns()
        with telemetry.turn(f"g2-{directory.name}-{index}"[-128:], offline=True, beat="0", model_name=args.variant):
            async with asyncio.timeout(180):
                turn = await components.turn(
                    base_url=ready["endpoint"] + "/v1", model=args.variant, snapshot=args.snapshot,
                    question=COLD, summary_enabled=False,
                    on_event=lambda value: append(case / "events.jsonl", value),
                )
        lifecycle["question_end_ns"] = perf_counter_ns()
        write(case / "turn-private.json", turn)
        after = await observe(components, host, directory)
        write(case / "network-after.json", after)
        network(after, "OFFLINE", target)
        assessment = evaluate_floor_turn(turn, cold_started=True, adapters_before=before,
                                         adapters_after=after, snapshot=args.snapshot)
        write(case / "automated-assessment.json", assessment)
        write(case / "measurements.json", {
            "load_seconds": ready["load_seconds"], "answer_seconds": turn["total_seconds"],
            "first_tool_seconds": next((e["seconds"] for e in turn.get("events", []) if e.get("event") == "tool_start"), None),
            "speed_gated": False, "summary_enabled": False, "scope": SCOPE,
        })
    finally:
        async def close():
            return await joined_thread(server.close)

        cleanup = await joined_cleanup(close)
        lifecycle["cleanup_completed_ns"] = perf_counter_ns()
        write(case / "lifecycle.json", lifecycle)
    if ready is not None and cold is not None:
        clean_ownership(ready, cold, cleanup, read(case / "worker-cleanup.json"),
                        read(case / "memory.json"), args.variant)
    after_cleanup = await observe(components, host, directory)
    write(case / "network-after-cleanup.json", after_cleanup)
    network(after_cleanup, "OFFLINE", target)
    require(not transport.denied, "Ingestion authorization was denied; no fallback.")
    # Include SDK health and shutdown support spans, not just the question.
    # False is normal offline; only actual persisted identities prove caching.
    await joined_cleanup(telemetry.force_flush)
    require(not transport.denied, "Ingestion authorization was denied; no fallback.")
    state = telemetry.ledger.status(include_persisted_identities=True)
    write(case / "offline-ledger-status.json", state)
    require(state.get("sent_spans") == 0 and state.get("cache_read_errors") == 0
            and state.get("ledger_error") is None and state.get("storage_error") is None
            and state.get("cache_snapshot_raced") is False,
            "Offline SDK cache/ledger errors or unexpected acceptance.")
    records = [r for r in telemetry.ledger.records() if (r["trace_id"], r["span_id"]) not in old_ids]
    write(case / "ledger-records.json", records)
    cache = cache_projection(telemetry.ledger)
    write(case / "offline-cache.json", cache)
    cache_coverage(records, cache)
    require(turn.get("error") is None and turn.get("summary", {}).get("enabled") is False
            and all(assessment["gates"][g]["status"] == "pass" for g in ("F1", "F2a", "F2b")),
            "Qualification failed at F1/F2 or product error; cohort stopped.")
    check_pins(read(directory / "source-hashes.json"))
    check_pins(read(directory / "snapshot-hashes.json"))
    print(json.dumps({"case": index, "automated_F1_F2": "pass", "F3": "unverified", "owned_sdk": "closed"}), flush=True)
    return after_cleanup


async def deliver(args, components, directory, telemetry, transport, host, target, last_offline, resource, env):
    from scripts.floor_qualification_evidence import (
        check_query,
        identities,
        json_lines,
        network,
        require,
        write,
    )

    print("Five cold cases stopped cleanly. Reconnect physically now; meter stays alive for real cache replay.", flush=True)
    first_online, observed_offline = await wait_state(
        components, host, directory, "ONLINE", target, args.reconnect_wait_seconds,
    )
    last_offline = observed_offline or last_offline
    earliest = last_offline["sample_started_ns"]
    write(directory / "reconnect.json", {
        "last_offline": last_offline, "first_online": first_online,
        "earliest_ns": earliest, "latest_ns": first_online["sample_completed_ns"],
        "human_reconnect_timestamp": "not recorded; uncertainty bracket uses actual probe intervals",
    })
    deadline = earliest + 300_000_000_000
    records = telemetry.ledger.records()
    write(directory / "checked-ledger.json", records)
    expected = identities(records)
    start = datetime.fromtimestamp(min(r["start_time_ns"] for r in records) / 1e9, UTC) - timedelta(seconds=1)
    end = datetime.fromisoformat(first_online["utc_completed"]) + timedelta(seconds=1)
    payload = {"records": records, "resource_id": resource, "environment_file": str(env),
               "start": start.isoformat(), "end": end.isoformat()}
    write(directory / "query-scope.json", payload)
    print(json.dumps({
        "state": "replaying_and_querying",
        "portal_agent_root_trace_ids": sorted({r["trace_id"] for r in records
                                                if r["name"].startswith("invoke_agent")}),
        "conservative_portal_deadline_utc": (
            datetime.fromisoformat(last_offline["utc_started"]) + timedelta(seconds=300)
        ).isoformat(),
        "portal_action": "Check a NEW root now in Create > Agents > contoso-field-agent-local > Traces; record first visibility while replay/query continues.",
    }), flush=True)
    transport.set_phase("online-cache-replay", blocked=False)
    attempt = 0
    while perf_counter_ns() < deadline:
        require(not transport.denied, "Definitive 401/403; delivery stopped without auth fallback.")
        online = await observe(components, host, directory)
        network(online, "ONLINE", target)
        await joined_cleanup(telemetry.force_flush)
        require(not transport.denied, "Definitive 401/403; delivery stopped without auth fallback.")
        state = telemetry.ledger.status(include_persisted_identities=True)
        append(directory / "delivery-observations.jsonl", {"at": now(), "status": state})
        require(state.get("ledger_error") is None and state.get("storage_error") is None
                and state.get("cache_read_errors") == 0, "Delivery ledger/storage is corrupt.")
        require(identities(telemetry.ledger.records()) == expected, "Ledger grew during query; no self-observability allowed.")
        if state["sent_spans"] == len(expected) and state["pending_spans"] == 0:
            attempt += 1
            accepted = json_lines(telemetry.ledger.sent_path)
            require(identities(accepted) == expected, "Exporter accepted IDs differ from checked ledger.")
            accepted_file = f"accepted-observation-{attempt}.json"
            write(directory / accepted_file, {"at": now(), "completed_ns": perf_counter_ns(),
                                               "records": accepted, "status": state})
            remaining = (deadline - perf_counter_ns()) / 1e9
            require(remaining > 0, "Conservative reconnect query deadline expired.")
            query_started_at, query_started_ns = now(), perf_counter_ns()
            query = await components.query(payload, min(35, remaining))
            query.update(started_ns=query_started_ns, started_at=query_started_at,
                         completed_ns=perf_counter_ns(), completed_at=now())
            write(directory / f"arrival-query-{attempt}.json", query)
            verdict = check_query(records, query, resource, payload["start"], payload["end"], args.variant)
            if verdict["complete"]:
                require(query["completed_ns"] <= deadline, "All spans arrived too late for F3.")
                write(directory / "arrival-query.json", query)
                write(directory / "accepted-proof.json", {
                    "at": now(), "accepted_identities": sorted(expected), "query_attempt": attempt,
                    "accepted_observation_file": accepted_file, "acceptance_is_not_arrival": True,
                })
                return records, payload
        await components.sleep(min(5, max(0, (deadline - perf_counter_ns()) / 1e9)))
    raise TimeoutError("No complete ledger-ID scoped arrival proof within conservative 300 seconds.")


async def qualify(args, *, components=None):
    from scripts.floor_qualification_evidence import (
        check_pins,
        digest,
        network,
        require,
        seal,
        validate,
        write,
    )

    components = components or Components()
    directory = fresh_directory(args.evidence_root)
    telemetry = transport = None
    stage = "online-preparation"
    completed = False
    short = PROJECT / ".runtime" / "t" / uuid4().hex[:8]
    work = short / "work"
    work.mkdir(parents=True, exist_ok=False)
    print(json.dumps({"evidence_directory": str(directory), "scope": SCOPE}), flush=True)
    try:
        with environment({"TMP": work, "TEMP": work, "PYTHONDONTWRITEBYTECODE": "1"}):
            prepared, storage, env, resource = await joined_thread(lambda: components.prepare(args))
            write(directory / "telemetry-location.json", {**storage, "ledger_file": str(directory / "span-ledger.jsonl")})
            require(storage.get("cache_persistence_verified") is True
                    and storage.get("probe_excluded_from_export_cache") is True,
                    "Real SDK cache write/lease probe did not pass; no model may start.")
            target = hashlib.sha256(prepared.ingestion_host.encode()).hexdigest()
            online = await observe(components, prepared.ingestion_host, directory)
            network(online, "ONLINE", target)
            write(directory / "preflight.json", {
                "at": now(), "configuration": "existing DefaultAzureCredential/project; connection RAM only",
                "monitor_token_expiry": prepared.token_expiry, "model_started": False,
                "target_sha256": target, "resource_id": resource,
                "summary_enabled": False, "synthetic": components.synthetic,
            })
            if not args.run:
                print("ONLINE check-only passed: real SDK cache write/lease probe; NO model started. Run explicitly with --run to arm.", flush=True)
                return 0
            stage = "pinning"
            source_pins = components.pins(args)
            snapshot_pins = {str(args.snapshot / name): digest(args.snapshot / name)
                             for name in ("field.db", "manuals.db", "snapshot.json")}
            write(directory / "source-hashes.json", source_pins)
            write(directory / "snapshot-hashes.json", snapshot_pins)
            write(directory / "hypothesis.json", {
                "at": now(), "cohort": "fresh self-contained five cold runs; G1 not reused",
                "prediction": "Unchanged model/tools/instructions/grounding, summary OFF, five F1/F2 cases, real cache coverage then accepted AND arrived IDs within 300 seconds conservatively.",
                "on_failure": "Stop immediately; preserve evidence; no tuning/retry-until-green.",
            })
            print("Armed. Unplug physical links and enable airplane mode yourself. Waiting for verified OFFLINE; no SDK/model has started.", flush=True)
            stage = "waiting-offline"
            await wait_state(components, prepared.ingestion_host, directory, "OFFLINE", target, args.offline_wait_seconds)
            stage = "telemetry-configuration"
            # One provider/meter for all five turns, retained until real replay/query.
            with environment({"LOCAL_TELEMETRY_ENABLED": "1", "TELEMETRY_DIR": storage["cache_directory"],
                              "LOCAL_TELEMETRY_LEDGER": directory / "span-ledger.jsonl"}):
                telemetry, transport = components.configure(prepared.connection_string, directory)
                require(telemetry.ledger is not None, "Live telemetry ledger is required.")
                try:
                    seen = set()
                    for index in range(1, 6):
                        stage = f"case-{index}"
                        last_offline = await one_case(args, components, directory, index, telemetry,
                                                      transport, prepared.ingestion_host, target, seen)
                    stage = "reconnect-delivery"
                    records, payload = await deliver(args, components, directory, telemetry, transport,
                                                      prepared.ingestion_host, target, last_offline, resource, env)
                    require(telemetry.ledger.records() == records, "Checked ledger changed during arrival proof.")
                    check_pins(source_pins)
                    check_pins(snapshot_pins)
                    completed = True
                finally:
                    stage_before_close = stage
                    stage = "telemetry-close"
                    await joined_cleanup(telemetry.aclose)
                    transport.close()
                    stage = stage_before_close
            if completed:
                write(directory / "automated-proof.json", {
                    "schema_version": 1, "state": "awaiting_portal_confirmation", "synthetic": components.synthetic,
                    "at": now(), "case_count": 5, "model": args.variant, "summary_enabled": False,
                    "snapshot": str(args.snapshot), "resource_id": resource, "target_sha256": target,
                    "query_start": payload["start"], "query_end": payload["end"], "scope": SCOPE,
                    "F4": "UNVERIFIED", "G2": "UNVERIFIED", "final_acceptance_awarded": False,
                    "portal_limitation": "G1 Agent Traces worked; Observe Monitor/Traces were empty. Neither is claimed here.",
                })
                seal(directory)
                checked = validate(directory, allow_synthetic=components.synthetic)
                print(json.dumps({"state": "awaiting_portal_confirmation", "agent_root_trace_ids": checked["agent_root_trace_ids"],
                                  "F4": "UNVERIFIED", "G2": "UNVERIFIED", "final_acceptance_awarded": False,
                                  "next": "Human checks a NEW cohort root in Agent Traces, then --finalize with explicit portal fields; backup clip separately required."}), flush=True)
                return 0
    except BaseException as error:
        write(directory / "abort.json", {"at": now(), "stage": stage, "error_type": type(error).__name__,
                                         "state": "aborted", "final_acceptance_awarded": False,
                                         "detail": "No retries or qualification. Preserve all files; external exception text intentionally omitted."})
        raise


async def query_process(payload, timeout):
    """Fresh uninstrumented child, JSON stdin/stdout, no connection/token IPC."""
    from scripts.floor_qualification_evidence import EvidenceError

    env = os.environ.copy()
    for key in ("APPLICATIONINSIGHTS_CONNECTION_STRING", "LOCAL_TELEMETRY_ENABLED", "LOCAL_TELEMETRY_LEDGER", "TELEMETRY_DIR"):
        env.pop(key, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-m", "scripts.floor_qualification", "--query-only",
        cwd=ROOT, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(json.dumps(payload).encode()), timeout)
        if process.returncode != 0:
            try:
                result = json.loads(stdout)
            except ValueError:
                result = {}
            if isinstance(result, dict) and result.get("status") == "failed":
                # Persist only the child's safe protocol fields, never stderr or
                # an external response/credential exception body.
                return {"status": "failed", "error_type": result.get("error_type"),
                        "http_status": result.get("http_status")}
            raise EvidenceError("Isolated query failed; no sign-in/auth fallback or inferred arrival.")
        if len(stdout) > 4_000_000:
            raise EvidenceError("Isolated query exceeded bounded output.")
        return json.loads(stdout)
    finally:
        if process.returncode is None:
            # Creation-bound child handles only, never process-name termination.
            import psutil

            children = []
            try:
                parent = psutil.Process(process.pid)
                children = parent.children(recursive=True)
            except psutil.NoSuchProcess:
                children = []
            for child in reversed(children):
                try:
                    if child.is_running():
                        child.terminate()
                except psutil.NoSuchProcess:
                    continue
            try:
                process.terminate()
            except ProcessLookupError:
                await process.wait()
            else:
                await process.wait()
            await joined_thread(lambda: psutil.wait_procs(children, timeout=5))


def query_only():
    """Private subprocess protocol; no trace provider, model or project discovery."""
    import logging

    from scripts.floor_qualification_evidence import aware, require

    logging.disable(logging.CRITICAL)
    try:
        from azure.identity import DefaultAzureCredential
        from azure.monitor.query import LogsQueryClient

        from scripts.floor_observability import query_ledger

        raw = sys.stdin.buffer.read(2_000_001)
        require(len(raw) <= 2_000_000, "Query input exceeded bound.")
        payload = json.loads(raw)
        require(resource_id(Path(payload["environment_file"])) == payload["resource_id"],
                "Query resource does not match configured APPLICATIONINSIGHTS_RESOURCE_ID.")
        rows = []
        with DefaultAzureCredential(exclude_interactive_browser_credential=True, process_timeout=2,
                                    connection_timeout=2, read_timeout=5, retry_total=0,
                                    logging_enable=False) as credential, LogsQueryClient(
            credential, connection_timeout=2, read_timeout=5, retry_total=0, logging_enable=False,
        ) as client:
            class Capture:
                def query_resource(self, *args, **kwargs):
                    result = client.query_resource(*args, **kwargs)
                    for table in result.tables or []:
                        rows.extend(dict(zip(table.columns, row, strict=True)) for row in table.rows)
                    return result

            verdict = query_ledger(Capture(), payload["resource_id"], payload["records"],
                                   aware(payload["start"]), aware(payload["end"]))
        print(json.dumps({"status": "success", "resource_id": payload["resource_id"],
                          "query": verdict["query"], "start": verdict["start"], "end": verdict["end"],
                          "rows": rows}), flush=True)
        return 0
    except Exception as error:  # noqa: BLE001 - do not serialize credential/HTTP exception bodies.
        print(json.dumps({"status": "failed", "error_type": type(error).__name__,
                          "http_status": getattr(error, "status_code", None)}), flush=True)
        return 2


def finalize(args):
    from scripts.floor_qualification_evidence import (
        digest,
        portal_detail_recorded,
        require,
        validate,
        write,
    )

    require(args.portal_confirmed and args.portal_within_five_minutes and args.portal_view and args.portal_trace_id
            and portal_detail_recorded(args.portal_first_seen),
            "--finalize requires fresh --portal-confirmed, --portal-within-five-minutes, --portal-view, --portal-trace-id and --portal-first-seen.")
    portal = {"confirmed": args.portal_confirmed, "view": args.portal_view,
              "within_five_minutes": args.portal_within_five_minutes,
              "trace_id": args.portal_trace_id, "first_seen": args.portal_first_seen,
              "timing_basis": "Explicit human affirmation, detail quoted verbatim; not inferred from query or receipt time"}
    result = validate(args.finalize.resolve(), portal=portal)
    require(result["floor_pass"], "Recomputed five-case F1-F3 series did not pass F4.")
    if args.portal_screenshot:
        require(args.portal_screenshot.is_file(), "The optional screenshot file is missing.")
        portal["screenshot"] = {"path": str(args.portal_screenshot.resolve()),
                                "sha256": digest(args.portal_screenshot)}
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    for version in range(1, 100000):
        path = args.finalize / f"finalization-receipt_v{version}_{stamp}.json"
        try:
            write(path, {**result, "at": now(), "portal": portal, "G2": "UNVERIFIED; human backup clip separately required"})
            print(json.dumps({"receipt": str(path), "F4": "pass", "final_acceptance_awarded": False,
                              "backup_clip": "still human-owned, not verified here"}), flush=True)
            return 0
        except FileExistsError:
            continue
    raise RuntimeError("Finalization receipt version range exhausted.")


def execute(args) -> int:
    # tasks.py imports this module while building --help under python -I -S.
    # Only actual execution selects this worktree and loads runtime dependencies.
    sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
    from scripts.floor_observability import OfflinePreparationError
    from scripts.floor_qualification_evidence import EvidenceError, require

    try:
        require(args.offline_wait_seconds > 0 and args.reconnect_wait_seconds > 0,
                "Offline/reconnect waits must be positive.")
        require(args.variant == MODEL, "Only the frozen exact stage model is supported.")
        if args.finalize is not None:
            return finalize(args)
        require(not any((args.portal_confirmed, args.portal_within_five_minutes, args.portal_view, args.portal_trace_id,
                         args.portal_first_seen, args.portal_screenshot)),
                "Portal fields apply only to --finalize, never --run/check-only.")
        for key in ("sdk_root", "snapshot", "evidence_root", "network_target_file"):
            setattr(args, key, getattr(args, key).resolve())
        return asyncio.run(qualify(args))
    except KeyboardInterrupt:
        print("Cancelled; owned lifecycle cleanup completed or recorded. Evidence retained; no qualification.", file=sys.stderr)
        return 130
    except OfflinePreparationError as error:
        print(json.dumps({"phase": error.phase, "reason": error.reason, "error_type": error.error_type,
                          "http_status": error.http_status, "action": str(error)}), file=sys.stderr)
        return 2
    except Exception as error:  # noqa: BLE001 - logged stop boundary; never turn errors into passes.
        # No raw Azure/credential/transport messages are emitted at this boundary.
        message = str(error) if isinstance(error, EvidenceError) else "Stopped; preserve evidence. No retry or model fallback."
        print(json.dumps({"error_type": type(error).__name__, "reason": message}), file=sys.stderr)
        return 2


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--query-only":
        sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
        return query_only()
    parser = argparse.ArgumentParser(prog="qualify-floor", description=__doc__)
    add_arguments(parser)
    return execute(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
