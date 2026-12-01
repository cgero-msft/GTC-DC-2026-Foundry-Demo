"""Approved, separately versioned rescore of the same captured answers."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from copy import deepcopy
from pathlib import Path

from local_runtime.floor_evaluation import code_checks
from scripts import floor_evaluation as base
from scripts.floor_evaluation_transport import canonical_row, prepare_evaluation


def revised_checks(case, row):
    result = code_checks(case, row)
    if case["category"] != "procedure" or "manual" in case["reference"]:
        return result
    facts = result["facts"]
    explicit = bool(re.search(
        r"\bno\s+matching\s+manual\s+(?:sections|procedures|results)\s+(?:were\s+)?(?:returned|found)\b",
        row["response"], re.IGNORECASE))
    if (row["complete"] and facts.get("real_lookup") is True and
            facts.get("substituted") is False and explicit):
        result["facts"] = {**facts, "passed": True, "explicit_not_found": True,
                           "reason": "Approved checker v2 recognizes explicit no-matching-manual wording; lookup and non-substitution guards unchanged."}
    return result


def revised_row(original, case):
    row = canonical_row(original)
    observed = {call["id"] for call in original["tool_calls"]}
    for before, after in zip(original["interaction"], row["interaction"], strict=True):
        if before["role"] != "tool":
            continue
        identity = before["tool_call_id"]
        if identity not in observed or not identity:
            raise ValueError("Tool result lacks its actual observed call identity.")
        after["tool_call_id"] = identity
        for content in after["content"]:
            if content.get("tool_call_id") != identity:
                raise ValueError("Outer/content tool-result identities disagree.")
    row["baseline_code_checks"] = deepcopy(original["code_checks"])
    row["code_checks"] = revised_checks(case, original)
    row["code_check_version"] = 2
    return row


def prepare(source, evidence_root):
    prepared = base.read(source / "preflight.json")
    base.verify_pins(prepared)
    _config, cases, _definitions = base.configuration(Path(prepared["snapshot"]))
    receipt = base.read(source / "capture-complete.json")
    if base.digest(source / "captured-dataset.json") != receipt["dataset_sha256"]:
        raise ValueError("Original captured answers changed; no revision permitted.")
    original = base.read(source / "captured-dataset.json")
    by_id = {case["id"]: case for case in cases}
    expected = {(runtime, case["id"]) for runtime in ("laptop", "cloud") for case in cases}
    if len(original) != 30 or {(row["runtime"], row["case_id"]) for row in original} != expected:
        raise ValueError("Exactly the original 30 unique runtime/case pairs are required.")
    revised = [revised_row(row, by_id[row["case_id"]]) for row in original]
    identity_fields = ("id", "runtime", "case_id", "query", "response", "context", "calls",
                       "citations", "latency_seconds", "model", "model_source", "complete")
    if any(any(old[key] != new[key] for key in identity_fields)
           for old, new in zip(original, revised, strict=True)):
        raise ValueError("Revision changed a captured answer or source fact.")
    target = base.fresh_directory(evidence_root, "evaluation-revision")
    approval = {"at": base.now(), "user_response": {
        "next_action": "Correct evaluator format and re-score the same captured answers", "correct_check": True},
        "scope": "New separately versioned attempt. Original baseline/answers/scores/check v1 remain immutable.",
        "source_capture_directory": str(source), "source_dataset_sha256": receipt["dataset_sha256"],
        "grader_rules_changed": False, "judge_or_deployment_changed": False,
        "wire_change": "Retain the same actual call ID at both the outer tool-message and tool-result-content levels.",
        "approved_check_change": "Check v2 additionally recognizes explicit no-matching-manual-sections/procedures/results wording; real lookup, non-substitution and completeness guards unchanged.",
        "execution": "All 15 rows per runtime regraded, not only failures. Laptop and cloud runs serialized with a 60-second cooldown. No quota/resource/role/identity changes; no agent inference.",
        "before_scoring_expectations": "Original frozen predictions retained. No score target altered after baseline. Correlation execution errors should resolve; grader variability/remaining rate limits remain possible.",
        "revision_source_sha256": base.digest(Path(__file__))}
    updated = {**prepared, "approved_revision": approval,
               "source_pins": {**prepared["source_pins"], str(Path(__file__).relative_to(base.ROOT)): base.digest(Path(__file__))}}
    base.write(target / "approval-and-protocol.json", approval)
    base.write(target / "preflight.json", updated)
    base.write(target / "captured-dataset.json", revised)
    base.write(target / "capture-complete.json", {**receipt,
        "dataset_sha256": base.digest(target / "captured-dataset.json"), "approved_revision": approval})
    changes = [{"id": old["id"], "baseline": old["code_checks"], "revision": new["code_checks"]}
               for old, new in zip(original, revised, strict=True) if old["code_checks"] != new["code_checks"]]
    base.write(target / "check-v2-differences.json", changes)
    base.write(target / "review-notes.json", [
        {"finding": "This is the explicitly approved revision, not a replacement of the original scored baseline. Same 30 captured answers and real calls; all original results remain preserved."},
        {"finding": "Checker v2 recognizes explicit no-matching-manual wording. Baseline code-check outcomes remain in every row; only approved unknown-fault recognition changes.", "proposal": "Compare check-v2-differences.json and the original baseline rather than silently adjusting old counts."},
        {"finding": "Runtime grading is sequential with a one-minute cooldown. This reduces simultaneous judge demand but does not guarantee no deployment-level throttling; any remaining errors stay visible."}])
    print(json.dumps({"state": "approved_revision_prepared", "directory": str(target),
                      "same_captured_answers": 30, "code_check_changes": len(changes),
                      "source_dataset_sha256": receipt["dataset_sha256"]}), flush=True)
    return target


def run_serial(directory, wait_seconds):
    prepared = base.read(directory / "preflight.json")
    receipt = base.read(directory / "capture-complete.json")
    if base.digest(directory / "captured-dataset.json") != receipt["dataset_sha256"]:
        raise ValueError("Revision dataset changed after preparation.")
    if all((directory / f"{runtime}-{kind}.json").exists()
           for runtime in ("laptop", "cloud") for kind in ("run-terminal", "output-items")):
        from scripts.floor_evaluation_report import report

        return report(directory)
    base.verify_pins(prepared)
    group = prepare_evaluation(directory)
    rows = base.read(directory / "captured-dataset.json")
    fields = base.item_fields()
    credential, project = base.project_client(prepared["project_endpoint"])
    with credential, project, project.get_openai_client(max_retries=0, timeout=60) as client:
        for runtime in ("laptop", "cloud"):
            created = directory / f"{runtime}-run-created.json"
            terminal = directory / f"{runtime}-run-terminal.json"
            if terminal.exists() and (directory / f"{runtime}-output-items.json").exists():
                continue
            if created.exists():
                run = base.read(created)
            else:
                if runtime == "cloud":
                    base.append(directory / "evaluation-status.jsonl", {"at": base.now(), "state": "judge_cooldown", "seconds": 60})
                    time.sleep(60)
                intent = directory / f"{runtime}-run-intent.json"
                if intent.exists():
                    raise RuntimeError("Run creation outcome is ambiguous; no duplicate submitted.")
                base.write(intent, {"at": base.now(), "runtime": runtime, "eval_id": group["id"]})
                content = [{"item": {key: row[key] for key in fields}} for row in rows if row["runtime"] == runtime]
                run = client.evals.runs.create(group["id"], name=runtime + " frozen15 approved revision",
                    data_source={"type": "jsonl", "source": {"type": "file_content", "content": content}},
                    metadata={"runtime": runtime, "cohort": directory.name, "revision": "approved-v2"}).model_dump(mode="json", warnings=False)
                base.write(created, run)
                print(json.dumps({"state": "evaluation_submitted", "runtime": runtime,
                                  "eval_id": group["id"], "run_id": run["id"], "serial": True}), flush=True)
            until, previous = time.monotonic() + wait_seconds, None
            while True:
                if run["status"] != previous:
                    base.append(directory / "evaluation-status.jsonl", {"at": base.now(), "runtime": runtime,
                                                                       "status": run["status"], "run_id": run["id"]})
                    print(json.dumps({"runtime": runtime, "status": run["status"]}), flush=True)
                    previous = run["status"]
                if run["status"] in {"completed", "failed", "canceled", "cancelled"}:
                    break
                if time.monotonic() > until:
                    raise TimeoutError("Remote evaluation still running; resume this revision directory without resubmitting.")
                time.sleep(15)
                run = client.evals.runs.retrieve(run["id"], eval_id=group["id"]).model_dump(mode="json", warnings=False)
            if not terminal.exists():
                base.write(terminal, run)
            items = [item.model_dump(mode="json", warnings=False) for item in
                     client.evals.runs.output_items.list(run["id"], eval_id=group["id"], limit=100)]
            output = directory / f"{runtime}-output-items.json"
            if not output.exists():
                base.write(output, items)
    from scripts.floor_evaluation_report import report

    return report(directory)


def add_arguments(parser: argparse.ArgumentParser):
    parser.add_argument("--source", type=Path, help="Original immutable capture cohort, not a rendered report.")
    parser.add_argument("--evidence-root", type=Path, default=base.PROJECT / "stage8" / "evaluations")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--run", action="store_true", help="Prepare approved v2 from the same captured answers and regrade serially.")
    modes.add_argument("--check-only", action="store_true", help="Verify original source/check pins without creating remote work (default).")
    modes.add_argument("--resume", type=Path)
    parser.add_argument("--wait-seconds", type=int, default=1800, help="Bounded wait per runtime.")


def execute(args):
    directory = args.resume
    try:
        if directory is None:
            if args.source is None:
                raise ValueError("--source is required for an approved new revision.")
            prepared = base.read(args.source / "preflight.json")
            base.verify_pins(prepared)
            if not args.run:
                print(json.dumps({"state": "revision_check_only", "remote_work_created": False,
                                  "source": str(args.source)}))
                return 0
            directory = prepare(args.source, args.evidence_root)
        run_serial(directory, args.wait_seconds)
        return 0
    except Exception as error:  # noqa: BLE001 - command boundary never prints credential-bearing provider bodies.
        diagnostic = {"at": base.now(), "error_type": type(error).__name__,
                      "http_status": getattr(error, "status_code", None)}
        if isinstance(error, (RuntimeError, ValueError, TimeoutError)):
            diagnostic["detail"] = str(error)
        if directory is not None:
            base.append(directory / "revision-errors.jsonl", diagnostic)
        print(json.dumps({"state": "incomplete", "directory": str(directory), **diagnostic}), file=sys.stderr, flush=True)
        return 1
