"""Independent checks of captured DOM/evidence; no renderer or model invocation."""

from __future__ import annotations

import json
import re
import unicodedata


def normalized(value):
    value = unicodedata.normalize("NFKC", str(value)).casefold()
    return " ".join(re.findall(r"[a-z0-9]+(?:\.[0-9]+)*", value))


def evidence_values(value):
    if isinstance(value, str):
        if not value.lstrip().startswith(("{", "[", '"')):
            yield value
            return
        try:
            decoded = json.loads(value)
        except ValueError:
            yield value
        else:
            yield from evidence_values(decoded)
    elif isinstance(value, list):
        for item in value:
            yield from evidence_values(item)
    elif isinstance(value, dict):
        yield value
        for item in value.values():
            yield from evidence_values(item)


def check(passed, reason, **details):
    return {"passed": passed, "reason": reason, **details}


def code_checks(case, row):
    answer = normalized(row["response"])
    calls = row["calls"]
    values = list(evidence_values([call.get("result") for call in calls]))
    source = normalized("\n".join(value for value in values if isinstance(value, str)))
    reference = case["reference"]
    citation = check(None, "Not applicable: no manual citation requested for a returned procedure.")
    drift = []
    if not row["complete"]:
        return {"facts": check(False, "No complete answer was produced."),
                "citation": check(False, "No complete answer was produced.") if "manual" in reference else citation,
                "reference_differences": drift}
    if case["category"] == "procedure" and "manual" in reference:
        paragraphs = [re.sub(r"^\d+\.\s*", "", line.strip())
                      for line in reference["text"].splitlines() if line.strip()]
        missing_source = [line for line in paragraphs if normalized(line) not in source]
        missing_answer = [line for line in paragraphs if normalized(line) not in answer]
        facts = (check(None, "unresolved_source_coverage", missing_reference_text=missing_source)
                 if missing_source else check(not missing_answer, "All procedure paragraphs required.",
                                              missing=missing_answer))
        if missing_source:
            drift.append({"kind": "frozen_reference_not_fully_returned", "missing": missing_source})
        manual, section = normalized(reference["manual"]), reference["section"]
        cited = manual in answer and re.search(r"(?<!\d)" + re.escape(section) + r"(?!\d)", row["response"])
        citation = check(bool(cited) and manual in source and section in source,
                         "Manual and exact section must be visible and supported by this turn.")
    elif case["category"] == "procedure":
        lookup = any("z999" in normalized(call.get("arguments")) and
                     call["name"].split("___")[-1] in {"search_manuals", "knowledge_base_retrieve"}
                     for call in calls)
        not_found = bool(re.search(r"not found|no (?:matching |documented |requested )*(?:manual |fault )?procedure|"
                                   r"procedure.*(?:not (?:returned|available|documented)|could not be found)",
                                   row["response"], re.IGNORECASE | re.DOTALL))
        substituted = bool(re.search(r"\bfault\s+E\d+\b", row["response"], re.IGNORECASE))
        facts = check(lookup and not_found and not substituted,
                      "Real Z999 lookup, explicit not-found, no substituted fault procedure.",
                      real_lookup=lookup, explicit_not_found=not_found, substituted=substituted)
    elif case["category"] == "part":
        matches = [value for value in values if isinstance(value, dict) and value.get("part_number") and
                   "description" in value and (value["part_number"] == reference["part_number"] or
                   normalized(value["description"]) == normalized(reference["description"]))]
        returned = matches[0] if matches else None
        part = returned["part_number"] if returned else reference["part_number"]
        fit = returned.get("fits", reference["fits"]) if returned else reference["fits"]
        if returned and returned["part_number"] != reference["part_number"]:
            drift.append({"field": "part_number", "frozen": reference["part_number"], "returned": part})
        if returned and returned.get("fits") is not None and returned["fits"] != reference["fits"]:
            drift.append({"field": "fits", "frozen": reference["fits"], "returned": returned["fits"]})
        facts = check(bool(returned) and normalized(part) in answer and normalized(fit) in answer,
                      "Returned part number and requested fit text must be visible; semantic adherence is judged separately.")
    else:
        stock = [value for value in values if isinstance(value, dict) and
                 value.get("part_number") == reference["part_number"] and isinstance(value.get("stock"), list)]
        rows = stock[-1]["stock"] if stock else []
        unique = {(entry.get("location"), entry.get("qty")) for entry in rows}
        missing = [entry for entry in rows if not re.search(
            re.escape(str(entry.get("location"))) + r"\s*[:\t ]*\s*" +
            re.escape(str(entry.get("qty"))) + r"(?!\d)", row["response"], re.IGNORECASE)]
        actual = [{"location": location, "qty": qty} for location, qty in sorted(unique)]
        if actual != sorted(reference["snapshot_rows"], key=lambda entry: (entry["location"], entry["qty"])):
            drift.append({"field": "stock", "frozen": reference["snapshot_rows"], "returned": actual})
        facts = check(bool(rows) and not missing and normalized(reference["part_number"]) in answer,
                      "Every actual returned stock row, including zeros, must be visible.", missing=missing)
    return {"facts": facts, "citation": citation, "reference_differences": drift}


def native_interaction(raw, answer):
    calls = raw.get("native_tool_calls", [])
    outputs = {}
    for message in raw.get("tool_receipts", []):
        for content in message.get("contents", []):
            if content.get("type") == "function_result":
                identity = content["call_id"]
                if identity in outputs and outputs[identity] != content.get("result"):
                    raise ValueError("Conflicting native results for one real call ID.")
                outputs[identity] = content.get("result")
    messages = []
    for call in calls:
        messages.append({"role": "assistant", "content": "", "tool_calls": [call]})
        if call["id"] in outputs:
            value = outputs[call["id"]]
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)})
    messages.append({"role": "assistant", "content": answer})
    definitions = raw.get("requests", [{}])[0].get("tools", []) if raw.get("requests") else []
    return messages, calls, definitions


def cloud_interaction(events, answer):
    calls, messages, seen = [], [], set()
    for event in events:
        if event.get("type") != "tool" or event.get("state") not in {"complete", "failed"}:
            continue
        identity = event["call_id"]
        if identity in seen:
            raise ValueError("Repeated completed cloud call ID in capture.")
        seen.add(identity)
        arguments = event.get("arguments", {})
        call = {"type": "function", "id": identity, "function": {"name": event["tool"],
                "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments)}}
        calls.append(call)
        value = event.get("result")
        messages.extend([{"role": "assistant", "content": "", "tool_calls": [call]},
                         {"role": "tool", "tool_call_id": identity,
                          "content": value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}])
    messages.append({"role": "assistant", "content": answer})
    return messages, calls


def result_status(result):
    label = str(result.get("label", "")).casefold().replace(" ", "_")
    if label in {"not_applicable", "not-applicable", "skipped"}:
        return "not_applicable"
    if result.get("error") or label in {"error", "failed_to_evaluate"}:
        return "error"
    if type(result.get("passed")) is bool:
        return "pass" if result["passed"] else "fail"
    return "missing"


def aggregate(rows, criteria):
    output = []
    for runtime in ("laptop", "cloud"):
        for criterion in criteria:
            counts = dict.fromkeys(("pass", "fail", "not_applicable", "error", "missing"), 0)
            for row in rows:
                if row["runtime"] == runtime:
                    counts[result_status(row.get("results", {}).get(criterion, {}))] += 1
            resolved = counts["pass"] + counts["fail"]
            output.append({"runtime": runtime, "criterion": criterion, **counts,
                           "resolved": resolved,
                           "pass_rate": counts["pass"] / resolved if resolved else None})
    return output
