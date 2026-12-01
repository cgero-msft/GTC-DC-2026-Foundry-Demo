"""Vetted runtime diagnostics. No exception messages, bodies, tokens or endpoints."""

from __future__ import annotations

import logging
import re
from time import perf_counter
from uuid import UUID

LOGGER = logging.getLogger(__name__)
_REGIONS = frozenset({
    "eastus", "eastus2", "westus", "westus2", "westus3", "centralus", "northcentralus",
    "southcentralus", "westcentralus", "swedencentral", "westeurope", "northeurope",
    "uksouth", "ukwest", "francecentral", "switzerlandnorth", "canadacentral", "canadaeast",
    "australiaeast", "southeastasia", "eastasia", "japaneast", "japanwest", "koreacentral",
    "brazilsouth", "southafricanorth", "uaenorth", "centralindia", "southindia",
})
_GATEWAY_CODES = frozenset({
    "no_capacity", "DeploymentNotFound", "NOT_FOUND", "rate_limit_exceeded",
    "context_length_exceeded", "invalid_request_error", "server_error", "Forbidden",
    "Unauthorized", "PublicNetworkAccessDisabled", "AuthorizationFailed",
})


def safe_failure_details(error: Exception) -> dict:
    details = {
        "runtime.failure.http_status": -1, "runtime.failure.gateway_code": "missing",
        "runtime.failure.apim_request_id": "missing", "runtime.failure.x_ms_request_id": "missing",
        "runtime.failure.openai_request_id": "missing", "runtime.failure.region": "missing",
    }
    current, seen = error, set()
    for _ in range(5):
        if id(current) in seen:
            break
        seen.add(id(current))
        status = getattr(current, "status_code", None)
        if type(status) is int and 100 <= status <= 599:
            details["runtime.failure.http_status"] = status
        response = getattr(current, "response", None)
        headers = getattr(response, "headers", {}) or {}
        code = headers.get("x-ms-error-code") or getattr(current, "code", None)
        if type(code) is str:
            details["runtime.failure.gateway_code"] = code if code in _GATEWAY_CODES else "other"
        region = headers.get("x-ms-region")
        if type(region) is str:
            details["runtime.failure.region"] = region if region in _REGIONS else "other"
        for header, field in (
            ("apim-request-id", "apim_request_id"), ("x-ms-request-id", "x_ms_request_id"),
            ("x-request-id", "openai_request_id"),
        ):
            value = headers.get(header)
            if value is None and field == "openai_request_id":
                value = getattr(current, "request_id", None)
            if type(value) is str:
                safe = "other"
                try:
                    parsed = UUID(value)
                    if str(parsed) == value.lower():
                        safe = str(parsed)
                except ValueError:
                    if re.fullmatch(r"[a-fA-F0-9]{32}|req_[0-9a-f]{32}", value):
                        safe = value.lower()
                details[f"runtime.failure.{field}"] = safe
        inner = current.__cause__
        if inner is None and len(current.args) > 1 and isinstance(current.args[1], Exception):
            inner = current.args[1]
        if not isinstance(inner, Exception):
            break
        current = inner
    return details


class Lifecycle:
    """Owned by a single request's credential/client, never a shared timeline."""

    def __init__(self) -> None:
        self.started = perf_counter()
        self.observed: dict[str, int] = {}

    def mark(self, name: str) -> None:
        if name not in {"credential_acquired", "mcp_session_initialized", "first_request_sent"}:
            return
        if name not in self.observed:
            elapsed = max(0, int((perf_counter() - self.started) * 1000))
            self.observed[name] = elapsed
            LOGGER.info(
                "Runtime lifecycle marker.",
                extra={"runtime.timing.marker": name, "runtime.timing.elapsed_ms": elapsed,
                       "runtime.timing.status": "observed", "runtime.timing.measurement": {
                           "credential_acquired": "credential-return",
                           "mcp_session_initialized": "mcp-connect-return",
                           "first_request_sent": "model-http-request-hook",
                       }[name]},
            )

    def report_missing(self) -> None:
        for name in ("credential_acquired", "mcp_session_initialized", "first_request_sent"):
            if name not in self.observed:
                LOGGER.info(
                    "Runtime lifecycle marker unavailable.",
                    extra={"runtime.timing.marker": name, "runtime.timing.elapsed_ms": -1,
                           "runtime.timing.status": "missing", "runtime.timing.measurement": "missing"},
                )
