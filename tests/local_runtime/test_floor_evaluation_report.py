import json

import pytest

from scripts.floor_evaluation_report import (
    aggregate_agreement,
    bound_portal_confirmation,
    evaluation_state,
    joined_rows,
    render,
)


def test_output_join_retains_missing_case_and_service_na_without_guessing_from_score():
    captured = [{"id": "laptop:one", "runtime": "laptop", "query": "Question", "response": "Screen"},
                {"id": "cloud:one", "runtime": "cloud", "query": "Question", "response": "Other"}]
    outputs = {"laptop": [{"id": "remote-1", "status": "pass", "datasource_item": captured[0],
                           "results": [{"name": "relevance", "score": 5, "label": "not_applicable", "passed": False}]}],
               "cloud": []}
    rows, summary = joined_rows(captured, outputs, ["relevance"])
    assert len(rows) == 2
    assert summary[0]["not_applicable"] == 1 and summary[0]["pass_rate"] is None
    assert summary[1]["missing"] == 1
    with pytest.raises(ValueError, match="duplicate"):
        joined_rows(captured, {"laptop": outputs["laptop"] * 2}, ["relevance"])
    bad = {"laptop": [{**outputs["laptop"][0], "datasource_item": {**captured[0], "response": "Not captured"}}]}
    with pytest.raises(ValueError, match="differs"):
        joined_rows(captured, bad, ["relevance"])


def test_aggregate_mismatch_is_reported_instead_of_local_scores_being_overridden():
    summary = [{"runtime": "laptop", "criterion": "relevance", "pass": 2, "fail": 1}]
    terminal = {"laptop": {"per_testing_criteria_results": [{"name": "relevance", "passed": 3, "failed": 0}]}}
    assert len(aggregate_agreement(summary, terminal)) == 2


def test_report_escapes_actual_answers_and_exposes_unresolved_denominators():
    prepared = {"contract": {"options": {"eval_model": "existing-judge"},
                            "evaluators": [{"name": "builtin.relevance", "version": "15"}]}}
    summary = [{"runtime": runtime, "criterion": "relevance", "pass": 0, "fail": 0,
                "resolved": 0, "pass_rate": None, "not_applicable": 1, "error": 0, "missing": 0}
               for runtime in ("laptop", "cloud")]
    rows = [{"runtime": runtime, "case_id": "one", "latency_seconds": 1, "query": "<script>query</script>",
             "response": "<img src=x onerror=alert(1)>", "results": {},
             "code_checks": {"facts": {"passed": None}, "citation": {"passed": None}}}
            for runtime in ("laptop", "cloud")]
    html = render(summary, rows, prepared, {}, [], [], [{"finding": "<script>review-note</script>"}])
    assert "<script>" not in html and "<img src=x" not in html
    assert "&lt;img" in html and "0/0 (not verified)" in html
    assert "1 N/A" in html and "Independent local code checks" in html


def test_failed_job_with_no_output_cannot_look_ready_for_portal_confirmation():
    summary = [{"error": 0, "missing": 15}]
    assert evaluation_state({"laptop": {"status": "failed"}}, summary, []) == "evaluation_failed"
    assert evaluation_state({"laptop": {"status": "completed"}}, summary, []) == "evaluation_incomplete"


def test_service_row_index_and_nested_errors_are_joined_without_inventing_scores():
    captured = [{"id": "laptop:one", "runtime": "laptop", "query": "Question", "response": "Actual screen"}]
    outputs = {"laptop": [{"id": "remote-1", "status": "error", "datasource_item_id": 0,
        "datasource_item": {"input": {}, "conversation_id": "row-0"}, "results": [
            {"name": "relevance", "passed": None, "score": None, "status": "error",
             "sample": {"error": {"code": "INVALID VALUE"}}}]}]}
    rows, summary = joined_rows(captured, outputs, ["relevance"])
    assert rows[0]["source_join"] == "service_datasource_item_id"
    assert rows[0]["results"]["relevance"]["score"] is None
    assert summary[0]["error"] == 1 and summary[0]["missing"] == 0
    assert not aggregate_agreement(summary, {"laptop": {"per_testing_criteria_results": [
        {"testing_criteria": "relevance", "passed": 0, "failed": 0, "errored": 1, "skipped": 0}]}})


def test_human_confirmation_must_match_exact_current_evaluation_and_both_runs(tmp_path):
    path = tmp_path / "human-portal-confirmation.json"
    ids = {"laptop": "local-run", "cloud": "cloud-run"}
    assert bound_portal_confirmation(path, "current-eval", ids) is None
    receipt = {"confirmed": True, "evaluation_id": "current-eval", "run_ids": ids}
    path.write_text(json.dumps(receipt), "utf-8")
    assert bound_portal_confirmation(path, "current-eval", ids) == receipt
    with pytest.raises(ValueError, match="exact evaluation/run IDs"):
        bound_portal_confirmation(path, "old-eval", ids)
    receipt["confirmed"] = False
    path.write_text(json.dumps(receipt), "utf-8")
    with pytest.raises(ValueError, match="exact evaluation/run IDs"):
        bound_portal_confirmation(path, "current-eval", ids)
