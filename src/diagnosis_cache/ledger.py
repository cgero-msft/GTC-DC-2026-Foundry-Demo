"""Shared insert-only diagnosis ledger; imports never create cloud clients."""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import UTC, datetime
from hashlib import sha256

from .contract import (
    ENTITY_FIELDS,
    PARTITION,
    PROVENANCE_ENTITY_FIELDS,
    ContractError,
    DiagnosisOperationReceipt,
    DiagnosisRowReceipt,
    canonical_json,
    decode_json,
    observed_etag,
    observed_response_id,
    validate_key,
    validate_provenance,
    validate_result,
)


class DiagnosisError(RuntimeError):
    def __init__(
        self, code: str, message: str, *, row_receipt: DiagnosisRowReceipt | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.row_receipt = row_receipt


def _text(value: object, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise DiagnosisError("invalid_arguments", f"{field} must be nonempty and bounded.")
    try:
        value.encode("utf-16-le")
    except UnicodeEncodeError:
        raise DiagnosisError("invalid_arguments", f"{field} must contain valid Unicode.") from None
    return value


def _key(value: object) -> str:
    try:
        return validate_key(value)
    except ContractError:
        raise DiagnosisError("invalid_arguments", "A valid Azure Table action key is required.") from None


def _encode(value: dict) -> str:
    try:
        return canonical_json(value)
    except ContractError:
        raise DiagnosisError("invalid_arguments", "Diagnosis JSON must be bounded and valid.") from None


class DiagnosisResult(dict):
    """Wire dictionary with non-serializing ledger and current-operation evidence."""

    def __init__(
        self, value: dict, *, provenance: dict | None = None,
        row_receipt: DiagnosisRowReceipt | None = None, from_store: bool = False,
        diagnosis_operation: DiagnosisOperationReceipt | None = None,
    ) -> None:
        super().__init__(value)
        self.provenance = provenance
        self.row_receipt = row_receipt
        self.from_store = from_store
        self.diagnosis_operation = diagnosis_operation


def _result(value: object) -> DiagnosisResult:
    try:
        result = validate_result(value, router_deployment=os.environ.get("ROUTER_DEPLOYMENT", ""))
        _text(result["answer"], "answer", 12000)
        if any(
            result.get(field) is not None and len(result[field]) > 256
            for field in ("model", "router")
        ):
            raise ValueError
        provenance = getattr(value, "provenance", None)
        if provenance is not None:
            validate_provenance(provenance, result)
        return DiagnosisResult(
            result, provenance=provenance, row_receipt=getattr(value, "row_receipt", None),
            from_store=getattr(value, "from_store", False),
            diagnosis_operation=getattr(value, "diagnosis_operation", None),
        )
    except ContractError as error:
        if error.code == "model_unavailable":
            raise DiagnosisError(error.code, str(error)) from None
        raise DiagnosisError("invalid_response", "The diagnosis result is invalid.") from None
    except (TypeError, ValueError):
        raise DiagnosisError("invalid_response", "The diagnosis result is invalid.") from None


def _decode(value: object) -> dict:
    if not isinstance(value, str) or len(value.encode("utf-16-le")) > 65536:
        raise ValueError("A bounded JSON string is required")
    return decode_json(value)


def _request(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != {"asset_id", "question", "evidence"}:
        raise ValueError("Invalid stored input fields")
    # Retain the hosted ledger's character limits, including supplementary Unicode.
    for field, limit in (("asset_id", 128), ("question", 2048), ("evidence", 12000)):
        _text(value[field], field, limit)
    return value


def _row_receipt(result: DiagnosisResult, created_at: str, etag: object) -> DiagnosisRowReceipt:
    return DiagnosisRowReceipt(
        etag=observed_etag(etag), created_at=created_at,
        upstream_response_id=observed_response_id(
            (result.provenance or {}).get("upstream_response_id"),
        ),
        result_sha256=sha256(canonical_json(result).encode("utf-8")).hexdigest(),
    )


class DiagnosisLedger:
    """Fixed-partition point reads and conditional inserts, never upserts.

    Identical concurrent requests may infer twice. A race or ambiguous insert
    returns the confirmed immutable winner, not necessarily this caller's answer.
    """

    def __init__(self, client) -> None:
        from azure.core.exceptions import AzureError, ResourceExistsError, ResourceNotFoundError

        self.client = client
        self._azure_error = AzureError
        self._exists = ResourceExistsError
        self._missing = ResourceNotFoundError

    async def replay(self, key: str, payload: dict) -> dict | None:
        key = _key(key)
        request = _encode(payload)
        try:
            entity = await self.client.get_entity(partition_key=PARTITION, row_key=key, timeout=10)
        except self._missing as error:
            if getattr(error, "error_code", None) == "ResourceNotFound":
                return None
            raise DiagnosisError("ledger_unavailable", "The diagnosis ledger is unavailable.") from None
        except (self._azure_error, OSError, TimeoutError):
            raise DiagnosisError("ledger_unavailable", "The diagnosis ledger lookup failed.") from None
        try:
            if (
                not isinstance(entity, Mapping)
                or set(entity) not in (ENTITY_FIELDS, PROVENANCE_ENTITY_FIELDS)
                or entity["PartitionKey"] != PARTITION or entity["RowKey"] != key
            ):
                raise ValueError("Invalid ledger entity")
            stored_request = _request(_decode(entity["request"]))
            result = _result(_decode(entity["result"]))
            if "provenance" in entity:
                result.provenance = validate_provenance(_decode(entity["provenance"]), result)
            created_at = datetime.fromisoformat(_text(entity["created_at"], "created_at", 64))
            if created_at.tzinfo is None or created_at.utcoffset().total_seconds() != 0:
                raise ValueError("Invalid stored timestamp")
            metadata = getattr(entity, "metadata", {})
            result.row_receipt = _row_receipt(
                result, entity["created_at"],
                metadata.get("etag") if isinstance(metadata, Mapping) else None,
            )
            result.from_store = True
        except (ContractError, DiagnosisError, TypeError, ValueError, RecursionError):
            raise DiagnosisError("ledger_corrupt", "The stored diagnosis is invalid.") from None
        if _encode(stored_request) != request:
            raise DiagnosisError(
                "idempotency_conflict", "This action key was used with different diagnosis inputs.",
                row_receipt=result.row_receipt,
            )
        return result

    async def commit(self, key: str, payload: dict, result: dict) -> dict:
        key = _key(key)
        result = _result(result)
        entity = {
            "PartitionKey": PARTITION,
            "RowKey": key,
            "request": _encode(payload),
            "result": _encode(result),
            "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        if result.provenance is not None:
            entity["provenance"] = _encode(result.provenance)
        try:
            metadata = await self.client.create_entity(entity=entity, timeout=10)
        except (self._exists, self._azure_error, OSError, TimeoutError):
            winner = await self.replay(key, payload)
            if winner is not None:
                return winner
            raise DiagnosisError("ledger_unavailable", "The diagnosis commit was not confirmed.") from None
        result.row_receipt = _row_receipt(
            result, entity["created_at"],
            metadata.get("etag") if isinstance(metadata, Mapping) else None,
        )
        result.from_store = False
        return result
