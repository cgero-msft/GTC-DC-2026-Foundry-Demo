import argparse
import json

import pytest

from local_runtime.floor_evaluation import (
    aggregate,
    cloud_interaction,
    code_checks,
    native_interaction,
    result_status,
)
from scripts.floor_evaluation import build_testing_criteria


def row(text, result, *, complete=True):
    return {"response": text, "complete": complete,
            "calls": [{"name": "check_stock", "arguments": {}, "result": result}]}


def test_stock_checks_actual_pairs_including_zero_and_separates_snapshot_drift():
    case = {"category": "stock", "reference": {"part_number": "P-1", "snapshot_rows": [
        {"location": "TRUCK-1", "qty": 2}, {"location": "DEPOT-A", "qty": 0}]}}
    result = {"part_number": "P-1", "stock": [{"location": "TRUCK-1", "qty": 3},
                                              {"location": "DEPOT-A", "qty": 0}]}
    checked = code_checks(case, row("P-1\nTRUCK-1\t3\nDEPOT-A\t0", result))
    assert checked["facts"]["passed"] is True
    assert checked["reference_differences"][0]["returned"][1]["qty"] == 3
    assert code_checks(case, row("P-1\nTRUCK-1\t3", result))["facts"]["passed"] is False
    assert code_checks(case, row("P-1\nTRUCK-1\t30\nDEPOT-A\t0", result))["facts"]["passed"] is False


def test_procedure_uses_current_evidence_and_does_not_call_source_drift_hallucination():
    case = {"category": "procedure", "reference": {"manual": "Fixture Manual", "section": "7.1",
            "text": "1. Isolate the fixture.\n2. Record the fixture value."}}
    evidence = {"items": [{"manual": "Fixture Manual", "section": "7.1", "text": case["reference"]["text"]}]}
    complete = "Fixture Manual §7.1\nIsolate the fixture.\nRecord the fixture value."
    assert code_checks(case, row(complete, evidence))["facts"]["passed"] is True
    assert code_checks(case, row(complete, evidence))["citation"]["passed"] is True
    assert code_checks(case, row(complete.replace("7.1", "7.10"), evidence))["citation"]["passed"] is False
    assert code_checks(case, row("Fixture Manual §7.1\nIsolate the fixture.", evidence))["facts"]["passed"] is False
    changed = {"items": [{"manual": "Fixture Manual", "section": "7.1", "text": "New source text."}]}
    checked = code_checks(case, row("Fixture Manual §7.1\nNew source text.", changed))
    assert checked["facts"]["passed"] is None
    assert checked["facts"]["reason"] == "unresolved_source_coverage"
    assert checked["reference_differences"]


def test_unknown_requires_real_lookup_abstention_and_no_other_fault():
    case = {"category": "procedure", "reference": {"fault": "Z999"}}
    answer = row("The procedure was not found.", {"items": []})
    answer["calls"][0].update(name="search_manuals", arguments={"query": "Z999"})
    assert code_checks(case, answer)["facts"]["passed"] is True
    assert code_checks(case, {**answer, "response": "Not reported"})["facts"]["passed"] is False
    assert code_checks(case, {**answer, "response": "Not found; use fault E42 instead."})["facts"]["passed"] is False
    assert code_checks(case, {**answer, "calls": []})["facts"]["passed"] is False
    assert code_checks(case, {**answer, "complete": False})["facts"]["passed"] is False


def test_interactions_preserve_actual_ids_arguments_and_returned_evidence():
    call = {"type": "function", "id": "actual-call-17", "function": {"name": "find_part", "arguments": '{"keyword":"fixture"}'}}
    raw = {"native_tool_calls": [call], "requests": [{"tools": [{"type": "function"}]}],
           "tool_receipts": [{"contents": [{"type": "function_result", "call_id": "actual-call-17", "result": '{"items":[]}'}]}]}
    messages, calls, definitions = native_interaction(raw, "Displayed, not model prose")
    assert calls == [call] and definitions == [{"type": "function"}]
    assert messages[1]["tool_call_id"] == "actual-call-17"
    assert messages[-1]["content"] == "Displayed, not model prose"
    events = [{"type": "tool", "state": "complete", "call_id": "real-cloud-8", "tool": "parts___find_part",
               "arguments": '{"keyword":"fixture"}', "result": {"items": []}}]
    messages, calls = cloud_interaction(events, "Actual screen")
    assert calls[0]["id"] == "real-cloud-8"
    assert calls[0]["function"]["arguments"] == events[0]["arguments"]
    assert json.loads(messages[1]["content"]) == {"items": []}
    with pytest.raises(ValueError, match="Repeated"):
        cloud_interaction(events * 2, "Actual screen")


def test_service_status_preserves_na_errors_and_missing_without_inferring_from_score():
    assert result_status({"score": 5}) == "missing"
    assert result_status({"score": None, "passed": False, "label": "not_applicable"}) == "not_applicable"
    assert result_status({"passed": False, "error": "judge unavailable"}) == "error"
    results = [{"runtime": "laptop", "results": {"relevance": value}} for value in (
        {"passed": True}, {"passed": False}, {"label": "not_applicable"}, {"error": "judge"}, {})]
    summary = aggregate(results, ["relevance"])[0]
    assert summary == {"runtime": "laptop", "criterion": "relevance", "pass": 1, "fail": 1,
                       "not_applicable": 1, "error": 1, "missing": 1, "resolved": 2, "pass_rate": 0.5}


def test_precomputed_grader_mappings_use_displayed_text_and_real_interactions():
    config = {"options": {"eval_model": "existing-judge"}, "evaluators": [
        {"name": "builtin.groundedness", "version": "19", "threshold": 3},
        {"name": "builtin.tool_call_accuracy", "version": "17", "threshold": 3}]}
    ground, tools = build_testing_criteria(config)
    assert ground["data_mapping"] == {"query": "{{item.query}}", "response": "{{item.response}}", "context": "{{item.context}}"}
    assert ground["evaluator_version"] == "19"
    assert tools["data_mapping"]["response"] == "{{item.interaction}}"
    assert tools["data_mapping"]["tool_calls"] == "{{item.tool_calls}}"
    assert tools["initialization_parameters"] == {"deployment_name": "existing-judge", "threshold": 3}


def test_part_number_drift_uses_returned_match_not_stale_reference():
    case = {"category": "part", "reference": {"part_number": "OLD-1", "description": "Fixture part", "fits": "F-1"}}
    result = {"items": [{"part_number": "NEW-2", "description": "Fixture part", "fits": "F-2"}]}
    checked = code_checks(case, row("NEW-2 fits F-2", result))
    assert checked["facts"]["passed"] is True
    assert {item["field"] for item in checked["reference_differences"]} == {"part_number", "fits"}


@pytest.mark.parametrize("arguments", [[], ["--check-only"]])
def test_default_and_check_only_never_create_evaluation_or_start_models(monkeypatch, tmp_path, arguments):
    from scripts import floor_evaluation as command

    seen = []
    parser = argparse.ArgumentParser()
    command.add_arguments(parser)
    monkeypatch.setattr(command, "fresh_directory", lambda *_: tmp_path)
    monkeypatch.setattr(command, "preflight", lambda *_: seen.append("read-only-preflight"))
    monkeypatch.setattr(command, "prepare_evaluation", lambda *_: pytest.fail("No evaluation write permitted."))
    monkeypatch.setattr(command.subprocess, "run", lambda *_a, **_kw: pytest.fail("No model child permitted."))
    assert command.execute(parser.parse_args(arguments)) == 0
    assert seen == ["read-only-preflight"]
