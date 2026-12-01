"""Floor-only evidence checks; the existing nine-turn bonus checks are unchanged."""

from __future__ import annotations

from pathlib import Path

from .floor_network import offline_pair
from .floor_relevance import evaluate_relevance


def evaluate_floor_turn(result: dict, *, cold_started: bool, adapters_before: dict,
                        adapters_after: dict, snapshot: Path | None = None,
                        trace_proof: dict | None = None) -> dict:
    quality = evaluate_relevance(result, snapshot, result.get("question", "")) if snapshot else {
        key: {"status": "unverified", "reasons": ["Frozen snapshot and question-scoped assessment required."]}
        for key in ("F2a", "F2b")
    }
    grounded = all(quality[key]["status"] == "pass" for key in ("F2a", "F2b"))
    mechanics = bool(result.get("native_tool_calls")) and bool(result.get("mechanics_pass"))
    network_known, offline = offline_pair(adapters_before, adapters_after)
    f1 = "pass" if cold_started and mechanics and offline else "not_met"
    if not network_known:
        f1 = "unverified"
    trace_proof = trace_proof or {}
    complete_trace_proof = (
        trace_proof.get("scope") == "real-adapter-offline"
        and trace_proof.get("complete") is True
        and trace_proof.get("recorded_spans", 0) > 0
        and trace_proof.get("arrived_spans") == trace_proof.get("recorded_spans")
        and type(trace_proof.get("seconds_after_reconnect")) in (int, float)
        and 0 <= trace_proof["seconds_after_reconnect"] <= 300
        and trace_proof.get("portal_view") in {"agent_traces", "observability_traces"}
    )
    gates = {
        "F1": {"status": f1, "reason": "Cold Foundry Local, real tool, no physical link up and failed ingestion DNS/TCP required."},
        "F2": {"status": "pass" if grounded else "not_met",
               "reason": "Both current-turn grounding (F2a) and relevant procedure/truck stock (F2b) are required."},
        "F2a": quality["F2a"],
        "F2b": quality["F2b"],
        "F3": {"status": "pass" if complete_trace_proof else "unverified",
               "reason": trace_proof.get("reason", "Complete offline delivery within five minutes and human portal observation are verified."
                                         if complete_trace_proof else
                                         "Offline delivery within five minutes and portal observation are unverified.")},
    }
    return {"gates": gates, "pass": all(gate["status"] == "pass" for gate in gates.values()),
            "mechanics_pass": mechanics, "model": result.get("model")}


def evaluate_floor_series(turns: list[dict]) -> dict:
    last = turns[-5:]
    identities = [turn.get("index") for turn in last]
    distinct = all(type(value) is int and value > 0 for value in identities) and len(set(identities)) == 5
    consecutive = len(last) == 5 and distinct and all(turn.get("pass") is True for turn in last)
    models = [turn.get("model") for turn in last]
    same_model = bool(models) and all(isinstance(value, str) and value for value in models) and len(set(models)) == 1
    passed = consecutive and same_model
    return {"F4": {"status": "pass" if passed else "not_met",
                   "reason": "Five consecutive F1-F3 passes on the same model are required."},
            "floor_pass": passed, "runs": len(turns),
            "mechanics_passed": sum(turn.get("mechanics_pass") is True for turn in turns),
            "F2_passed": sum(turn.get("gates", {}).get("F2", {}).get("status") == "pass" for turn in turns),
            "F2a_passed": sum(turn.get("gates", {}).get("F2a", {}).get("status") == "pass" for turn in turns),
            "F2b_passed": sum(turn.get("gates", {}).get("F2b", {}).get("status") == "pass" for turn in turns)}
