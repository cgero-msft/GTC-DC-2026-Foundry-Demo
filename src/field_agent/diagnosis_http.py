"""Explicit managed-identity client for the narrow diagnosis persistence service."""

from __future__ import annotations

import asyncio
import math
import os
import time
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from diagnosis_cache.contract import (
    WIRE_LIMIT,
    ContractError,
    canonical_json,
    decode_json,
    validate_api_entity,
    validate_key,
    validate_request,
    validate_result,
)

from . import clients
from .diagnosis import DiagnosisError
from .diagnosis import _result as diagnosis_result


def configuration(origin: str, api_client_id: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(origin)
        client_id = str(UUID(api_client_id))
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or not parsed.hostname.endswith(".azurecontainerapps.io")
            or parsed.port not in {None, 443}
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
            or client_id == "00000000-0000-0000-0000-000000000000"
        ):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise clients.ConfigurationError(
            "A bound HTTPS cache origin and API client ID are required."
        ) from None
    return origin.rstrip("/"), f"api://{client_id}/.default"


class ServiceLedger:
    """Same-key lookup and commit; no retries, redirects or storage fallback."""

    def __init__(self, origin: str, api_client_id: str, credential, http: httpx.AsyncClient):
        self.origin, self.scope = configuration(origin, api_client_id)
        self.credential = credential
        self.http = http

    async def _request(self, operation: str, body: dict) -> tuple[int, dict]:
        try:
            async with asyncio.timeout(20):
                token = await self.credential.get_token(self.scope)
                if (
                    not isinstance(token.token, str)
                    or not token.token
                    or len(token.token) > 32768
                    or any(char.isspace() for char in token.token)
                    or type(token.expires_on) not in {int, float}
                    or not math.isfinite(token.expires_on)
                    or token.expires_on <= time.time() + 10
                ):
                    raise ValueError
                async with self.http.stream(
                    "POST", self.origin + "/v1/deep-diagnosis/cache/" + operation,
                    headers={
                        "Authorization": "Bearer " + token.token,
                        "Accept": "application/json", "Accept-Encoding": "identity",
                    },
                    json=body, follow_redirects=False, timeout=15,
                ) as response:
                    if (
                        response.headers.get("content-encoding", "identity").lower() != "identity"
                        or response.headers.get("content-type", "").split(";", 1)[0].lower()
                        != "application/json"
                    ):
                        raise ValueError
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > WIRE_LIMIT:
                            raise ValueError
                        data.extend(chunk)
                    return response.status_code, decode_json(bytes(data))
        except Exception:  # noqa: BLE001 - credential/HTTP bodies must not escape the tool boundary.
            raise DiagnosisError(
                "ledger_unavailable",
                "The diagnosis cache request failed; retry only the same action key.",
            ) from None

    @staticmethod
    def _error(status: int, value: dict) -> str | None:
        error = value.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        if status == 404 and code == "cache_miss":
            return "cache_miss"
        if status == 409 and code == "idempotency_conflict":
            raise DiagnosisError(
                "idempotency_conflict", "This action key was used with different diagnosis inputs."
            )
        if status in {401, 403}:
            raise DiagnosisError("cache_access_denied", "The diagnosis cache service denied access.")
        raise DiagnosisError("ledger_unavailable", "The diagnosis cache response was not confirmed.")

    @staticmethod
    def _result(value: dict, key: str, payload: dict) -> dict:
        try:
            if set(value) != {"outcome", "entity"}:
                raise ValueError
            entity = validate_api_entity(
                value["entity"], key, router_deployment=os.environ.get("ROUTER_DEPLOYMENT", "")
            )
            if canonical_json(entity["request"]) != canonical_json(payload):
                raise ValueError
            return diagnosis_result(entity["result"])
        except (ContractError, ValueError, TypeError, KeyError):
            raise DiagnosisError("invalid_response", "The diagnosis cache response is invalid.") from None

    async def replay(self, key: str, payload: dict) -> dict | None:
        key, payload = validate_key(key), validate_request(payload)
        status, value = await self._request(
            "lookup", {"idempotency_key": key, "request": payload}
        )
        if status != 200 and self._error(status, value) == "cache_miss":
            return None
        if value.get("outcome") != "cached":
            raise DiagnosisError("invalid_response", "The diagnosis cache response is invalid.")
        return self._result(value, key, payload)

    async def commit(self, key: str, payload: dict, result: dict) -> dict:
        key, payload, result = validate_key(key), validate_request(payload), validate_result(result)
        status, value = await self._request(
            "commit", {"idempotency_key": key, "request": payload, "result": result}
        )
        if status not in {200, 201}:
            self._error(status, value)
        if value.get("outcome") != ("created" if status == 201 else "replayed"):
            raise DiagnosisError("invalid_response", "The diagnosis cache response is invalid.")
        winner = self._result(value, key, payload)
        if status == 201 and winner != result:
            raise DiagnosisError("invalid_response", "The diagnosis commit response is inconsistent.")
        return winner
