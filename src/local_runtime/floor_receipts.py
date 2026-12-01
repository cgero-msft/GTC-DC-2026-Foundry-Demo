"""Source-only bonus renderer; it never invokes a tool, queues or syncs an action."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path


def queued_order_receipt(result: dict, arguments: dict, outbox_path: Path) -> dict:
    from pydantic import ValidationError

    from mcp_servers.common.models import OrderPartsArgs

    def unverified(reason):
        return {"lines": [], "warnings": [reason]}

    if not isinstance(result, dict) or result.get("status") != "queued":
        return unverified("No queued order receipt was returned; other verified lines remain available.")
    identifier = result.get("outbox_id")
    if not isinstance(identifier, str) or not identifier:
        return unverified("The queued order identity is missing; receipt text was not shown.")
    try:
        request = OrderPartsArgs.model_validate(arguments).model_dump(mode="json")
        request.pop("idempotency_key")
        with closing(sqlite3.connect(Path(outbox_path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM outbox WHERE outbox_id = ?", (identifier,)).fetchone()
        if (
            row is None or row["kind"] != "order_parts" or row["status"] != "queued"
            or row["attempts"] != 0 or row["result"] is not None
            or json.loads(row["payload"]) != request
        ):
            return unverified("The queued order does not match the durable row; receipt text was not shown.")
    except (ValidationError, sqlite3.Error, OSError, ValueError):
        return unverified("The order receipt could not be verified; other verified lines remain available.")
    return {"lines": [f"Queued order request; outbox {identifier}. Not sent."], "warnings": []}
