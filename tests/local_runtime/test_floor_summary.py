"""Summary acceptance checks relations, not entity bags or claimed metadata."""

from copy import deepcopy

import pytest

from field_agent.floor_agent import compose_answer
from local_runtime.floor_relevance import evaluate_relevance
from local_runtime.floor_summary import (
    complete_summary_prefix,
    project_summary_evidence,
    validate_summary,
)


@pytest.fixture
def calls():
    return [
        {"name": "search_manuals", "result": {"items": [
            {"manual": "Synthetic mixer book", "section": "18.3", "title": "Fault QX17",
             "text": "Isolate the mixer. Replace the gasket."},
            {"manual": "Synthetic mixer book", "section": "20.9", "title": "Fault QX18",
             "text": "Inspect the bearing."},
        ]}},
        {"name": "find_part", "result": {"items": [
            {"part_number": "GSK-MX8", "description": "Face gasket kit", "unit_price": 17},
        ]}},
        {"name": "check_stock", "result": {
            "part_number": "GSK-MX8", "description": "Face gasket kit", "unit_price": 17,
            "stock": [{"location": "TRUCK-614", "qty": 0},
                      {"location": "TRUCK-617", "qty": 1},
                      {"location": "DEPOT-C", "qty": 4}], "as_of": "2026-03-01",
        }},
    ]


@pytest.mark.parametrize("text", [
    "Truck 617 has one GSK-MX8; Truck 614 has none. Depot C has four GSK-MX8.",
    "1 GSK-MX8 is on TRUCK-617. See section 18.3 for fault QX17.",
    "The QX17 procedure is below. TRUCK-614 has 0 GSK-MX8.",
    "TRUCK-617 has 1 GSK-MX8; TRUCK-614 has 0 GSK-MX8. The QX17 procedure is below.",
    "", "  ",
])
def test_safe_factual_grammar_with_word_quantities_and_source_location_aliases(calls, text):
    assert validate_summary(calls, text, "fault QX17") == {"valid": True, "reason": None}


@pytest.mark.parametrize(("text", "reason"), [
    ("Truck 614 has 1 GSK-MX8.", "unsupported_part_location_quantity"),
    ("One GSK-MX8 is at Truck 614.", "unsupported_part_location_quantity"),
    ("Truck 617 has none.", "unsupported_part_location_quantity"),
    ("Truck 617 has 4 GSK-MX8.", "unsupported_part_location_quantity"),
    ("Truck 999 has 1 GSK-MX8.", "unsupported_stock_grammar_or_entity"),
    ("Truck614has1 GSK-MX8.", "unsupported_stock_grammar_or_entity"),
    ("Truck 617 has 1 UNKNOWN-KIT.", "unsupported_stock_grammar_or_entity"),
    ("Truck 617 has 1 GSK-MX8 and 4 at Depot C.", "unsupported_stock_grammar_or_entity"),
    ("Truck 617 has 1 GSK-MX8; Truck 614 has 1.", "unsupported_part_location_quantity"),
    ("Truck 617 has minus one GSK-MX8.", "unsupported_stock_grammar_or_entity"),
    ("Truck 617 has 01 GSK-MX8.", "unsupported_part_location_quantity"),
    ("The QX19 procedure is below.", "unsupported_fault"),
    ("See section 20.9 for fault QX17.", "unsupported_fault_section_pair"),
    ("See section 18.3 for fault QX18.", "unsupported_fault_section_pair"),
    ("The QX17 procedure is below; order the kit.", "unsupported_stock_grammar_or_entity"),
    ("The QX17 procedure is below; GSK-MX8 is at TRUCK-617.",
     "unsupported_stock_grammar_or_entity"),
    ("GSK-MX8 is at TRUCK-617.", "unsupported_stock_grammar_or_entity"),
    ("Isolate the mixer.", "unsupported_stock_grammar_or_entity"),
    ("I booked delivery of GSK-MX8 to TRUCK-617.", "unsupported_stock_grammar_or_entity"),
    ("GSK-MX8 has been ordered.", "unsupported_stock_grammar_or_entity"),
    ("Truck 617 has 1 GSK-MX8 reserved.", "unsupported_stock_grammar_or_entity"),
    ("Depot C has four more.", "unsupported_stock_grammar_or_entity"),
    ("Yes.", "unsupported_stock_grammar_or_entity"),
    ("TRUCK-617 has 1 GSK-MX8", "incomplete_sentence"),
    ("TRUCK-617 has 1 GSK-MX8!", "unsupported_sentence_punctuation"),
    ("The QX17 procedure is below. " * 4, "summary_sentence_limit"),
])
def test_unproven_claims_are_rejected_with_explicit_reason(calls, text, reason):
    assert validate_summary(calls, text, "fault QX17") == {"valid": False, "reason": reason}


def test_stock_part_association_and_ambiguous_implicit_part(calls):
    extra = deepcopy(calls[-1])
    extra["result"]["part_number"] = "OTHER-KIT"
    extra["result"]["stock"] = [{"location": "TRUCK-614", "qty": 1}]
    calls.append(extra)
    assert not validate_summary(calls, "TRUCK-614 has 1 GSK-MX8.")["valid"]
    assert not validate_summary(calls, "TRUCK-614 has 1.")["valid"]
    assert validate_summary(calls, "TRUCK-614 has 1 OTHER-KIT.")["valid"]


def test_distinct_part_token_boundaries_cannot_share_quantities(calls):
    extra = deepcopy(calls[-1])
    extra["result"]["part_number"] = "GSKM-X8"
    extra["result"]["stock"] = [{"location": "TRUCK-614", "qty": 1}]
    calls.append(extra)
    assert not validate_summary(calls, "TRUCK-614 has 1 GSK-MX8.")["valid"]
    assert validate_summary(calls, "TRUCK-614 has 1 GSKM-X8.")["valid"]


def test_only_current_successful_results_are_evidence(calls):
    assert not validate_summary([], "TRUCK-617 has 1 GSK-MX8.")["valid"]
    calls[-1]["error"] = {"code": "failed"}
    assert not validate_summary(calls, "TRUCK-617 has 1 GSK-MX8.")["valid"]


def test_projection_and_sentence_buffer_omit_steps_and_unfinished_suffix(calls):
    evidence = project_summary_evidence(calls, "fault QX17")
    assert evidence["procedures"] == [{
        "faults": ["QX17"], "section": "18.3", "manual": "Synthetic mixer book",
    }]
    assert "Isolate" not in str(evidence) and "unit_price" not in str(evidence)
    assert complete_summary_prefix("See section 18.3 for fault QX17") == ""
    assert complete_summary_prefix("See section 18.3 for fault QX17. Truck") \
        == "See section 18.3 for fault QX17."


def test_f2a_independently_rechecks_displayed_text_not_summary_metadata(calls, tmp_path):
    result = {"calls": calls, "question": "fault QX17", **compose_answer(calls, ""),
              "summary": {"enabled": False, "status": "pass", "drop_reason": None,
                          "text_shown": "TRUCK-614 has 1 GSK-MX8."}}
    gates = evaluate_relevance(result, tmp_path, "fault QX17")
    assert gates["F2a"]["status"] == "not_met"
    assert "unsupported_part_location_quantity" in gates["F2a"]["reasons"][0]
    result["summary"]["text_shown"] = "TRUCK-617 has 1 GSK-MX8."
    assert evaluate_relevance(result, tmp_path, "fault QX17")["F2a"]["status"] == "pass"
    result["calls"] = calls[:-1]
    assert evaluate_relevance(result, tmp_path, "fault QX17")["F2a"]["status"] == "not_met"
