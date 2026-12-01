"""V33 answer fidelity and completeness use synthetic, source-derived expectations."""

import asyncio
import json
import sqlite3
from copy import deepcopy

import pytest

from field_agent.floor_agent import compose_answer, run_floor
from local_runtime.floor_relevance import (
    evaluate_relevance,
    model_text_is_grounded,
    qualify_manual_arguments,
    verified_lines,
)
from local_runtime.manuals import LocalToolError


@pytest.fixture(params=[("ZX913", "12.8", "GSK-MX44-A"), ("AL-602", "81.3", "FACE-17-B")])
def scenario(tmp_path, request):
    code, section, part = request.param
    manual = "MX-440 Maintenance Book"
    procedure = {
        "manual": manual, "section": section, "title": f"{section} Fault {code} — Gasket leak",
        "text": f"Required kit: {part} (face gasket kit).\nIsolate the mixer.\nReplace the gasket.",
    }
    other = {"manual": manual, "section": "18.6", "title": "18.6 Fault VV701 — Bearing noise",
             "text": "Inspect the bearing pack."}
    incidental = {"manual": manual, "section": "21.7", "title": "21.7 Vibration trend",
                  "text": f"A recurring {code} can accompany increasing vibration."}
    with sqlite3.connect(tmp_path / "manuals.db") as db:
        db.execute("CREATE VIRTUAL TABLE manuals USING fts5(manual, section, title, text)")
        db.executemany("INSERT INTO manuals VALUES (?, ?, ?, ?)", [
            tuple(item.values()) for item in (procedure, other, incidental)
        ])
    with sqlite3.connect(tmp_path / "field.db") as db:
        db.executescript("""
            CREATE TABLE assets(asset_id, name, model, site, installed, manual);
            CREATE TABLE parts(part_number, description, fits, unit_price);
            CREATE TABLE stock(part_number, location, qty);
            CREATE TABLE _snapshot_metadata(snapshot_at);
            INSERT INTO _snapshot_metadata VALUES ('2026-02-01T00:00:00Z');
        """)
        db.execute("INSERT INTO assets VALUES (?, ?, ?, ?, ?, ?)", (
            "UNIT-077", "Mixer 77", "Maker MX-440", "Synthetic site", "2025-01-01", manual,
        ))
        db.executemany("INSERT INTO parts VALUES (?, ?, ?, ?)", [
            (part, "Face gasket kit, MX-440", "MX-440", 23.0),
            ("BRG-MX44-Z", "Bearing pack, MX-440", "MX-440", 31.0),
        ])
        db.executemany("INSERT INTO stock VALUES (?, ?, ?)", [
            (part, "TRUCK-207", 0), (part, "TRUCK-209", 3), (part, "DEPOT-R", 8),
            ("BRG-MX44-Z", "TRUCK-207", 4),
        ])
    question = (f"Mixer 77 is throwing fault {code}. What's the procedure, "
                "and do we have the face gasket kit on the truck?")
    stock = {"part_number": part, "description": "Face gasket kit, MX-440", "unit_price": 23.0,
             "stock": [{"location": "TRUCK-207", "qty": 0},
                       {"location": "TRUCK-209", "qty": 3},
                       {"location": "DEPOT-R", "qty": 8}], "as_of": "2026-02-01T00:00:00Z"}
    calls = [
        {"name": "search_manuals", "arguments": {"query": "Mixer 77"},
         "result": {"items": [other, incidental, procedure]}},
        {"name": "check_stock", "arguments": {"part_number": part}, "result": stock},
    ]
    native = [{"id": "call-gasket", "type": "function", "function": {
        "name": "check_stock", "arguments": json.dumps({"part_number": part}),
    }}]
    result = {"calls": calls, "native_tool_calls": native, **compose_answer(calls, "", question)}
    return {"snapshot": tmp_path, "question": question, "code": code, "part": part,
            "procedure": procedure, "other": other, "result": result}


