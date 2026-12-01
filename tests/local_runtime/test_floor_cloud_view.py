"""Both paths render their own facts; no model, snapshot or Azure I/O."""

import json

from local_runtime.floor_cloud_view import display_tool_result, hosted_presentation, tool_content
from local_runtime.floor_sections import build_floor_sections


def envelope(value):
    return json.dumps({"_meta": {"connection": "private-connection"}, "isError": False,
                       "resultType": "complete", "structuredContent": value,
                       "content": [{"type": "text", "text": json.dumps(value)}]})


def manual():
    passage = "# Synthetic Manual\n\n## 2.7 Fault Z18\nOther procedure.\n\n## 2.8 Fault Z19\n**Isolate** the fixture.\n1. Read the actual procedure."
    return json.dumps({"isError": False, "resultType": "complete", "_meta": {"server_url": "private-server"},
        "content": [{"type": "text", "text": json.dumps([{"ref_id": 0, "content": passage}])},
                    {"type": "text", "text": json.dumps({"kind": "reference", "ref_id": 0,
                                                          "uri": "https://private-storage/manual.md"})}]})


def stock(date="2026-10-30", qty=2):
    return {"part_number": "KIT-X", "description": "Fixture kit", "unit_price": 12,
            "stock": [{"location": "DEPOT-C", "qty": qty}, {"location": "TRUCK-4", "qty": 0}], "as_of": date}


def test_hosted_answer_uses_current_cloud_receipts_and_shared_stock_order_not_model_prose(monkeypatch):
    import sqlite3

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("Laptop cache was read")))
    calls = [{"name": "knowledge___knowledge_base_retrieve", "result": manual()},
             {"name": "parts___check_stock", "result": envelope(stock())}]
    value = hosted_presentation({"runtime": "CLOUD", "answer": "**Invented model prose**"}, calls, "Fault Z19 procedure and kit stock")
    sections = build_floor_sections(value)
    assert len(sections["procedures"]) == 1 and sections["procedures"][0]["section"] == "2.8"
    assert "Isolate" in sections["procedures"][0]["text"] and "Other procedure" not in value["answer"]
    assert "Invented model prose" not in value["answer"]
    assert sections["stock"][0]["date"] == "2026-10-30"
    assert sections["stock"][0]["rows"] == [{"location": "TRUCK-4", "qty": 0}, {"location": "DEPOT-C", "qty": 2}]
    assert sections["parts"][0]["unit_price"] == 12
    assert value["model_text_shown"] == "" and value["mechanics_pass"] is True


def test_native_and_cloud_share_structure_but_never_copy_dates_or_quantities():
    cloud = hosted_presentation({"runtime": "CLOUD"}, [{"name": "parts___check_stock", "result": envelope(stock())}], "Check KIT-X stock")
    local = {"question": "Check KIT-X stock", "calls": [{"name": "check_stock", "result": stock("2026-11-17", 9)}]}
    from local_runtime.floor_relevance import verified_lines

    local["verified_visible_lines"] = verified_lines(local["calls"], local["question"])
    a, b = build_floor_sections(cloud), build_floor_sections(local)
    assert a.keys() == b.keys()
    assert a["stock"][0]["date"] == "2026-10-30" and b["stock"][0]["date"] == "2026-11-17"
    assert a["stock"][0]["rows"][-1]["qty"] == 2 and b["stock"][0]["rows"][-1]["qty"] == 9


def test_tool_display_decodes_business_data_and_omits_reference_transport_metadata():
    assert display_tool_result("parts___check_stock", envelope(stock())) == stock()
    shown = json.dumps(display_tool_result("knowledge___knowledge_base_retrieve", manual()))
    assert "Synthetic Manual" in shown and "2.8" in shown
    assert not any(word in shown for word in ("private-storage", "ref_id", "_meta", "server_url"))


def test_inconsistent_or_failed_envelopes_do_not_promote_facts(caplog):
    invalid = json.loads(envelope(stock()))
    invalid["structuredContent"]["stock"][0]["qty"] = 999
    assert "inconsistent" in tool_content(invalid)["unavailable"]
    failed = json.loads(envelope(stock()))
    failed["isError"] = True
    value = hosted_presentation({"runtime": "CLOUD", "answer": "Must not be shown"},
        [{"name": "parts___check_stock", "result": failed}], "Check stock")
    assert value["answer"] == "Not reported" and value["mechanics_pass"] is False
    assert caplog.records


def test_malformed_envelope_never_displays_hidden_metadata_as_tool_content():
    value = {"_meta": {"server_url": "private-server"}, "content": [], "structuredContent": stock()}
    assert "unavailable" in tool_content(value)
    assert "private-server" not in json.dumps(tool_content(value))


def test_untitled_retrieval_chunk_uses_only_its_linked_document_title():
    passages = [{"ref_id": 0, "content": "# Source A\n\n## 1.0 Fault Z18\nSource A procedure."},
                {"ref_id": 1, "content": "## 2.8 Fault Z19\nUntitled chunk procedure."}]

    def result(second_uri):
        return json.dumps({"isError": False, "resultType": "complete", "content": [
            {"type": "text", "text": json.dumps(passages)},
            {"type": "text", "text": json.dumps({"kind": "reference", "ref_id": 0, "uri": "https://source/a"})},
            {"type": "text", "text": json.dumps({"kind": "reference", "ref_id": 1, "uri": second_uri})},
        ]})

    unrelated = hosted_presentation({"runtime": "CLOUD"},
        [{"name": "knowledge___knowledge_base_retrieve", "result": result("https://source/b")}], "Fault Z19")
    assert build_floor_sections(unrelated) is None
    linked = hosted_presentation({"runtime": "CLOUD"},
        [{"name": "knowledge___knowledge_base_retrieve", "result": result("https://source/a")}], "Fault Z19")
    assert build_floor_sections(linked)["procedures"][0]["manual"] == "Source A"
    assert "Untitled chunk procedure" in linked["answer"]
