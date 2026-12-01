"""Check fact associations at the public summary/display boundary."""

import pytest

from local_runtime.floor_relevance import evaluate_relevance, verified_lines
from local_runtime.floor_summary import validate_summary


def stock_calls():
    calls = []
    for part, qty in (("PK-X1", 3), ("PK-X2", 0)):
        calls.append({"name": "check_stock", "arguments": {"part_number": part}, "result": {
            "part_number": part, "description": "Fixture cartridge", "unit_price": 7,
            "as_of": "2026-02-01T00:00:00Z", "stock": [{"location": "TRUCK-7", "qty": qty}],
        }})
    return calls


@pytest.mark.parametrize("text", [
    "PK-X2 has 3 at TRUCK-7.",
    "TRUCK-7 has three PK-X2 cartridges.",
    "TRUCK-9 has 3 PK-X1 cartridges.",
    "An order for PK-X1 was placed.",
])
def test_summary_cannot_borrow_another_parts_quantity_or_invent_location_or_action(text):
    assert validate_summary(stock_calls(), text, "Show stock.")["valid"] is False


def test_final_f2a_rechecks_summary_instead_of_trusting_its_status(tmp_path):
    calls = stock_calls()
    lines = verified_lines(calls, "Show stock.")
    result = {"question": "Show stock.", "calls": calls, "verified_visible_lines": lines,
              "answer": "\n".join(lines), "model_text_shown": "", "summary": {
                  "enabled": True, "text_shown": "An order for PK-X1 was placed.",
                  "valid": True, "drop_reason": None,
              }}
    assert evaluate_relevance(result, tmp_path, "Show stock.")["F2a"]["status"] == "not_met"