def evaluate(scenario, result=None, question=None):
    return evaluate_relevance(
        result if result is not None else scenario["result"], scenario["snapshot"],
        question or scenario["question"],
    )


def test_filtered_procedure_and_real_all_location_stock_pass_without_demo_identifiers(scenario):
    gates = evaluate(scenario)
    assert gates["F2a"]["status"] == gates["F2b"]["status"] == "pass"
    assert gates["F2b"]["expected"]["part_number"] == scenario["part"]
    result = scenario["result"]
    assert scenario["procedure"]["text"] in result["answer"]
    assert "Inspect the bearing pack" not in result["answer"]
    assert "Vibration trend" not in result["answer"]
    assert len(result["calls"][0]["result"]["items"]) == 3
    assert "TRUCK-207: 0" in result["answer"] and "TRUCK-209: 3" in result["answer"]


def test_saved_broad_display_is_grounded_but_relevance_and_missing_stock_fail(scenario):
    result = deepcopy(scenario["result"])
    result["calls"] = result["calls"][:1]
    result.update(compose_answer(result["calls"], ""))
    gates = evaluate(scenario, result)
    assert gates["F2a"]["status"] == "pass"
    assert gates["F2b"]["status"] == "not_met"
    assert any("Another manual" in reason for reason in gates["F2b"]["reasons"])


@pytest.mark.parametrize("show_grounded_extract", [False, True])
def test_broad_fixture_separates_grounding_from_relevance(scenario, show_grounded_extract):
    result = deepcopy(scenario["result"])
    result["calls"] = result["calls"][:1]
    result.update(compose_answer(result["calls"], ""))
    if show_grounded_extract:
        text = result["calls"][0]["result"]["items"][0]["text"].splitlines()[0]
        result["model_text_shown"] = text
        result["answer"] += "\n" + text
    gates = evaluate(scenario, result)
    assert gates["F2a"] == {"status": "pass", "reasons": []}
    assert gates["F2b"]["status"] == "not_met"
    assert any("Another manual" in reason for reason in gates["F2b"]["reasons"])
    assert any("No displayed native truck stock" in reason for reason in gates["F2b"]["reasons"])


def test_relevant_manual_without_stock_is_grounded_but_incomplete(scenario):
    result = deepcopy(scenario["result"])
    result["calls"] = result["calls"][:1]
    result.update(compose_answer(result["calls"], "", scenario["question"]))
    gates = evaluate(scenario, result)
    assert gates["F2a"]["status"] == "pass"
    assert gates["F2b"]["status"] == "not_met"


@pytest.mark.parametrize("damage", ["no_native", "different_native_part", "different_native_location",
                                   "empty_locations", "wrong_catalog_part", "wrong_quantity"])
def test_stock_needs_matching_native_dispatch_and_associated_frozen_rows(scenario, damage):
    result = deepcopy(scenario["result"])
    call = result["calls"][1]
    if damage == "no_native":
        result["native_tool_calls"] = []
    elif damage.startswith("different_native"):
        args = {"part_number": scenario["part"]}
        args.update({"part_number": "UNRELATED"} if damage.endswith("part")
                    else {"locations": []})
        result["native_tool_calls"][0]["function"]["arguments"] = json.dumps(args)
    elif damage == "empty_locations":
        call["arguments"]["locations"] = []
        call["result"]["stock"] = []
        result["native_tool_calls"][0]["function"]["arguments"] = json.dumps(call["arguments"])
    elif damage == "wrong_catalog_part":
        call["result"]["part_number"] = call["arguments"]["part_number"] = "BRG-MX44-Z"
        result["native_tool_calls"][0]["function"]["arguments"] = json.dumps(call["arguments"])
    else:
        for row in call["result"]["stock"]:
            row["qty"] = 900
    result.update(compose_answer(result["calls"], "", scenario["question"]))
    gates = evaluate(scenario, result)
    assert gates["F2a"]["status"] == "pass"
    assert gates["F2b"]["status"] == "not_met"
    if damage == "empty_locations":
        assert "No stock rows returned" in result["answer"]
        assert "TRUCK-207: 0" not in result["answer"]


