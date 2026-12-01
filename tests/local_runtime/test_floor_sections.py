from local_runtime.floor_relevance import verified_lines
from local_runtime.floor_sections import build_floor_sections


def result(stock=True):
    part = {"part_number": "KIT-X", "description": "Fixture kit", "unit_price": 7.5}
    calls = [{"name": "search_manuals", "result": {"items": [
        {"manual": "Fixture", "section": "2.8", "title": "2.8 Fault Z19", "text": "Exact procedure. Keep isolated."},
        {"manual": "Fixture", "section": "2.9", "title": "2.9 Fault Z20", "text": "Other fault procedure."},
    ]}}, {"name": "find_part", "result": {"items": [part]}},
        {"name": "check_stock", "result": {**part, "as_of": "2026-02-01T22:30:00Z", "stock": [
            {"location": "DEPOT-C", "qty": 2}, {"location": "TRUCK-4", "qty": 0},
        ] if stock else []}}]
    return {"calls": calls, "question": "Fault Z19", "verified_visible_lines": verified_lines(calls, "Fault Z19")}


def test_layout_keeps_only_verified_procedure_deduplicates_parts_and_orders_stock():
    source = result()
    sections = build_floor_sections(source)
    assert len(sections["parts"]) == len(sections["procedures"]) == 1
    assert sections["parts"][0]["sources"] == ["find_part", "check_stock"]
    assert sections["procedures"][0]["text"] == source["calls"][0]["result"]["items"][0]["text"]
    assert [row["location"] for row in sections["stock"][0]["rows"]] == ["TRUCK-4", "DEPOT-C"]
    assert sections["stock"][0]["date"] == "2026-02-01"
    assert sections["notes"] == []


def test_layout_never_promotes_unverified_results_and_preserves_empty_stock_notice():
    source = result(stock=False)
    sections = build_floor_sections(source)
    assert sections["stock"] == []
    assert sections["notes"] == ["No stock rows returned for KIT-X. [check_stock]"]
    source["verified_visible_lines"] = []
    assert build_floor_sections(source) is None
