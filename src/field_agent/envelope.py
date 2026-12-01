"""Pure citation metadata; callers supply trusted manual/section identities."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping

SectionIndex = Mapping[str, Collection[str]]
_BRACKET = re.compile(r"\[([^\[\]\r\n]*)\]")
_FULL = re.compile(r"(?P<manual>[^§]+?)\s+§(?P<section>[0-9]+\.[0-9]+)")
_SHORT = re.compile(r"§(?P<section>[0-9]+\.[0-9]+)")
_HEADING = re.compile(r"^## ([0-9]+\.[0-9]+)(?=\s|$)", re.MULTILINE)


def manual_heading_sections(text: str) -> frozenset[str]:
    """Extract exact section identities from an already trusted manual passage."""
    return frozenset(_HEADING.findall(text))


def resolve_citations(answer: str, section_index: SectionIndex) -> list[dict]:
    """Resolve each section marker within this answer, without rewriting its text.

    An untrusted or malformed full marker clears the antecedent: a later short
    marker cannot silently borrow a more convenient earlier manual.
    """
    citations = []
    preceding_manual = None
    for marker in _BRACKET.finditer(answer):
        body = marker[1]
        short = _SHORT.fullmatch(body)
        full = _FULL.fullmatch(body)
        manual, section, form = None, None, "unresolved"
        if short:
            section = short["section"]
            if preceding_manual is not None:
                manual = preceding_manual
                if section in set(section_index.get(manual, ())):
                    form = "short_resolved"
        elif full:
            manual, section = full["manual"], full["section"]
            if section in set(section_index.get(manual, ())):
                form = "full"
                preceding_manual = manual
            else:
                preceding_manual = None
        elif "§" in body and body.split("§", 1)[0].strip():
            preceding_manual = None
        citations.append({"manual": manual, "section": section, "form": form})
    return citations


def citation_counts(citations: Collection[dict]) -> dict[str, int]:
    return {
        form: sum(item["form"] == form for item in citations)
        for form in ("full", "short_resolved", "unresolved")
    }


def citation_envelope(answer: str, section_index: SectionIndex) -> dict:
    citations = resolve_citations(answer, section_index)
    return {"citation_markers": citations, "citation_form_counts": citation_counts(citations)}
