import json
import sqlite3

from local_runtime.floor_receipts import queued_order_receipt
from local_runtime.outbox import enqueue, ensure_schema


def test_bonus_receipt_uses_real_durable_queue_and_rejects_mismatched_target(tmp_path):
    path = tmp_path / "outbox.db"
    arguments = {"part_number": "SYNTHETIC-KIT", "qty": 1, "deliver_to": "SYNTHETIC-TRUCK",
                 "reason": "Synthetic test request", "idempotency_key": "synthetic-order-key"}
    with sqlite3.connect(path) as db:
        ensure_schema(db)
        db.execute("BEGIN")
        identifier = enqueue(db, "order_parts", arguments)
        db.commit()
    result = {"status": "queued", "outbox_id": identifier}
    displayed = queued_order_receipt(result, arguments, path)
    assert displayed["lines"] == [f"Queued order request; outbox {identifier}. Not sent."]
    assert not displayed["warnings"]
    assert queued_order_receipt(result, {**arguments, "qty": 2}, path)["lines"] == []
    with sqlite3.connect(path) as db:
        db.execute("UPDATE outbox SET status='done', result=?", (json.dumps({"status": "placed"}),))
    assert queued_order_receipt(result, arguments, path)["lines"] == []


def test_unverified_receipt_is_a_warning_not_a_whole_answer_refusal(tmp_path):
    result = queued_order_receipt({"status": "queued", "outbox_id": "missing"}, {}, tmp_path / "absent.db")
    assert result["lines"] == []
    assert result["warnings"]
    assert not (tmp_path / "absent.db").exists()
