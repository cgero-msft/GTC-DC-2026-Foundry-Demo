"""Read-only search of an explicitly prepared canonical manual snapshot."""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MAX_QUERY_BYTES = 512
MAX_TOP_K = 8
MAX_SNIPPET_BYTES = 1536


class LocalToolError(RuntimeError):
    """Safe offline error suitable for a tool response."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def local_path(path: Path, *, directory: bool = False) -> Path:
    """Accept only absolute, non-linked paths inside this repository."""
    outputs = PROJECT_ROOT
    candidate = Path(path)
    try:
        if outputs is None or not candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError
        if any(
            component.is_symlink() or component.is_junction()
            for component in (candidate, *candidate.parents)
        ):
            raise ValueError
        # Resolve the directory, not a SQLite file another tool may be creating.
        resolved = candidate.parent.resolve() / candidate.name
        resolved.relative_to(outputs)
        if directory and resolved.exists() and not resolved.is_dir():
            raise ValueError
    except (OSError, ValueError, RuntimeError):
        raise LocalToolError(
            "invalid_configuration", "Local paths must remain unlinked inside this repository."
        ) from None
    return resolved


def local_data_directory() -> Path:
    return local_path(
        Path(os.environ.get("LOCAL_DATA_DIR", PROJECT_ROOT / "data" / "cache")),
        directory=True,
    )


def manuals_database() -> Path:
    return local_path(local_data_directory() / "manuals.db")


def _query(value: object) -> str:
    if not isinstance(value, str):
        raise LocalToolError("invalid_arguments", "query must be bounded, nonempty text.")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        raise LocalToolError("invalid_arguments", "query must contain valid Unicode.") from None
    terms = re.findall(r"\w+", value, flags=re.UNICODE)
    if (
        not encoded
        or len(encoded) > MAX_QUERY_BYTES
        or not terms
        or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value)
    ):
        raise LocalToolError("invalid_arguments", "query must be bounded, nonempty text.")
    # Literal token quoting disallows user SQL and FTS operators alike.
    return " OR ".join(f'"{term}"' for term in dict.fromkeys(terms))


def search_manuals(query: str, top_k: int = 4) -> dict:
    """Search approved cached manuals offline; never create or download a snapshot.

    Args:
        query: Plain search words, at most 512 UTF-8 bytes; no SQL or FTS syntax.
        top_k: Number of canonical sections to return, from 1 to 8.

    Returns:
        items with exact manual, section, title, and text for [manual §section] citations.
        A missing or invalid snapshot raises a safe error, not an empty successful lookup.
    """
    expression = _query(query)
    if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= MAX_TOP_K:
        raise LocalToolError("invalid_arguments", "top_k must be an integer from 1 to 8.")
    path = manuals_database()
    if not path.is_file():
        raise LocalToolError(
            "snapshot_unavailable", "The approved local manuals snapshot is unavailable."
        )
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("PRAGMA query_only=ON")
            db.set_progress_handler(lambda: 1, 100_000)
            schema = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='manuals'"
            ).fetchone()
            if schema is None or "using fts5" not in schema[0].casefold():
                raise LocalToolError("snapshot_invalid", "The local manual FTS index is invalid.")
            rows = db.execute(
                "SELECT manual, section, title, text FROM manuals WHERE manuals MATCH ? "
                "ORDER BY bm25(manuals), rowid LIMIT ?",
                (expression, top_k),
            ).fetchall()
    except sqlite3.Error:
        raise LocalToolError(
            "snapshot_unavailable", "The local manual FTS lookup could not complete."
        ) from None
    items = []
    for row in rows:
        if any(not isinstance(value, str) or not value.strip() for value in row):
            raise LocalToolError("snapshot_invalid", "A cached manual section is invalid.")
        try:
            size = sum(len(value.encode("utf-8")) for value in row)
        except UnicodeEncodeError:
            raise LocalToolError("snapshot_invalid", "A cached manual section is invalid.") from None
        if size > MAX_SNIPPET_BYTES:
            raise LocalToolError("snapshot_invalid", "A cached manual section exceeds its bound.")
        items.append(dict(zip(("manual", "section", "title", "text"), row, strict=True)))
    return {"items": items}