def test_f2a_checks_actual_answer_and_current_calls_not_a_claimed_list(scenario):
    result = deepcopy(scenario["result"])
    result["answer"] += "\nThere are 900 kits."
    assert evaluate(scenario, result)["F2a"]["status"] == "not_met"
    result = deepcopy(scenario["result"])
    result["calls"] = []
    assert evaluate(scenario, result)["F2a"]["status"] == "not_met"


def test_grounded_nonempty_model_sentences_are_acceptable_but_paraphrases_are_not(scenario):
    result = deepcopy(scenario["result"])
    text = "Isolate the mixer."
    assert model_text_is_grounded(result["calls"], text, scenario["question"])
    assert not model_text_is_grounded(result["calls"], "Stop the mixer.", scenario["question"])
    result["model_text_shown"] = text
    result["answer"] += "\n" + text
    assert evaluate(scenario, result)["F2a"]["status"] == "pass"
    duplicate = compose_answer(result["calls"], text, scenario["question"])
    assert duplicate["model_text_disposition"] == "duplicate"
    assert duplicate["model_text_shown"] == ""
    assert not model_text_is_grounded(result["calls"], scenario["other"]["text"],
                                      scenario["question"])


def test_f2a_accepts_grounded_nonempty_extract_even_from_an_unrelated_returned_procedure(scenario):
    result = deepcopy(scenario["result"])
    result["calls"] = result["calls"][:1]
    result.update(compose_answer(result["calls"], "", scenario["question"]))
    result["model_text_shown"] = scenario["other"]["text"]
    result["answer"] += "\n" + result["model_text_shown"]
    gates = evaluate(scenario, result)
    assert gates["F2a"]["status"] == "pass"
    assert gates["F2b"]["status"] == "not_met"
    result["model_text_shown"] = "There are 900 kits."
    result["answer"] = "\n".join([*result["verified_visible_lines"], result["model_text_shown"]])
    assert evaluate(scenario, result)["F2a"]["status"] == "not_met"


def test_explicit_truck_uses_that_location_but_unspecified_does_not_pick_a_truck(scenario):
    result = deepcopy(scenario["result"])
    result["calls"][1]["result"]["stock"] = [{"location": "TRUCK-207", "qty": 0}]
    result.update(compose_answer(result["calls"], "", scenario["question"]))
    assert evaluate(scenario, result)["F2b"]["status"] == "pass"
    explicit = scenario["question"].replace("the truck", "truck 207")
    assert evaluate(scenario, result, explicit)["F2b"]["status"] == "pass"
    unknown = scenario["question"].replace("the truck", "truck 999")
    assert evaluate(scenario, result, unknown)["F2b"]["status"] == "not_met"


def test_missing_source_and_missing_procedure_part_association_are_explicit(scenario):
    with sqlite3.connect(scenario["snapshot"] / "manuals.db") as db:
        db.execute("UPDATE manuals SET text = 'Inspect the mixer.' WHERE section = ?",
                   (scenario["procedure"]["section"],))
    assert "association" in evaluate(scenario)["F2b"]["reasons"][0]
    gates = evaluate_relevance(scenario["result"], scenario["snapshot"] / "absent",
                               scenario["question"])
    assert gates["F2b"]["status"] == "not_met"
    assert "source resolution failed" in gates["F2b"]["reasons"][0]


def test_part_question_only_scores_f2a(scenario):
    gates = evaluate(scenario, question="Find the face gasket kit for Maker MX-440.")
    assert gates["F2a"]["status"] == "pass"
    assert gates["F2b"]["status"] == "not_applicable"


