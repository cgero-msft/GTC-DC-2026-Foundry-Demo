"""Cloud presentation from this turn's decoded tool data, never laptop cache."""

from __future__ import annotations

import json
import logging
import re

from .floor_relevance import verified_lines

LOGGER = logging.getLogger(__name__)
_TITLE = re.compile(r"(?m)^#\s+([^\n]+)")
_SECTION = re.compile(r"(?m)^##\s+(\d+(?:\.\d+)*)\s+([^\n]+)")


def _json_value(value):
    for _ in range(3):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except ValueError:
            break
    return value


def tool_content(raw):
    """Remove a recognized MCP envelope; references are provenance, not tool text."""
    value = _json_value(raw)
    if not isinstance(value, dict):
        return value
    if value.get("kind") == "reference":
        return {"unavailable": "Reference metadata is not tool content."}
    wrapper = ("_meta" in value or "structuredContent" in value or "isError" in value
               or isinstance(value.get("content"), list) and any(
                   isinstance(part, dict) and "type" in part for part in value["content"]))
    if not wrapper:
        return value
    if value.get("isError") is not False or value.get("resultType") != "complete" or value.get("error"):
        LOGGER.warning("Hosted tool did not report completed content.")
        return {"unavailable": "Tool content was not reported successfully."}
    payloads = []
    for part in value.get("content", []):
        if not isinstance(part, dict) or part.get("type") != "text":
            continue
        item = _json_value(part.get("text"))
        if isinstance(item, dict) and item.get("kind") == "reference":
            continue
        payloads.append(item)
    structured = value.get("structuredContent")
    if structured is not None:
        if payloads and (len(payloads) != 1 or payloads[0] != structured):
            LOGGER.warning("Hosted structured content and text content disagree.")
            return {"unavailable": "Tool content is inconsistent; not displayed."}
        return structured
    if len(payloads) == 1:
        return payloads[0]
    if payloads:
        return payloads
    LOGGER.warning("Hosted tool envelope contains no displayable content.")
    return {"unavailable": "Not reported"}


def manual_sections(value, reference_sources=None):
    passages = []
    reference_sources = reference_sources or {}

    def collect(item):
        if isinstance(item, str):
            passages.append((item, None))
        elif isinstance(item, list):
            for entry in item:
                collect(entry)
        elif isinstance(item, dict) and isinstance(item.get("content"), str):
            passages.append((item["content"], reference_sources.get(str(item.get("ref_id")))))

    collect(value)
    titles_by_source = {}
    for passage, source in passages:
        if source is not None:
            titles_by_source.setdefault(source, set()).update(title.strip() for title in _TITLE.findall(passage))
    sections, conflicts = {}, set()
    for passage, source in passages:
        own_titles = _TITLE.findall(passage)
        linked_titles = titles_by_source.get(source, set())
        if len(linked_titles) > 1:
            LOGGER.warning("Retrieved document titles are inconsistent; sections were not attributed.")
            continue
        manual = own_titles[0].strip() if len(set(own_titles)) == 1 else next(iter(linked_titles)) if len(linked_titles) == 1 else None
        if not manual:
            LOGGER.warning("Untitled retrieved sections have no unambiguous linked document title.")
            continue
        headings = list(_SECTION.finditer(passage))
        for index, heading in enumerate(headings):
            section, title = heading.groups()
            end = headings[index + 1].start() if index + 1 < len(headings) else len(passage)
            text = passage[heading.end():end].strip()
            if not text:
                continue
            key = manual, section
            row = {"manual": manual, "section": section, "title": section + " " + title.strip(), "text": text}
            previous = sections.get(key)
            if previous is not None and previous["text"] != text:
                if previous["text"].startswith(text):
                    continue
                if not text.startswith(previous["text"]):
                    conflicts.add(key)
            sections[key] = row
    if conflicts:
        LOGGER.warning("Conflicting retrieved manual sections were not displayed.")
    return [row for key, row in sections.items() if key not in conflicts]


def retrieved_sections(raw):
    value = _json_value(raw)
    references = {}
    if isinstance(value, dict):
        for part in value.get("content", []):
            if not isinstance(part, dict) or part.get("type") != "text":
                continue
            record = _json_value(part.get("text"))
            if isinstance(record, dict) and record.get("kind") == "reference" and isinstance(record.get("uri"), str):
                identity = str(record.get("ref_id"))
                if identity in references and references[identity] != record["uri"]:
                    LOGGER.warning("Retrieved reference identity changed; sections were not attributed.")
                    return []
                references[identity] = record["uri"]
    return manual_sections(tool_content(raw), references)


def display_tool_result(name, raw):
    value = tool_content(raw)
    if name.rsplit("___", 1)[-1] == "knowledge_base_retrieve":
        items = retrieved_sections(raw)
        return {"items": items} if items else {"unavailable": "Retrieved manual sections were not reported in a supported format."}
    return value


def _part(value):
    return (isinstance(value, dict)
            and all(isinstance(value.get(key), str) and value[key] for key in ("part_number", "description"))
            and type(value.get("unit_price")) in (int, float))


def hosted_presentation(result, observed_calls, question):
    canonical = []
    for call in observed_calls:
        name = call["name"].rsplit("___", 1)[-1]
        value = tool_content(call.get("result"))
        if name == "knowledge_base_retrieve":
            items = retrieved_sections(call.get("result"))
            if items:
                canonical.append({"name": "search_manuals", "result": {"items": items}})
        elif name == "check_stock":
            if (_part(value) and isinstance(value.get("as_of"), str)
                    and isinstance(value.get("stock"), list) and all(
                        isinstance(row, dict) and isinstance(row.get("location"), str)
                        and type(row.get("qty")) is int for row in value["stock"])):
                canonical.append({"name": name, "result": value})
            else:
                LOGGER.warning("Hosted stock content does not match the shared display schema.")
        elif name == "find_part":
            items = value.get("items") if isinstance(value, dict) else value if isinstance(value, list) else None
            if isinstance(items, list) and all(_part(row) for row in items):
                canonical.append({"name": name, "result": {"items": items}})
    lines = verified_lines(canonical, question)
    return {**result, "question": question, "calls": canonical,
            "answer": "\n".join(lines) if lines else "Not reported",
            "verified_visible_lines": lines, "mechanics_pass": bool(lines and observed_calls),
            "procedure_source": "current_turn_retrieved_manual_code_extract",
            "model_text_shown": "", "summary": {"enabled": False}}
