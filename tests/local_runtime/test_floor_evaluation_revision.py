import json

import pytest

from scripts import floor_evaluation_revision as revision


def unknown_row(text, *, lookup=True, complete=True):
    return {"response": text, "complete": complete, "calls": [
        {"name": "search_manuals", "arguments": {"query": "Z999" if lookup else "E42"}, "result": {"items": []}}]}


def test_approved_unknown_wording_fix_keeps_lookup_and_substitution_guards():
    case = {"category": "procedure", "reference": {"fault": "Z999"}}
    assert revision.revised_checks(case, unknown_row("No matching manual sections returned. [search_manuals]"))["facts"]["passed"] is True
    assert revision.revised_checks(case, unknown_row("No matching manual sections returned.", lookup=False))["facts"]["passed"] is False
    assert revision.revised_checks(case, unknown_row("No matching manual sections returned.", complete=False))["facts"]["passed"] is False
    assert revision.revised_checks(case, unknown_row("No matching manual sections returned. Use fault E42 instead."))["facts"]["passed"] is False
    assert revision.revised_checks(case, unknown_row("Not reported"))["facts"]["passed"] is False


def test_tool_message_retains_same_actual_outer_and_content_ids():
    case = {"category": "procedure", "reference": {"fault": "Z999"}}
    original = unknown_row("No matching manual sections returned.")
    call = {"type": "function", "id": "real-native-id", "function": {"name": "search_manuals", "arguments": '{"query":"Z999"}'}}
    original.update(tool_definitions=[{"type": "function", "function": {"name": "search_manuals", "parameters": {}}}],
        tool_calls=[call], interaction=[{"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "real-native-id", "content": '{"items":[]}'},
            {"role": "assistant", "content": original["response"]}],
        code_checks=revision.code_checks(case, original))
    result = revision.revised_row(original, case)
    tool = result["interaction"][1]
    assert tool["tool_call_id"] == tool["content"][0]["tool_call_id"] == "real-native-id"
    assert result["response"] == original["response"]
    assert result["baseline_code_checks"]["facts"]["passed"] is False
    assert result["code_checks"]["facts"]["passed"] is True
    assert "tool_call_id" not in original["interaction"][1]["content"]
    original["interaction"][1]["tool_call_id"] = "unobserved-id"
    with pytest.raises(ValueError, match="actual observed"):
        revision.revised_row(original, case)


def test_runtime_jobs_are_serial_and_downloaded_before_next_submission(monkeypatch, tmp_path):
    from scripts import floor_evaluation_report

    events = []

    class Value:
        def __init__(self, value):
            self.value = value

        def model_dump(self, **_):
            return self.value

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def get_openai_client(self, **_):
            return self

        def create(self, _eval, *, metadata, **_):
            runtime = metadata["runtime"]
            if runtime == "cloud":
                assert "download-laptop" in events
                assert "sleep-60" in events
            events.append("create-" + runtime)
            return Value({"id": runtime, "status": "queued"})

        def retrieve(self, run_id, **_):
            events.append("terminal-" + run_id)
            return Value({"id": run_id, "status": "completed"})

        def list(self, run_id, **_):
            events.append("download-" + run_id)
            return []

    client = Client()
    client.evals = client.runs = client.output_items = client
    rows = [{key: ([] if value["type"] == "array" else "fixture")
             for key, value in revision.base.item_fields().items()} for _ in range(2)]
    rows[0]["runtime"], rows[1]["runtime"] = "laptop", "cloud"
    dataset = tmp_path / "captured-dataset.json"
    dataset.write_text(json.dumps(rows), "utf-8")
    (tmp_path / "preflight.json").write_text(json.dumps({"project_endpoint": "unused"}), "utf-8")
    (tmp_path / "capture-complete.json").write_text(json.dumps({"dataset_sha256": revision.base.digest(dataset)}), "utf-8")
    monkeypatch.setattr(revision.base, "verify_pins", lambda *_: None)
    monkeypatch.setattr(revision, "prepare_evaluation", lambda *_: {"id": "existing-eval"})
    monkeypatch.setattr(revision.base, "project_client", lambda *_: (client, client))
    monkeypatch.setattr(revision.time, "sleep", lambda seconds: events.append("sleep-" + str(seconds)))
    monkeypatch.setattr(floor_evaluation_report, "report", lambda *_: "done")
    assert revision.run_serial(tmp_path, 60) == "done"
    assert events.index("terminal-laptop") < events.index("create-cloud")


def test_historical_completed_table_survives_later_code_changes_without_rescoring(monkeypatch, tmp_path):
    from scripts import floor_evaluation_report

    dataset = tmp_path / "captured-dataset.json"
    dataset.write_text("[]", "utf-8")
    (tmp_path / "preflight.json").write_text("{}", "utf-8")
    (tmp_path / "capture-complete.json").write_text(json.dumps({"dataset_sha256": revision.base.digest(dataset)}), "utf-8")
    for runtime in ("laptop", "cloud"):
        for kind in ("run-terminal", "output-items"):
            (tmp_path / f"{runtime}-{kind}.json").write_text("{}", "utf-8")
    monkeypatch.setattr(revision.base, "verify_pins", lambda *_: (_ for _ in ()).throw(ValueError("Later source version")))
    monkeypatch.setattr(revision.base, "project_client", lambda *_: pytest.fail("Cached reproduction must not connect or regrade."))
    monkeypatch.setattr(floor_evaluation_report, "report", lambda *_: "historical-table")
    assert revision.run_serial(tmp_path, 60) == "historical-table"
    (tmp_path / "cloud-output-items.json").rename(tmp_path / "unavailable-output-items.json")
    with pytest.raises(ValueError, match="Later source version"):
        revision.run_serial(tmp_path, 60)
