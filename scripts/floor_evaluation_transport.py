"""Documented service-required field mapping; never change captured answers/checks."""

from __future__ import annotations

import json
import shutil
from copy import deepcopy

from scripts import floor_evaluation as base


def criteria(config):
    selected = base.build_testing_criteria(config)
    ground = next(item for item in selected if item["evaluator_name"] == "builtin.groundedness")
    ground["data_mapping"]["tool_definitions"] = "{{item.tool_definitions}}"
    return selected


def known_validation_failure(directory):
    for runtime in ("laptop", "cloud"):
        path = directory / f"{runtime}-run-terminal.json"
        if not path.exists():
            return False
        run = base.read(path)
        details = (run.get("error") or {}).get("details", [])
        if (run["status"] != "failed" or run.get("result_counts", {}).get("total") != 0 or
                len(details) != 1 or details[0].get("code") != "MissingRequiredDataMapping" or
                "tool_definitions" not in details[0].get("message", "") or
                details[0].get("target") != "evaluation.testing_criteria[3].data_mapping"):
            return False
    return True


def prepare_evaluation(directory):
    prepared = base.read(directory / "preflight.json")
    base.verify_pins(prepared)
    if (directory / "eval-created.json").exists():
        return base.read(directory / "eval-created.json")
    intent = directory / "eval-create-intent.json"
    if intent.exists():
        raise RuntimeError("Evaluation create outcome is ambiguous; no duplicate created.")
    requested = criteria(prepared["contract"])
    base.write(directory / "transport-criteria.json", {"at": base.now(), "version": 2,
        "reason": "Foundry requires mapping every supported supplied input field, including optional groundedness.tool_definitions.",
        "testing_criteria": requested, "grading_rules_changed": False})
    base.write(intent, {"at": base.now(), "cohort": directory.name, "transport_mapping_version": 2})
    credential, project = base.project_client(prepared["project_endpoint"])
    with credential, project, project.get_openai_client(max_retries=0, timeout=60) as client:
        fields = base.item_fields()
        group = client.evals.create(name=prepared["contract"]["name"] + " " + directory.name,
            data_source_config={"type": "custom", "item_schema": {"type": "object", "properties": fields,
                                "required": list(fields)}, "include_sample_schema": False},
            testing_criteria=requested, metadata={"cohort": directory.name,
                "questions_sha256": prepared["questions_sha256"], "transport_mapping_version": "2"}).model_dump(mode="json", warnings=False)
    base.write(directory / "eval-created.json", group)
    print(json.dumps({"state": "evaluation_definition_created", "eval_id": group["id"],
                      "transport_mapping_version": 2, "scored_runs": 0}), flush=True)
    return group


def amend_failed_submission(directory, timeout_seconds):
    reference = directory / "transport-amendment-reference.json"
    if reference.exists():
        from pathlib import Path

        target = Path(base.read(reference)["directory"])
    else:
        if not known_validation_failure(directory):
            raise RuntimeError("Not the known zero-row field-mapping rejection; no automatic resubmission.")
        prepared = base.read(directory / "preflight.json")
        base.verify_pins(prepared)
        receipt = base.read(directory / "capture-complete.json")
        if base.digest(directory / "captured-dataset.json") != receipt["dataset_sha256"]:
            raise ValueError("Captured data changed; no resubmission.")
        target = base.fresh_directory(base.PROJECT / "stage8" / "evaluations", "evaluation-transport")
        amendment = {"at": base.now(), "source_capture_directory": str(directory),
            "failed_evaluation_id": base.read(directory / "eval-created.json")["id"],
            "failed_run_ids": {runtime: base.read(directory / f"{runtime}-run-terminal.json")["id"]
                               for runtime in ("laptop", "cloud")},
            "failed_runs_scored_rows": 0, "dataset_sha256": receipt["dataset_sha256"],
            "change": "Only add groundedness.data_mapping.tool_definitions={{item.tool_definitions}}, as the service explicitly requires. Same 30 captured rows, grader versions, thresholds, judge, questions, predictions and local code checks. No new model answer or score-driven change.",
            "original_criteria": base.build_testing_criteria(prepared["contract"]),
            "submitted_criteria": criteria(prepared["contract"])}
        base.write(target / "protocol-amendment.json", amendment)
        prepared = {**prepared, "transport_amendment": amendment}
        base.write(target / "preflight.json", prepared)
        for filename in ("captured-dataset.json", "capture-complete.json"):
            shutil.copyfile(directory / filename, target / filename)
        base.write(reference, {"at": base.now(), "directory": str(target), "dataset_sha256": receipt["dataset_sha256"]})
    prepare_evaluation(target)
    return submit_captured(target, timeout_seconds)


