from pathlib import Path

import pytest

from field_agent.floor_agent import compose_answer
from local_runtime import floor_acceptance
from local_runtime.floor_acceptance import evaluate_floor_series, evaluate_floor_turn
from local_runtime.floor_network import RULE


@pytest.fixture(autouse=True)
def quality_contract(monkeypatch):
    monkeypatch.setattr(floor_acceptance, "evaluate_relevance", lambda *args: {
        "F2a": {"status": "pass", "reasons": []}, "F2b": {"status": "pass", "reasons": []},
    })


def assess(result, **kwargs):
    return evaluate_floor_turn(result, snapshot=Path("synthetic-frozen-snapshot"), **kwargs)


def floor_result():
    calls = [{"name": "search_manuals", "arguments": {"query": "synthetic"}, "result": {
        "items": [{"manual": "Synthetic", "section": "1.1", "title": "Test", "text": "Keep isolated."}]}}]
    return {**compose_answer(calls, ""), "calls": calls,
            "native_tool_calls": [{"name": "search_manuals"}], "mechanics_pass": True,
            "model": "synthetic-cached-model"}


def test_online_mechanics_do_not_award_offline_or_portal_floor():
    turn = assess(floor_result(), cold_started=True,
                               adapters_before={"rule": RULE, "verified": True, "state": "ONLINE", "target_sha256": "synthetic"},
                               adapters_after={"rule": RULE, "verified": True, "state": "ONLINE", "target_sha256": "synthetic"})
    assert turn["gates"]["F1"]["status"] == "not_met"
    assert turn["gates"]["F2"]["status"] == "pass"
    assert turn["gates"]["F3"]["status"] == "unverified"
    assert evaluate_floor_series([turn] * 5)["floor_pass"] is False


def test_false_visible_claim_or_missing_real_tool_never_passes(monkeypatch):
    result = floor_result()
    result["answer"] += " Delivered."
    monkeypatch.setattr(floor_acceptance, "evaluate_relevance", lambda *args: {
        "F2a": {"status": "not_met", "reasons": ["Unsupported claim."]},
        "F2b": {"status": "pass", "reasons": []},
    })
    turn = assess(result, cold_started=True, adapters_before={}, adapters_after={})
    assert turn["gates"]["F2"]["status"] == "not_met"
    assert turn["gates"]["F1"]["status"] == "unverified"


def test_five_passes_need_complete_timely_portal_proof_and_same_model():
    result = floor_result()
    adapter = {"rule": RULE, "verified": True, "state": "OFFLINE", "target_sha256": "synthetic"}
    proof = {"scope": "real-adapter-offline", "complete": True, "recorded_spans": 4,
             "arrived_spans": 4, "seconds_after_reconnect": 150,
             "portal_view": "observability_traces"}
    turn = assess(result, cold_started=True, adapters_before=adapter,
                               adapters_after=adapter, trace_proof=proof)
    assert turn["pass"] is True
    assert "are verified" in turn["gates"]["F3"]["reason"]
    assert evaluate_floor_series([turn] * 4)["floor_pass"] is False
    assert evaluate_floor_series([turn] * 5)["floor_pass"] is False
    assert evaluate_floor_series([{**turn, "index": index} for index in range(1, 6)])["floor_pass"] is True
    proof["seconds_after_reconnect"] = 301
    assert assess(result, cold_started=True, adapters_before=adapter,
                               adapters_after=adapter, trace_proof=proof)["pass"] is False


def test_grounding_alone_never_awards_relevance(monkeypatch):
    monkeypatch.setattr(floor_acceptance, "evaluate_relevance", lambda *args: {
        "F2a": {"status": "pass", "reasons": []},
        "F2b": {"status": "not_met", "reasons": ["Truck stock missing."]},
    })
    turn = assess(floor_result(), cold_started=True, adapters_before={}, adapters_after={})
    assert turn["gates"]["F2a"]["status"] == "pass"
    assert turn["gates"]["F2b"]["status"] == turn["gates"]["F2"]["status"] == "not_met"


def test_model_text_emptiness_is_not_an_additional_gate():
    result = floor_result()
    result["model_text_shown"] = "Keep isolated."
    result["answer"] += "\nKeep isolated."
    turn = assess(result, cold_started=True, adapters_before={}, adapters_after={})
    assert turn["gates"]["F2"]["status"] == "pass"


def test_missing_source_assessment_cannot_award_quality():
    turn = evaluate_floor_turn(floor_result(), cold_started=True, adapters_before={}, adapters_after={})
    assert turn["gates"]["F2"]["status"] == "not_met"
    assert turn["gates"]["F2b"]["status"] == "unverified"
