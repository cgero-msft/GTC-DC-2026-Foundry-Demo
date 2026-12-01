"""One-command cold floor rehearsals, with unproven network/portal gates explicit."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path


async def rehearse(*, sdk_root: Path, snapshot: Path, evidence: Path, runs: int = 5,
                   variant: str = "qwen2.5-7b-instruct-generic-gpu:4", telemetry=None,
                   ingestion_host: str | None = None) -> dict:
    from field_agent.floor_agent import run_floor
    from local_runtime.floor_acceptance import evaluate_floor_series, evaluate_floor_turn
    from local_runtime.floor_network import read_floor_network
    from scripts.floor_proof import OwnedServer
    from scripts.local_rehearsal import COLD

    evidence.mkdir(parents=True, exist_ok=False)
    hypothesis = {
        "hypothesis": "A catalog model with question-aware tool evidence answers the complete floor question.",
        "prediction": "Five cold runs pass separate F2a/F2b with each full answer under 20 seconds.",
        "if_true": "Retain mechanics evidence; F1/F3/F4 still need their own real network/portal proof.",
        "if_false": "Record five content trials; a startup/provider/safety failure stops this rung immediately. No vendor debugging.",
        "telemetry": "Enabled explicitly; delivery still requires verification." if telemetry is not None
        else "Disabled; delivery is not claimed or retried by this run.",
    }
    (evidence / "hypothesis.json").write_text(json.dumps(hypothesis, indent=2), encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    sources = [root.joinpath(*parts) for parts in (
        ("src", "field_agent", "floor_agent.py"), ("src", "local_runtime", "floor_relevance.py"),
        ("src", "local_runtime", "floor_acceptance.py"), ("src", "local_runtime", "floor_network.py"),
        ("scripts", "floor_sdk_server.py"), ("scripts", "floor_proof.py"), ("scripts", "rehearse_floor.py"),
    )] + [snapshot / name for name in ("field.db", "manuals.db", "snapshot.json")]
    hashes = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources}
    (evidence / "source-hashes.json").write_text(json.dumps(hashes, indent=2), encoding="utf-8")
    turns, failures = [], {}
    for index in range(1, runs + 1):
        (evidence / f"hypothesis-run-{index}.json").write_text(
            json.dumps({**hypothesis, "run": index}, indent=2), encoding="utf-8",
        )
        directory = evidence / f"run-{index}"
        directory.mkdir()
        server = OwnedServer(sdk_root, directory, variant)
        row = {"index": index, "model": variant}
        ready = None
        try:
            before = await asyncio.to_thread(read_floor_network, ingestion_host)
            ready = await asyncio.to_thread(server.start)
            context = telemetry.turn(
                f"floor-{index}", offline=(before.get("state") == "OFFLINE")
                if before.get("verified") is True else None,
                beat="0", model_name=ready["model"]["id"],
            ) if telemetry is not None else nullcontext()
            with context:
                result = await run_floor(base_url=ready["endpoint"] + "/v1", model=ready["model"]["id"],
                                         snapshot=snapshot, question=COLD)
            after = await asyncio.to_thread(read_floor_network, ingestion_host)
            with (directory / "turn-private.json").open("x", encoding="utf-8") as stream:
                json.dump(result, stream, indent=2, default=str)
            row.update(evaluate_floor_turn(
                result, cold_started=True, adapters_before=before, adapters_after=after,
                snapshot=snapshot,
                trace_proof={"reason": "No bound reconnect/portal proof supplied; delivery is not inferred."},
            ))
            row.update(total_seconds=result["total_seconds"],
                       load_seconds=ready["load_seconds"],
                       first_tool_seconds=next((event["seconds"] for event in result.get("events", [])
                                                if event.get("event") == "tool_start"), None),
                       real_tools=[call["name"] for call in result.get("calls", [])],
                       network_before=before, network_after=after)
            if telemetry is not None:
                from azure.core.exceptions import AzureError

                from field_agent.clients import ConfigurationError

                try:
                    row["flush_confirmed"] = await telemetry.force_flush()
                    row["telemetry"] = telemetry.status
                except (AzureError, ConfigurationError, OSError) as error:
                    row["telemetry_error_type"] = type(error).__name__
            if not row["mechanics_pass"]:
                error = result.get("error")
                reason = error.get("type", "mechanics_not_met") if isinstance(error, dict) else "mechanics_not_met"
                failures[reason] = failures.get(reason, 0) + 1
        except (RuntimeError, OSError) as error:
            reason = type(error).__name__
            failures[reason] = failures.get(reason, 0) + 1
            row.update({"pass": False, "mechanics_pass": False, "error_type": reason,
                        "error": str(error), "startup_failed": ready is None})
        finally:
            row["cleanup"] = await asyncio.to_thread(server.close)
        turns.append(row)
        (directory / "gates.json").write_text(json.dumps(row, indent=2, default=str), encoding="utf-8")
        print(json.dumps({"run": index, "mechanics_pass": row.get("mechanics_pass"),
                          "gates": row.get("gates"), "error_type": row.get("error_type")}), flush=True)
        if row.get("startup_failed") or row["cleanup"].get("safety_stop"):
            break
    summary = {"model": variant, "turns": turns, **evaluate_floor_series(turns),
               "telemetry_delivery_parked": telemetry is None, "final_acceptance_awarded": False,
               "failure_counts": failures}
    summary["stage_candidate"] = len(turns) == 5 and all(
        turn.get("mechanics_pass") is True
        and all(turn.get("gates", {}).get(key, {}).get("status") == "pass" for key in ("F2a", "F2b"))
        and type(turn.get("total_seconds")) in (int, float) and turn["total_seconds"] < 20
        and turn["cleanup"].get("endpoint_closed") is True
        and not turn["cleanup"].get("safety_stop")
        and all(process["exited"] for process in turn["cleanup"].get("owned_processes", []))
        for turn in turns
    )
    summary["source_unchanged"] = all(hashlib.sha256(path.read_bytes()).hexdigest() == hashes[str(path)]
                                      for path in sources)
    summary["stage_candidate"] = summary["stage_candidate"] and summary["source_unchanged"]
    if telemetry is not None:
        summary["telemetry_span_ledger"] = str(telemetry.ledger.path)
        summary["telemetry_cache"] = str(telemetry.ledger.storage_directory)
    with (evidence / "summary.json").open("x", encoding="utf-8") as stream:
        json.dump(summary, stream, indent=2, default=str)
    return summary


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--sdk-root", required=True, type=Path)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--evidence-root", required=True, type=Path)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--variant", default="qwen2.5-7b-instruct-generic-gpu:4",
                        help="Exact catalog variant; defaults to the V33 qualified floor candidate.")
    parser.add_argument("--mechanics-only", action="store_true",
                        help="Exit code checks mechanics/F2 only; F1/F3/F4 remain independently reported.")
    parser.add_argument("--enable-telemetry", action="store_true",
                        help="Opt into authorized synthetic-data tracing; do not retry known ingestion403.")
    parser.add_argument("--project-env-file", type=Path)
    parser.add_argument("--network-target-file", type=Path)


def execute(args) -> int:
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / "src"), str(root)]
    if args.runs < 1:
        raise ValueError("--runs must be positive")
    name = "contoso-field-agent_floor-rehearsal_v1_" + datetime.now().strftime("%Y%m%d_%H%M%S")
    evidence = args.evidence_root / name

    async def run():
        from azure.core.exceptions import AzureError

        from scripts.floor_observability import FloorObservationError, load_probe_host

        try:
            ingestion_host = load_probe_host(getattr(args, "network_target_file", None), args.project_env_file)
        except (AzureError, FloorObservationError, OSError, ValueError):
            ingestion_host = None
        telemetry = None
        startup_error = None
        if args.enable_telemetry:
            from field_agent.clients import ConfigurationError
            from local_runtime.telemetry import configure_local_telemetry
            from local_runtime.telemetry_storage import (
                prepare_telemetry_storage,
                write_telemetry_location,
            )
            from scripts.floor_observability import (
                connection_string_in_memory,
            )

            trace_directory = evidence.with_name(evidence.name + "-traces")
            trace_directory.mkdir(parents=True, exist_ok=False)
            storage = prepare_telemetry_storage(root.parent)
            write_telemetry_location(trace_directory, storage)
            os.environ.update(LOCAL_TELEMETRY_ENABLED="1", TELEMETRY_DIR=storage["cache_directory"],
                              LOCAL_TELEMETRY_LEDGER=str(trace_directory / "span-ledger.jsonl"))
            try:
                telemetry = configure_local_telemetry(
                    connection_string=connection_string_in_memory(args.project_env_file),
                )
            except (AzureError, ConfigurationError, FloorObservationError, OSError) as error:
                startup_error = {"error_type": type(error).__name__,
                                 "http_status": getattr(error, "status_code", None)}
                trace_directory.mkdir(parents=True, exist_ok=True)
                with (trace_directory / "startup-error.json").open("x", encoding="utf-8") as stream:
                    json.dump(startup_error, stream)
                print(json.dumps({"telemetry_parked": startup_error}), flush=True)
        try:
            result = await rehearse(sdk_root=args.sdk_root, snapshot=args.snapshot,
                                    evidence=evidence, runs=args.runs, telemetry=telemetry,
                                    ingestion_host=ingestion_host,
                                    variant=getattr(args, "variant", "qwen2.5-7b-instruct-generic-gpu:4"))
            if startup_error:
                result["telemetry_startup_error"] = startup_error
            return result
        finally:
            if telemetry is not None:
                await telemetry.aclose()

    result = asyncio.run(run())
    print(json.dumps({key: value for key, value in result.items() if key != "turns"}), flush=True)
    if args.mechanics_only:
        return 0 if result["runs"] == args.runs == result["mechanics_passed"] == result["F2_passed"] else 1
    return 0 if result["floor_pass"] else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="rehearse-floor", description=__doc__)
    add_arguments(parser)
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be positive")
    return execute(args)


if __name__ == "__main__":
    raise SystemExit(main())