def test_source_fault_labels_resolve_even_without_the_word_fault(scenario):
    question = scenario["question"].replace("fault ", "")
    gates = evaluate(scenario, question=question)
    assert gates["F2a"]["status"] == gates["F2b"]["status"] == "pass"
    assert evaluate(scenario, question="Is the gasket kit on the truck?")["F2b"]["status"] \
        == "not_applicable"


def test_query_narrowing_is_question_derived_and_does_not_hide_invalid_arguments():
    arguments = {"query": "Mixer 77", "top_k": 6}
    assert qualify_manual_arguments(arguments, "Mixer 77 fault AL-602?") == {
        "query": "AL-602", "top_k": 6,
    }
    assert arguments == {"query": "Mixer 77", "top_k": 6}
    assert qualify_manual_arguments(arguments, "Mixer 77 procedure?") == arguments
    with pytest.raises(LocalToolError, match="bounded"):
        qualify_manual_arguments({"query": "x" * 513}, "fault AL-602?")


def test_fault_label_not_shared_body_reference_selects_the_procedure(scenario):
    assert len(verified_lines(scenario["result"]["calls"][:1], scenario["question"])) == 1


@pytest.mark.parametrize("asset_model", ["MX-440", "Maker MX-440"])
@pytest.mark.parametrize("locations", [None, []])
def test_native_turn_captures_narrowing_and_dispatches_real_catalog_and_stock(
    scenario, monkeypatch, asset_model, locations,
):
    import httpx2
    import openai

    bodies = []
    plan = [
        ("search_manuals", {"query": "Mixer 77"}),
        ("find_part", {"asset_model": asset_model, "keyword": "gasket"}),
        ("check_stock", {"part_number": scenario["part"]}),
    ]
    if locations is not None:
        plan[-1][1]["locations"] = locations

    def respond(request):
        body = json.loads(request.content)
        bodies.append(body)
        assert {item["function"]["name"] for item in body["tools"]} == {
            "search_manuals", "find_part", "check_stock",
        }
        index = len(bodies) - 1
        if index < len(plan):
            name, arguments = plan[index]
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"synthetic-{index}", "type": "function", "function": {
                    "name": name, "arguments": json.dumps(arguments),
                },
            }]}
            finish = "tool_calls"
        else:
            message = {"role": "assistant", "content": "There are 900 kits. Order completed."}
            finish = "stop"
        return httpx2.Response(200, json={
            "id": "synthetic-floor", "object": "chat.completion", "created": 0,
            "model": "synthetic", "choices": [{
                "index": 0, "message": message, "finish_reason": finish,
            }], "usage": {"prompt_tokens": 30, "completion_tokens": 8, "total_tokens": 38},
        })

    original = openai.DefaultAsyncHttpxClient
    monkeypatch.setattr(openai, "DefaultAsyncHttpxClient", lambda **options: original(
        transport=httpx2.MockTransport(respond), **options,
    ))
    result = asyncio.run(run_floor(
        base_url="http://127.0.0.1:49173/v1", model="synthetic", snapshot=scenario["snapshot"],
        question=scenario["question"],
    ))
    assert result["error"] is None
    assert [call["name"] for call in result["calls"]] == [name for name, _ in plan]
    manual = result["calls"][0]
    assert manual["arguments"]["query"] == "Mixer 77"
    assert manual["effective_arguments"]["query"] == scenario["code"]
    assert len(manual["result"]["items"]) == 2
    assert len(result["calls"][1]["result"]["items"]) == 1
    assert len(result["calls"][2]["result"]["stock"]) == (3 if locations is None else 0)
    history = bodies[-1]["messages"]
    returned = [message["content"] for message in history if message["role"] == "tool"]
    assert any("recurring" in str(value) for value in returned)
    assert "recurring" not in result["answer"]
    assert "900" not in result["answer"]
    gates = evaluate(scenario, result)
    assert gates["F2a"]["status"] == "pass"
    assert gates["F2b"]["status"] == ("pass" if locations is None else "not_met")
    assert result["requests"] == bodies