def canonical_call(call):
    arguments = call["function"]["arguments"]
    return {"type": "tool_call", "tool_call_id": call["id"], "name": call["function"]["name"],
            "arguments": json.loads(arguments) if isinstance(arguments, str) else deepcopy(arguments)}


def canonical_row(original):
    row = deepcopy(original)
    row["tool_definitions"] = [deepcopy(tool["function"]) for tool in original["tool_definitions"]]
    row["tool_calls"] = [canonical_call(call) for call in original["tool_calls"]]
    messages = []
    for message in original["interaction"]:
        if message.get("tool_calls"):
            content = [canonical_call(call) for call in message["tool_calls"]]
        elif message["role"] == "tool":
            content = [{"type": "tool_result", "tool_call_id": message["tool_call_id"],
                        "tool_result": message["content"]}]
        else:
            content = [{"type": "text", "text": message["content"]}]
        messages.append({"role": message["role"], "content": content})
    row["interaction"] = messages
    return row


def submit_captured(directory, timeout_seconds):
    reference = directory / "canonical-submission-reference.json"
    if reference.exists():
        from pathlib import Path

        target = Path(base.read(reference)["directory"])
    else:
        for runtime in ("laptop", "cloud"):
            path = directory / f"{runtime}-output-items.json"
            if path.exists():
                results = [result for item in base.read(path) for result in item["results"]]
                if not results or any(result.get("passed") is not None or result.get("score") is not None or
                    "missing a 'name' field" not in result.get("sample", {}).get("error", {}).get("message", "")
                    for result in results):
                    raise RuntimeError("Not the known unscored tool-schema rejection; no format resubmission after scores.")
        prepared = base.read(directory / "preflight.json")
        base.verify_pins(prepared)
        receipt = base.read(directory / "capture-complete.json")
        if base.digest(directory / "captured-dataset.json") != receipt["dataset_sha256"]:
            raise ValueError("Original captured dataset changed.")
        original = base.read(directory / "captured-dataset.json")
        canonical = [canonical_row(row) for row in original]
        target = base.fresh_directory(base.PROJECT / "stage8" / "evaluations", "evaluation-canonical")
        amendment = {"at": base.now(), "source_directory": str(directory),
            "original_capture_sha256": receipt["dataset_sha256"],
            "change": "Only lossless wire normalization: unwrap function definitions; represent the same actual call IDs, names, parsed arguments, results and displayed text in the documented Foundry tool_call/tool_result/content format. All original fields and raw captures retained at source. No question, answer, facts/citation check, judge, threshold or grader version changed.",
            "documentation": "https://learn.microsoft.com/azure/foundry-classic/how-to/develop/agent-evaluate-sdk#-evaluate-other-agents"}
        base.write(target / "canonical-format-amendment.json", amendment)
        base.write(target / "preflight.json", {**prepared, "wire_format_amendment": amendment})
        base.write(target / "captured-dataset.json", canonical)
        base.write(target / "capture-complete.json", {**receipt,
            "dataset_sha256": base.digest(target / "captured-dataset.json"), "wire_format_amendment": amendment})
        shutil.copyfile(directory / "eval-created.json", target / "eval-created.json")
        base.write(reference, {"at": base.now(), "directory": str(target)})
    base.remote_results(target, timeout_seconds)
    from scripts.floor_evaluation_report import report

    return report(target)
