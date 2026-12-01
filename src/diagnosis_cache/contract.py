"""Shared, dependency-free validation for the immutable diagnosis ledger."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

PARTITION = "deep_diagnosis"
TABLE = "idempotency"
WIRE_LIMIT = 262144
PROPERTY_LIMIT = 65536
ENTITY_FIELDS = frozenset({"PartitionKey", "RowKey", "request", "result", "created_at"})
PROVENANCE_ENTITY_FIELDS = ENTITY_FIELDS | {"provenance"}
PROVENANCE_TYPE_NAMES = frozenset({
    "AgentResponse", "AgentResponseUpdate", "ChatResponse", "ChatResponseUpdate",
    "Response", "ResponseCompletedEvent", "ResponseIncompleteEvent", "ResponseFailedEvent",
    "ResponseCreatedEvent", "ResponseInProgressEvent", "ResponseTextDeltaEvent",
    "list", "NoneType", "unknown",
})
PROVENANCE_SOURCES = frozenset({"served_model", "sdk_model", "body_model", "missing"})
PROVENANCE_MODELS = ("model", "body_model", "sdk_model", "served_model")
PROVENANCE_FIELDS = frozenset({
    "schema_version", "type_chain", "source", "model_verified", *PROVENANCE_MODELS,
})
PROVENANCE_V2_FIELDS = PROVENANCE_FIELDS | {
    "model_source", "router", "router_source", "match_form",
}
PROVENANCE_V3_FIELDS = PROVENANCE_V2_FIELDS | {"wall_clock_date_in_request"}
PROVENANCE_V4_FIELDS = PROVENANCE_V3_FIELDS | {"upstream_response_id"}
DIAGNOSIS_OPERATION_META = "contoso-field-agent/diagnosis"
PROVENANCE_IDENTIFIERS = (*PROVENANCE_MODELS, "router")
MODEL_MATCH_FORMS = frozenset({"exact_version", "name_only", "prefix"})
RESULT_FIELDS = frozenset({
    "answer", "model", "model_source", "router", "router_source", "model_verified", "deployment",
})
ROUTES = {
    "/v1/deep-diagnosis/cache/lookup": "DiagnosisCache.Read",
    "/v1/deep-diagnosis/cache/commit": "DiagnosisCache.Commit",
    "/v1/deep-diagnosis/cache/read": "DiagnosisCache.Read",
}


class ContractError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class DiagnosisRowReceipt:
    etag: str | None
    created_at: str
    upstream_response_id: str | None
    result_sha256: str


@dataclass(frozen=True)
class DiagnosisOperationReceipt:
    model_calls: int
    served_from: Literal["model", "idempotency_store", "idempotency_conflict"]
    row: DiagnosisRowReceipt | None
    wall_clock_date_in_request: bool | None


def observed_response_id(value: object) -> str | None:
    if type(value) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", value):
        return value
    return None


def observed_etag(value: object) -> str | None:
    if (
        type(value) is str and 0 < len(value) <= 512
        and all(32 <= ord(char) <= 126 for char in value)
    ):
        return value
    return None


def operation_record(value: DiagnosisOperationReceipt) -> dict:
    """Only trusted typed attributes can enter the bounded private MCP channel."""
    if (
        type(value) is not DiagnosisOperationReceipt
        or type(value.model_calls) is not int or value.model_calls not in (0, 1)
        or type(value.served_from) is not str
        or value.served_from not in {"model", "idempotency_store", "idempotency_conflict"}
        or (
            value.wall_clock_date_in_request is not None
            and type(value.wall_clock_date_in_request) is not bool
        )
        or (value.model_calls == 0 and value.wall_clock_date_in_request is not None)
        or (value.served_from != "model" and value.row is None)
    ):
        raise _invalid()
    row = value.row
    if row is not None:
        if (
            type(row) is not DiagnosisRowReceipt
            or observed_etag(row.etag) != row.etag
            or observed_response_id(row.upstream_response_id) != row.upstream_response_id
            or type(row.result_sha256) is not str
            or re.fullmatch(r"[0-9a-f]{64}", row.result_sha256) is None
        ):
            raise _invalid()
        row = {
            "etag": row.etag, "created_at": _timestamp(row.created_at),
            "upstream_response_id": row.upstream_response_id, "result_sha256": row.result_sha256,
        }
    record = {
        "schema_version": "diagnosis-operation.v1", "model_calls": value.model_calls,
        "served_from": value.served_from, "row": row,
        "wall_clock_date_in_request": value.wall_clock_date_in_request,
    }
    if len(canonical_json(record).encode("utf-8")) > 4096:
        raise _invalid()
    return record


def _invalid() -> ContractError:
    return ContractError("invalid_request", "The diagnosis request is invalid.")


def _oversize() -> ContractError:
    return ContractError("payload_too_large", "The diagnosis request exceeds its size limit.", 413)


def _unicode(value: str) -> int:
    try:
        return len(value.encode("utf-16-le"))
    except UnicodeEncodeError:
        raise _invalid() from None


def _text(value: object, limit: int, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise _invalid()
    if _unicode(value) > limit:
        raise _oversize()
    return value


def validate_key(value: object) -> str:
    key = _text(value, 1024)
    if any(c in key for c in "/\\#?") or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in key):
        raise _invalid()
    return key


def _pairs(items: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate JSON property")
        result[key] = value
    return result


def _finite(value: str) -> object:
    raise ValueError("Nonfinite JSON")


def _json_tree(value: object) -> None:
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > 32:
            raise _invalid()
        if isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str):
                    raise _invalid()
                _unicode(key)
                stack.append((child, depth + 1))
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
        elif isinstance(item, str):
            _unicode(item)
        elif isinstance(item, float) and not math.isfinite(item):
            raise _invalid()


def decode_json(value: str | bytes, *, max_bytes: int = WIRE_LIMIT) -> dict:
    try:
        if isinstance(value, bytes):
            if len(value) > max_bytes:
                raise _oversize()
            value = value.decode("utf-8")
        elif not isinstance(value, str):
            raise _invalid()
        if len(value.encode("utf-8")) > max_bytes:
            raise _oversize()
        result = json.loads(value, object_pairs_hook=_pairs, parse_constant=_finite)
        if not isinstance(result, dict):
            raise _invalid()
        _json_tree(result)
        return result
    except (ValueError, TypeError, RecursionError):
        raise _invalid() from None


def canonical_json(value: dict) -> str:
    try:
        _json_tree(value)
        result = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
        if _unicode(result) > PROPERTY_LIMIT:
            raise _oversize()
        return result
    except (TypeError, ValueError, RecursionError):
        raise _invalid() from None


def validate_request(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != {"asset_id", "question", "evidence"}:
        raise _invalid()
    result = {
        "asset_id": _text(value["asset_id"], 256),
        "question": _text(value["question"], 8192),
        "evidence": _text(value["evidence"], 49152, empty=True),
    }
    canonical_json(result)
    return result


def validate_result(value: object, *, router_deployment: str = "") -> dict:
    """Validate current results without using provenance as an answer gate.

    Historical payloads retain their checks and original fields on replay.
    The seven-field contract separates raw body authority from router identity;
    a populated router-body alias can legitimately have an unknown verdict.
    """
    if not isinstance(value, dict) or set(value) not in (
        {"answer", "model"}, {"answer", "model", "model_verified", "deployment"}, RESULT_FIELDS,
    ):
        raise ContractError("invalid_response", "The diagnosis result is invalid.")
    legacy = set(value) == {"answer", "model"}
    current = set(value) == RESULT_FIELDS
    result = {
        "answer": _text(value["answer"], 61440),
        "model": (
            None if value["model"] is None and not legacy
            else _text(value["model"], 512, empty=not legacy)
        ),
    }
    if legacy:
        model = result["model"].strip().casefold()
        if model in {"model-router", router_deployment.casefold()} or model.startswith(
            ("claude", "anthropic")
        ):
            raise ContractError(
                "model_unavailable", "The router did not expose its underlying selected model."
            )
    else:
        verdict = value["model_verified"]
        if (
            type(verdict) is not str or verdict not in {"match", "mismatch", "unknown"}
            or value["deployment"] != "model-router"
            or (not result["model"] and verdict != "unknown")
            or (not current and result["model"] and verdict == "unknown")
        ):
            raise ContractError("invalid_response", "The diagnosis result is invalid.")
        result.update(model_verified=verdict, deployment="model-router")
        if current:
            router = None if value["router"] is None else _text(value["router"], 512, empty=True)
            if (
                value["model_source"] != (
                    "response_body" if result["model"] is not None else None
                )
                or value["router_source"] != (
                    "served_model_header" if router is not None else None
                )
            ):
                raise ContractError("invalid_response", "The diagnosis result is invalid.")
            result.update(
                model_source=value["model_source"], router=router,
                router_source=value["router_source"],
            )
    canonical_json(result)
    return result


def validate_provenance(value: object, result: dict) -> dict:
    """Private, versioned evidence stored atomically with a completed result."""
    versions = {
        "diagnosis-provenance.v1": PROVENANCE_FIELDS,
        "diagnosis-provenance.v2": PROVENANCE_V2_FIELDS,
        "diagnosis-provenance.v3": PROVENANCE_V3_FIELDS,
        "diagnosis-provenance.v4": PROVENANCE_V4_FIELDS,
    }
    schema = value.get("schema_version") if type(value) is dict else None
    current = schema in (
        "diagnosis-provenance.v2", "diagnosis-provenance.v3", "diagnosis-provenance.v4",
    )
    if (
        type(value) is not dict
        or type(schema) is not str or schema not in versions
        or set(value) != versions[schema]
        or (
            schema in ("diagnosis-provenance.v3", "diagnosis-provenance.v4")
            and type(value["wall_clock_date_in_request"]) is not bool
        )
        or (
            schema == "diagnosis-provenance.v4"
            and observed_response_id(value["upstream_response_id"]) != value["upstream_response_id"]
        )
        or type(value["source"]) is not str or value["source"] not in PROVENANCE_SOURCES
        or "model_verified" not in result
        or value["model"] != result["model"]
        or value["model_verified"] != result["model_verified"]
    ):
        raise _invalid()
    chain = value["type_chain"]
    if (
        type(chain) is not list or not 1 <= len(chain) <= 32
        or any(type(item) is not str or item not in PROVENANCE_TYPE_NAMES for item in chain)
    ):
        raise _invalid()
    for field in PROVENANCE_IDENTIFIERS if current else PROVENANCE_MODELS:
        if value[field] is not None:
            _text(value[field], 512, empty=True)
    if current:
        if (
            set(result) != RESULT_FIELDS
            or any(value[field] != result[field] for field in (
                "model_source", "router", "router_source",
            ))
            or value["model"] != value["body_model"]
            or value["router"] != value["served_model"]
            or value["source"] != ("body_model" if value["body_model"] is not None else "missing")
            or value["match_form"] not in (None, *MODEL_MATCH_FORMS)
            or (value["model_verified"] == "match") != (value["match_form"] is not None)
        ):
            raise _invalid()
    elif set(result) == RESULT_FIELDS:
        raise _invalid()
    elif value["source"] == "missing":
        if value["model"] is not None or any(value[field] for field in PROVENANCE_MODELS):
            raise _invalid()
    elif not value["model"] or value["model"] != value[value["source"]]:
        raise _invalid()
    canonical_json(value)
    return value


def _timestamp(value: object) -> str:
    text = _text(value, 128)
    if (
        re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)", text)
        is None
    ):
        raise _invalid()
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
        raise _invalid()
    return text


def validate_entity(value: object, key: str, *, router_deployment: str = "") -> dict:
    try:
        key = validate_key(key)
        if (
            not isinstance(value, Mapping)
            or set(value) not in (ENTITY_FIELDS, PROVENANCE_ENTITY_FIELDS)
            or value["PartitionKey"] != PARTITION
            or value["RowKey"] != key
        ):
            raise _invalid()
        for field in ("request", "result"):
            if not isinstance(value[field], str) or _unicode(value[field]) > PROPERTY_LIMIT:
                raise _invalid()
        result = validate_result(decode_json(value["result"]), router_deployment=router_deployment)
        if "provenance" in value:
            if not isinstance(value["provenance"], str) or _unicode(value["provenance"]) > PROPERTY_LIMIT:
                raise _invalid()
            validate_provenance(decode_json(value["provenance"]), result)
        # Evidence is a private Table property, never an extra public REST/result field.
        return {
            "PartitionKey": PARTITION,
            "RowKey": key,
            "request": validate_request(decode_json(value["request"])),
            "result": result,
            "created_at": _timestamp(value["created_at"]),
        }
    except (ContractError, TypeError, ValueError, RecursionError):
        raise ContractError("invalid_commit", "The stored diagnosis is invalid.", 503) from None


def build_entity(
    key: str,
    request: dict,
    result: dict,
    *,
    created_at: str,
    router_deployment: str = "",
    provenance: dict | None = None,
) -> dict[str, str]:
    validated = validate_result(result, router_deployment=router_deployment)
    entity = {
        "PartitionKey": PARTITION,
        "RowKey": validate_key(key),
        "request": canonical_json(validate_request(request)),
        "result": canonical_json(validated),
        "created_at": _timestamp(created_at),
    }
    if provenance is not None:
        entity["provenance"] = canonical_json(validate_provenance(provenance, validated))
    return entity


def validate_api_entity(value: object, key: str, *, router_deployment: str = "") -> dict:
    """Validate the REST object without weakening the stored-string contract."""
    try:
        if not isinstance(value, dict) or set(value) != ENTITY_FIELDS:
            raise _invalid()
        row = {
            **value,
            "request": canonical_json(validate_request(value["request"])),
            "result": canonical_json(
                validate_result(value["result"], router_deployment=router_deployment)
            ),
        }
        return validate_entity(row, key, router_deployment=router_deployment)
    except (ContractError, TypeError, ValueError):
        raise ContractError(
            "invalid_response", "The persistence response is invalid.", 503
        ) from None
