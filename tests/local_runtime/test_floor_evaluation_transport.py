import json

from scripts.floor_evaluation import build_testing_criteria
from scripts.floor_evaluation_transport import canonical_row, criteria, known_validation_failure


def test_service_required_mapping_is_the_only_amendment_to_frozen_criteria():
    config = {"options": {"eval_model": "existing-judge"}, "evaluators": [
        {"name": "builtin.tool_call_accuracy", "version": "17", "threshold": 3},
        {"name": "builtin.task_adherence", "version": "19"},
        {"name": "builtin.relevance", "version": "15", "threshold": 3},
        {"name": "builtin.groundedness", "version": "19", "threshold": 3}]}
    original = build_testing_criteria(config)
    amended = criteria(config)
    assert amended[3]["data_mapping"].pop("tool_definitions") == "{{item.tool_definitions}}"
    assert amended == original


def test_no_automatic_amendment_after_scoring_or_access_denial(tmp_path):
    run = {"status": "failed", "result_counts": {"total": 0}, "error": {"details": [{
        "code": "MissingRequiredDataMapping", "message": "tool_definitions must be mapped",
        "target": "evaluation.testing_criteria[3].data_mapping"}]}}
    for runtime in ("laptop", "cloud"):
        (tmp_path / f"{runtime}-run-terminal.json").write_text(json.dumps(run), "utf-8")
    assert known_validation_failure(tmp_path)
    run["result_counts"]["total"] = 1
    (tmp_path / "cloud-run-terminal.json").write_text(json.dumps(run), "utf-8")
    assert not known_validation_failure(tmp_path)
    run["result_counts"]["total"] = 0
    run["error"]["details"][0]["code"] = "Forbidden"
    (tmp_path / "cloud-run-terminal.json").write_text(json.dumps(run), "utf-8")
    assert not known_validation_failure(tmp_path)


def test_canonical_wire_format_preserves_every_call_identity_argument_result_and_answer():
    call = {"type": "function", "id": "actual-id", "function": {"name": "fixture", "arguments": '{"x":0}'}}
    definition = {"name": "fixture", "description": "Actual definition", "parameters": {"type": "object"}}
    original = {"query": "Original question", "response": "Actual visible answer", "code_checks": {"facts": {"passed": False}},
        "tool_definitions": [{"type": "function", "function": definition}], "tool_calls": [call],
        "interaction": [{"role": "assistant", "content": "", "tool_calls": [call]},
                        {"role": "tool", "tool_call_id": "actual-id", "content": "Error: Function failed."},
                        {"role": "assistant", "content": "Actual visible answer"}]}
    converted = canonical_row(original)
    assert converted["query"] == original["query"] and converted["response"] == original["response"]
    assert converted["code_checks"] == original["code_checks"]
    assert converted["tool_definitions"] == [definition]
    assert converted["tool_calls"] == [{"type": "tool_call", "tool_call_id": "actual-id", "name": "fixture", "arguments": {"x": 0}}]
    assert converted["interaction"][1]["content"][0]["tool_result"] == "Error: Function failed."
    assert original["tool_calls"][0]["function"]["arguments"] == '{"x":0}'
