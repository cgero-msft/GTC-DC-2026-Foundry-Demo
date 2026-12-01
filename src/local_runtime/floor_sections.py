"""Structured presentation of already-verified current-turn tool facts."""

from __future__ import annotations

from datetime import datetime

from .floor_relevance import verified_lines


def build_floor_sections(result: dict) -> dict | None:
    approved = set(result.get("verified_visible_lines", []))
    question = result.get("question", "")
    procedures, parts, stocks = {}, {}, {}
    represented = set()

    def matching(call, payload):
        return approved.intersection(verified_lines([{**call, "result": payload}], question))

    def part(item, lines, source):
        if not any(line.startswith("Part: ") for line in lines):
            return
        represented.update(line for line in lines if line.startswith("Part: "))
        key = item["part_number"]
        if key not in parts:
            parts[key] = {field: item[field] for field in ("part_number", "description", "unit_price")}
            parts[key]["sources"] = []
        if source not in parts[key]["sources"]:
            parts[key]["sources"].append(source)

    for call in result.get("calls", []):
        payload = call.get("result")
        if not isinstance(payload, dict) or call.get("error"):
            continue
        name = call.get("name")
        if name == "search_manuals":
            for item in payload["items"]:
                lines = matching(call, {"items": [item]})
                if f"{item['text']} [{item['manual']} \N{SECTION SIGN}{item['section']}]" in lines:
                    procedures.setdefault((item["manual"], item["section"]), dict(item))
                    represented.update(lines)
        elif name == "find_part":
            for item in payload["items"]:
                part(item, matching(call, {"items": [item]}), name)
        elif name == "check_stock":
            part(payload, matching(call, payload), name)
            key = (payload["part_number"], payload["as_of"])
            for row in payload["stock"]:
                lines = matching(call, {**payload, "stock": [row]})
                if not any(line.startswith("Stock: ") for line in lines):
                    continue
                represented.update(line for line in lines if line.startswith("Stock: "))
                if key not in stocks:
                    try:
                        date = datetime.fromisoformat(payload["as_of"]).date().isoformat()
                    except ValueError:
                        date = None
                    stocks[key] = {"part_number": payload["part_number"], "description": payload["description"],
                                   "date": date, "source": name, "rows": []}
                if row not in stocks[key]["rows"]:
                    stocks[key]["rows"].append(dict(row))
    for stock in stocks.values():
        stock["rows"].sort(key=lambda row: (0 if row["location"].upper().startswith("TRUCK") else 1,
                                           row["location"]))
    if not (procedures or parts or stocks):
        return None
    return {"procedures": list(procedures.values()), "parts": list(parts.values()), "stock": list(stocks.values()),
            "notes": [line for line in result.get("verified_visible_lines", []) if line not in represented]}
