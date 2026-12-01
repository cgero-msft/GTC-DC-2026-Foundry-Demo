"""Floor display and V33 evidence checks, without model or network dependencies.

Model prose validation is deliberately extractive: exact returned passages or
code-rendered facts only. It does not validate paraphrases or calculated claims.
Snapshot metadata selects expectations; only current-turn tool results supply
displayed facts. Unfiltered calls remain the caller's audit record.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path


def _contains(text, phrase):
    return bool(re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", text, re.IGNORECASE))


def fault_codes(text, known_codes=()):
    """Extract labelled identifiers or exact source labels, not arbitrary numbers."""
    labels = re.findall(
        r"\b(?:fault|error|alarm)(?:\s+code)?\s*[:#-]?\s*"
        r"([a-z][a-z0-9]*(?:[-_][a-z0-9]+)*)\b", text, re.IGNORECASE,
    )
    labels.extend(code for code in known_codes if _contains(text, code))
    return tuple(dict.fromkeys(code.upper() for code in labels if any(c.isdigit() for c in code)))


def relevant_manuals(items, question=""):
    """Use procedure labels, not incidental references to a fault in another section."""
    codes = set(fault_codes(
        question, (code for item in items for code in fault_codes(item["title"])),
    ))
    if not codes:
        return list(items)
    selected = []
    for item in items:
        labels = set(fault_codes(item["title"]))
        if labels & codes or (not labels and any(_contains(item["title"], c) for c in codes)):
            selected.append(item)
    return selected


def qualify_manual_arguments(arguments, question):
    """Narrow a dropped/broad query to fault identifiers actually in the question.

    The manual backend combines search words with OR, so appending a fault to a
    broad equipment query does not narrow it. The caller must capture both forms.
    Invalid model arguments are left to the existing backend's validation.
    """
    effective = dict(arguments)
    codes = fault_codes(question)
    if codes and isinstance(arguments.get("query"), str) and arguments["query"].strip():
        from .manuals import _query

        _query(arguments["query"])
        effective["query"] = " ".join(codes)
    return effective


def _completed(calls, name):
    return [call for call in calls if call.get("name") == name and not call.get("error")
            and isinstance(call.get("result"), dict)]


def verified_lines(calls, question=""):
    """Render current results; fault questions show only the requested procedure."""
    lines = []
    for call in calls:
        result = call.get("result")
        if not isinstance(result, dict) or call.get("error"):
            continue
        name = call.get("name")
        if name == "search_manuals":
            items = relevant_manuals(result["items"], question)
            lines.extend(f"{i['text']} [{i['manual']} §{i['section']}]" for i in items)
            if not result["items"]:
                lines.append("No matching manual sections returned. [search_manuals]")
            elif not items:
                lines.append("No question-relevant manual procedure returned. [search_manuals]")
        elif name == "find_part":
            for item in result["items"]:
                lines.append(
                    f"Part: {item['part_number']} — {item['description']}; "
                    f"unit price: {item['unit_price']} [find_part]"
                )
            if not result["items"]:
                lines.append("No matching parts returned. [find_part]")
        elif name == "check_stock":
            lines.append(
                f"Part: {result['part_number']} — {result['description']}; "
                f"unit price: {result['unit_price']} [check_stock]"
            )
            for row in result["stock"]:
                lines.append(
                    f"Stock: {result['part_number']} at {row['location']}: {row['qty']} "
                    f"[check_stock; snapshot {result['as_of']}]"
                )
            if not result["stock"]:
                lines.append(f"No stock rows returned for {result['part_number']}. [check_stock]")
    return list(dict.fromkeys(lines))


def model_text_is_grounded(calls, text, question=""):
    """Accept empty text or exact extracts, including grounded nonempty sentences.

    This is not a general entailment, paraphrase, arithmetic, or safety checker.
    """
    if not isinstance(text, str):
        return False
    if not text.strip():
        return True
    extracts = set(verified_lines(calls, question))
    for call in _completed(calls, "search_manuals"):
        for item in relevant_manuals(call["result"]["items"], question):
            passage = item["text"].strip()
            extracts.add(passage)
            extracts.update(line.strip() for line in passage.splitlines() if line.strip())
            extracts.update(re.split(r"(?<=[.!?])\s+(?=[A-Z])", passage))
    if text.strip() in extracts:
        return True
    return all(line.strip() in extracts for line in text.splitlines() if line.strip())


def _grade(reasons):
    return {"status": "not_met" if reasons else "pass", "reasons": reasons}


def _display_check(result):
    from .floor_summary import validate_summary

    calls = result.get("calls", [])
    supported = verified_lines(calls)
    visible = result.get("verified_visible_lines", [])
    model_text = result.get("model_text_shown", "")
    reasons = []
    if not visible or any(line not in supported for line in visible):
        reasons.append("Displayed verified lines are absent or not current-turn tool results.")
    if not model_text_is_grounded(calls, model_text):
        reasons.append("Displayed model text is not an exact current-result extract.")
    expected_answer = "\n".join([*visible, *([model_text] if model_text else [])])
    if result.get("answer") != expected_answer:
        reasons.append("Actual answer differs from the checked displayed lines and model text.")
    summary = result.get("summary")
    if isinstance(summary, dict):
        checked = validate_summary(calls, summary.get("text_shown", ""), result.get("question", ""))
        if not checked["valid"]:
            reasons.append("Displayed summary fails current-turn validation: " + checked["reason"])
    return _grade(reasons)


def _snapshot_expectations(snapshot, question):
    """Resolve procedure, associated catalog part, and truck rows from frozen data."""
    snapshot = Path(snapshot).resolve()
    codes = fault_codes(question)
    with closing(sqlite3.connect(
        (snapshot / "manuals.db").as_uri() + "?mode=ro", uri=True, timeout=2,
    )) as db:
        db.row_factory = sqlite3.Row
        if not codes:
            codes = fault_codes(question, (
                code for row in db.execute("SELECT title FROM manuals")
                for code in fault_codes(row["title"])
            ))
        if not codes:
            return {"applicable": False, "reasons": []}
        conditions = " OR ".join("instr(lower(title), ?) > 0" for _ in codes)
        manuals = [dict(row) for row in db.execute(
            "SELECT manual, section, title, text FROM manuals WHERE " + conditions,
            tuple(code.casefold() for code in codes),
        )]
    manuals = relevant_manuals(manuals, question)
    with closing(sqlite3.connect(
        (snapshot / "field.db").as_uri() + "?mode=ro", uri=True, timeout=2,
    )) as db:
        db.row_factory = sqlite3.Row
        assets = [dict(row) for row in db.execute("SELECT asset_id, name, model, manual FROM assets")]
        mentioned = [asset for asset in assets if any(
            _contains(question, str(asset[key])) for key in ("asset_id", "name", "model")
        )]
        if mentioned:
            manuals = [item for item in manuals if item["manual"] in {
                asset["manual"] for asset in mentioned
            }]
        if len(manuals) != 1:
            return {"reasons": ["Question does not resolve to one frozen fault procedure."]}
        procedure = manuals[0]
        models = [asset["model"] for asset in assets if asset["manual"] == procedure["manual"]]
        parts = [dict(row) for row in db.execute("SELECT part_number, description, fits FROM parts")]
        associated = [part for part in parts if any(
            model.casefold() == part["fits"].casefold()
            or model.casefold().endswith(" " + part["fits"].casefold()) for model in models
        ) and (
            _contains(procedure["text"], part["part_number"])
            or _contains(procedure["text"], part["description"].split(",")[0].strip())
        )]
        words = set(re.findall(r"\w+", question.casefold())) - {
            "a", "an", "the", "is", "on", "of", "for", "and", "do", "we", "have", "what", "s",
        }
        scores = [len(words & set(re.findall(r"\w+", part["description"].casefold())))
                  for part in associated]
        if scores and max(scores):
            associated = [part for part, score in zip(associated, scores, strict=True)
                          if score == max(scores)]
        if len(associated) != 1:
            return {"reasons": ["Procedure/catalog association does not resolve one requested part."]}
        part = associated[0]
        rows = [dict(row) for row in db.execute(
            "SELECT location, qty FROM stock WHERE part_number = ?", (part["part_number"],),
        ) if "truck" in re.findall(r"\w+", row["location"].replace("_", " ").casefold())]
        requested = re.findall(r"\btruck\s*[-_#]?\s*(\d+)\b", question, re.IGNORECASE)
        if requested:
            rows = [row for row in rows if any(
                re.findall(r"\d+", row["location"]) == [number] for number in requested
            )]
    if not rows:
        return {"reasons": ["No frozen stock rows resolve the requested truck location."]}
    return {"procedure": procedure, "part_number": part["part_number"], "stock": rows,
            "reasons": []}


def _native_stock_call(result, call):
    arguments = call.get("arguments", {})
    effective = call.get("effective_arguments", arguments)
    if arguments.get("part_number") != call["result"].get("part_number") or effective != arguments:
        return False
    for native in result.get("native_tool_calls", []):
        function = native.get("function", {})
        if function.get("name") != "check_stock":
            continue
        try:
            raw = function.get("arguments", "{}")
            requested = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        if isinstance(requested, dict) and requested.get("part_number") == arguments.get(
            "part_number"
        ) and requested.get("locations") == arguments.get("locations"):
            return True
    return False


def evaluate_relevance(result, snapshot, question):
    """Return independent F2a/F2b statuses and source-derived expectations.

    F2a checks provenance against all current results, regardless of relevance.
    Rendering remains question-aware; F2b separately checks the requested answer.

    F2b applies to fault-procedure plus truck questions. An unspecified truck is
    not assigned an invented ID: a real frozen truck row must be visible. A native
    check_stock dispatch with matching arguments/results is required. Snapshot
    access is read-only and failures are explicit, never success-shaped defaults.
    """
    f2a = _display_check(result)
    not_applicable = {"status": "not_applicable", "reasons": [
        "This question does not request both a source-labelled fault procedure and truck stock.",
    ]}
    if not re.search(r"\btruck\b", question, re.IGNORECASE):
        return {"F2a": f2a, "F2b": not_applicable}
    try:
        expected = _snapshot_expectations(snapshot, question)
    except (OSError, sqlite3.Error, ValueError) as exc:
        return {"F2a": f2a, "F2b": _grade([
            f"Frozen source resolution failed ({type(exc).__name__}): {exc}",
        ])}
    if expected.get("applicable") is False:
        return {"F2a": f2a, "F2b": not_applicable}
    reasons = list(expected["reasons"])
    if reasons:
        return {"F2a": f2a, "F2b": _grade(reasons)}
    procedure = expected["procedure"]
    visible = result.get("verified_visible_lines", [])
    procedure_line = f"{procedure['text']} [{procedure['manual']} §{procedure['section']}]"
    manual_calls = _completed(result.get("calls", []), "search_manuals")
    if procedure_line not in visible or not any(
        procedure in call["result"]["items"] for call in manual_calls
    ):
        reasons.append("The frozen fault procedure is not displayed from a current manual result.")
    for call in manual_calls:
        for item in call["result"]["items"]:
            line = f"{item['text']} [{item['manual']} §{item['section']}]"
            if item != procedure and line in visible:
                reasons.append("Another manual procedure/section is displayed for the fault question.")
    real_stock = [call for call in _completed(result.get("calls", []), "check_stock")
                  if call["result"].get("part_number") == expected["part_number"]
                  and _native_stock_call(result, call)]
    matched_stock = [row for row in expected["stock"] if any(
        row in call["result"].get("stock", []) and (
            f"Stock: {expected['part_number']} at {row['location']}: {row['qty']} "
            f"[check_stock; snapshot {call['result']['as_of']}]"
        ) in visible for call in real_stock
    )]
    if not matched_stock:
        reasons.append("No displayed native truck stock result for the procedure-associated part.")
    return {"F2a": f2a, "F2b": {**_grade(reasons), "expected": expected}}
