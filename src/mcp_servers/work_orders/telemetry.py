"""Explicit, AAD-only trace export for the gated work-orders service."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from contextlib import ExitStack, asynccontextmanager
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID

from diagnosis_cache.contract import (
    MODEL_MATCH_FORMS,
    PROVENANCE_IDENTIFIERS,
    PROVENANCE_SOURCES,
    PROVENANCE_TYPE_NAMES,
)
from mcp_servers.common.models import ToolError
from mcp_servers.common.runtime import ServerSettings

LOGGER = logging.getLogger(__name__)
SERVICE_NAME = "contoso-work-orders"
EXPORT_TIMEOUT_SECONDS = 5
SHUTDOWN_TIMEOUT_MILLIS = 10_000
MAX_QUEUE_SIZE = 128
MAX_BATCH_SIZE = 32
SCHEDULE_DELAY_MILLIS = 5_000
_DISABLED_FEATURES = (
    "APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL",
    "APPLICATIONINSIGHTS_SDKSTATS_DISABLED",
    "APPLICATIONINSIGHTS_CONTROLPLANE_DISABLED",
    "APPLICATIONINSIGHTS_OPENTELEMETRY_RESOURCE_METRIC_DISABLED",
)
_ERROR_FAMILIES = frozenset({
    "builtins.ImportError", "builtins.TimeoutError", "builtins.ValueError",
    "builtins.TypeError", "builtins.OSError", "builtins.RuntimeError",
    "diagnosis_cache.ledger.DiagnosisError", "mcp_servers.common.models.ToolError",
    "agent_framework.exceptions.AgentFrameworkException",
    "agent_framework.exceptions.ChatClientException",
    "agent_framework.exceptions.ChatClientInvalidAuthException",
    "agent_framework.exceptions.ChatClientInvalidRequestException",
    "agent_framework.exceptions.ChatClientInvalidResponseException",
    "agent_framework.exceptions.ChatClientContentFilterException",
    "openai.APIError", "openai.APIStatusError", "openai.APIResponseValidationError",
    "openai.APIConnectionError", "openai.APITimeoutError", "openai.BadRequestError",
    "openai.AuthenticationError", "openai.PermissionDeniedError", "openai.NotFoundError",
    "openai.ConflictError", "openai.UnprocessableEntityError", "openai.RateLimitError",
    "openai.InternalServerError", "azure.core.exceptions.AzureError",
    "azure.core.exceptions.HttpResponseError", "azure.core.exceptions.ClientAuthenticationError",
    "azure.core.exceptions.ServiceRequestError", "azure.core.exceptions.ServiceResponseError",
    "httpx2.TransportError", "httpx2.TimeoutException",
})
_PROVIDER_TYPES = frozenset({
    "permission_denied", "authentication_error", "invalid_request_error",
    "rate_limit_error", "server_error", "insufficient_quota",
})
_PROVIDER_CODES = _PROVIDER_TYPES | frozenset({
    "invalid_api_key", "model_not_found", "rate_limit_exceeded", "content_filter",
    "context_length_exceeded", "invalid_prompt", "unsupported_parameter",
    "DeploymentNotFound", "OperationNotSupported", "Forbidden", "Unauthorized",
    "AuthorizationFailed", "ResponsibleAIPolicyViolation",
    "PermissionDenied", "AccessDenied", "InsufficientPermissions", "AuthenticationFailed",
    "InvalidAuthenticationToken", "InvalidAuthenticationTokenAudience", "PublicNetworkAccessDisabled",
})
_ACTIONS = frozenset({
    "Microsoft.CognitiveServices/accounts/AIServices/agents/write",
    "Microsoft.CognitiveServices/accounts/AIServices/agents/storage/read",
    "Microsoft.CognitiveServices/accounts/AIServices/agents/storage/write",
    "Microsoft.CognitiveServices/accounts/AIServices/responses/write",
    "Microsoft.CognitiveServices/accounts/OpenAI/responses/write",
    "Microsoft.CognitiveServices/accounts/OpenAI/deployments/chat/completions/action",
})
_REGIONS = frozenset({
    "eastus", "eastus2", "westus", "westus2", "westus3", "centralus", "northcentralus",
    "southcentralus", "westcentralus", "swedencentral", "westeurope", "northeurope",
    "uksouth", "ukwest", "francecentral", "switzerlandnorth", "canadacentral", "canadaeast",
    "australiaeast", "southeastasia", "eastasia", "japaneast", "japanwest", "koreacentral",
    "brazilsouth", "southafricanorth", "uaenorth", "centralindia", "southindia",
})
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_RESOURCE_ID = re.compile(
    rf"/subscriptions/{_UUID}/resourcegroups/[a-z0-9_.()-]+/providers/[a-z0-9.]+"
    r"(?:/[a-z0-9_.()-]+/[a-z0-9_.()-]+)+",
    re.IGNORECASE,
)
_AUTHORIZATION_MESSAGE_BYTES = 1024
_AUTHORIZATION_MESSAGE_REDACTED = "[redacted: unrecognized authorization message]"
_AUTHORIZATION_MESSAGE_TRUNCATED = "[truncated]"
_AUTHORIZATION_GENERIC_MESSAGES = frozenset({
    "Forbidden", "Forbidden.", "Unauthorized", "Unauthorized.", "Access denied.",
    "Permission denied.", "Authentication failed.",
    "The request is not authorized to perform this operation.",
    "You don't have permission to access this resource.",
    "You don’t have permission to access this resource.",
    (
        "Access denied due to invalid subscription key or wrong API endpoint. "
        "Make sure to provide a valid key for an active subscription and use a correct "
        "regional API endpoint for your resource."
    ),
})
_PRIVATE_AUTHORIZATION_VALUE = r"""(?:'[^'\r\n]*'|"[^"\r\n]*"|`[^`\r\n]*`)"""
_AUTHORIZATION_CLIENT_MESSAGE = re.compile(
    rf"The client {_PRIVATE_AUTHORIZATION_VALUE} with object id {_PRIVATE_AUTHORIZATION_VALUE} "
    rf"does not have authorization to perform (?:data )?action "
    rf"(?P<action>{_PRIVATE_AUTHORIZATION_VALUE}) over scope {_PRIVATE_AUTHORIZATION_VALUE}"
    r"(?: or the scope is invalid)?\."
    r"(?: If access was recently granted, please refresh your credentials\.)?",
    re.IGNORECASE,
)
_AUTHORIZATION_PRINCIPAL_MESSAGE = re.compile(
    rf"(?:The )?principal {_PRIVATE_AUTHORIZATION_VALUE} lacks (?:the required )?"
    rf"(?:data )?action (?P<action>{_PRIVATE_AUTHORIZATION_VALUE})"
    rf"(?P<scope> on (?:resource|scope) {_PRIVATE_AUTHORIZATION_VALUE})?\.?",
    re.IGNORECASE,
)
_AUTHORIZATION_ACTION_MESSAGE = re.compile(
    rf"Lacks data action (?P<action>{_PRIVATE_AUTHORIZATION_VALUE})\.?", re.IGNORECASE,
)
_AUTHORIZATION_MESSAGE_FLAGS = ("present", "unrecognized", "redacted", "truncated")
_FAILURE_ENUMS = {
    "diagnosis.error.family": _ERROR_FAMILIES | {"unknown"},
    "diagnosis.error.cause_family": _ERROR_FAMILIES | {"unknown"},
    "diagnosis.error.provider_type": _PROVIDER_TYPES | {"unknown"},
    "diagnosis.error.provider_code": _PROVIDER_CODES | {"unknown"},
    "diagnosis.error.authorization_code": _PROVIDER_CODES | {"unknown"},
    "diagnosis.error.authorization_code_source": {
        "sdk_error", "sdk_body", "response_content", "x_ms_error_code",
    },
    "diagnosis.error.authorization_action": _ACTIONS | {"unknown"},
    "diagnosis.error.region": _REGIONS | {"unknown"},
}
_FAILURE_FLAGS = frozenset({
    "diagnosis.error.cause_present", "diagnosis.error.http_status_present",
    "diagnosis.error.provider_type_present", "diagnosis.error.provider_code_present",
    *(f"diagnosis.error.{field}_present" for field in (
        "authorization_code", "authorization_action", "principal", "scope",
        "apim_request_id", "x_ms_request_id", "openai_request_id", "region",
    )),
})
_FAILURE_HASHES = ("diagnosis.error.principal_sha256", "diagnosis.error.scope_sha256")
_REQUEST_IDS = (
    "diagnosis.error.apim_request_id", "diagnosis.error.x_ms_request_id",
    "diagnosis.error.openai_request_id",
)
_REQUEST_FINGERPRINTS = (
    "diagnosis.request.input_sha256", "diagnosis.request.endpoint_sha256",
)
_REQUEST_OBSERVATIONS = ("diagnosis.request.model_input_bytes", "diagnosis.request.elapsed_ms")
_REQUEST_MEASUREMENTS = {
    "diagnosis.request.model_input_measurement": "sdk-chat-messages-json-utf8",
    "diagnosis.request.elapsed_measurement": "sdk-chat-call",
}
_TOKEN_ENUMS = {
    "diagnosis.token.status": {"available", "unavailable"},
    "diagnosis.token.reason": {
        "claims_observed", "opaque_or_malformed", "missing_claims", "invalid_claims",
        "wrong_audience", "token_unavailable",
    },
    "diagnosis.token.audience": {
        "https://ai.azure.com", "https://ai.azure.com/",
        "https://cognitiveservices.azure.com", "https://cognitiveservices.azure.com/", "unknown",
    },
    "diagnosis.token.oid_hash_method": {"sha256:utf8:uuid-lowercase"},
    "diagnosis.token.xms_mirid_hash_method": {"sha256:utf8:azure-resource-id-lowercase"},
}
_PROVENANCE_PREFIX = "diagnosis.provenance."
# An observability disclosure policy, not the deployment's routing/acceptance subset.
# Unknown identifiers are still returned unchanged to the caller and stored privately.
_PUBLIC_MODEL_FAMILIES = (
    "model-router", "gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-4.1-mini", "gpt-4.1-nano",
    "gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-5.4-mini", "gpt-6-astra",
    "o3", "o3-mini", "o4-mini", "claude-opus-5", "claude-sonnet-5",
)


def public_model_identifier(value, config=None) -> bool:
    if type(value) is not str or len(value) > 256:
        return False
    # Only public families and numeric/date suffixes; never arbitrary deployment aliases,
    # message fragments, endpoint paths, credentials, or customer-specific suffixes.
    # Routing membership alone must not grant disclosure of an unknown identifier.
    return any(re.fullmatch(
        re.escape(name) + r"(?:-[0-9]+(?:[.-][0-9]+)*)?", value, re.IGNORECASE,
    ) for name in _PUBLIC_MODEL_FAMILIES)


def _safe_provenance_attributes(attributes, config=None) -> dict:
    safe = {}
    chain = attributes.get(_PROVENANCE_PREFIX + "type_chain")
    if type(chain) is str and len(chain) <= 1024:
        try:
            parsed = json.loads(chain)
            if (
                type(parsed) is list and 1 <= len(parsed) <= 32
                and all(type(item) is str and item in PROVENANCE_TYPE_NAMES for item in parsed)
            ):
                safe[_PROVENANCE_PREFIX + "type_chain"] = json.dumps(parsed, separators=(",", ":"))
        except ValueError:
            pass
    for field, allowed in (
        ("source", PROVENANCE_SOURCES), ("model_verified", {"match", "mismatch", "unknown"}),
        ("schema_version", {
            "diagnosis-provenance.v1", "diagnosis-provenance.v2", "diagnosis-provenance.v3",
            "diagnosis-provenance.v4",
        }),
        ("model_source", {"response_body"}), ("router_source", {"served_model_header"}),
        ("match_form", MODEL_MATCH_FORMS),
    ):
        value = attributes.get(_PROVENANCE_PREFIX + field)
        if type(value) is str and value in allowed:
            safe[_PROVENANCE_PREFIX + field] = value
    wall_clock_key = _PROVENANCE_PREFIX + "wall_clock_date_in_request"
    if type(attributes.get(wall_clock_key)) is bool:
        safe[wall_clock_key] = attributes[wall_clock_key]
    for field in PROVENANCE_IDENTIFIERS:
        key = _PROVENANCE_PREFIX + field
        value = attributes.get(key)
        if public_model_identifier(value, config):
            safe[key] = value
            safe[key + "_present"] = True
            safe[key + "_classification"] = "public"
            safe[key + "_sha256"] = sha256(value.encode("utf-8")).hexdigest()
        elif type(value) is str and value:
            # Re-vet even forged SDK/span metadata at the final export boundary.
            safe[key + "_present"] = True
            safe[key + "_classification"] = "unrecognized"
            safe[key + "_sha256"] = sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()
        else:
            present = attributes.get(key + "_present")
            classification = attributes.get(key + "_classification")
            if type(present) is bool:
                safe[key + "_present"] = present
            if type(classification) is str and classification in {"missing", "unrecognized"}:
                safe[key + "_classification"] = classification
            if _is_digest(attributes.get(key + "_sha256")):
                safe[key + "_sha256"] = attributes[key + "_sha256"]
    return safe


def _safe_operation_attributes(attributes) -> dict:
    safe = {}
    count = attributes.get("model_calls")
    if type(count) is int and count in (0, 1):
        safe["model_calls"] = count
    source = attributes.get("served_from")
    if type(source) is str and source in {
        "model", "idempotency_store", "idempotency_conflict",
    }:
        safe["served_from"] = source
    return safe


def record_model_observation(span, evidence: dict, config=None) -> None:
    attributes = {
        _PROVENANCE_PREFIX + "type_chain": json.dumps(evidence["type_chain"], separators=(",", ":")),
        _PROVENANCE_PREFIX + "source": evidence["source"],
    }
    for field in ("schema_version", "model_source", "router_source"):
        if type(evidence.get(field)) is str:
            attributes[_PROVENANCE_PREFIX + field] = evidence[field]
    if type(evidence.get("wall_clock_date_in_request")) is bool:
        attributes[_PROVENANCE_PREFIX + "wall_clock_date_in_request"] = evidence[
            "wall_clock_date_in_request"
        ]
    for field in PROVENANCE_IDENTIFIERS:
        key = _PROVENANCE_PREFIX + field
        value = evidence.get(field)
        attributes[key + "_present"] = value is not None
        attributes[key + "_classification"] = (
            "missing" if not value else "public" if public_model_identifier(value, config)
            else "unrecognized"
        )
        if type(value) is str:
            attributes[key + "_sha256"] = sha256(
                value.encode("utf-8", errors="surrogatepass")
            ).hexdigest()
            if public_model_identifier(value, config):
                attributes[key] = value
    # A conditional insert can return another caller's immutable winner. Clear
    # prior public slots/hashes so that re-observing that result cannot retain
    # the losing candidate's identifier under the winner's classification.
    span.set_attributes({
        _PROVENANCE_PREFIX + field + suffix: ""
        for field in PROVENANCE_IDENTIFIERS for suffix in ("", "_sha256")
    })
    span.set_attributes({
        _PROVENANCE_PREFIX + field: "" for field in (
            "schema_version", "model_source", "router_source", "match_form",
            "wall_clock_date_in_request",
        )
    })
    span.set_attributes(_safe_provenance_attributes(attributes, config))


def record_model_verdict(
    span, verdict: str, *, log_mismatch: bool = True, match_form: str | None = None,
) -> None:
    span.set_attribute(_PROVENANCE_PREFIX + "model_verified", verdict)
    span.set_attribute(
        _PROVENANCE_PREFIX + "match_form",
        match_form if verdict == "match" and match_form in MODEL_MATCH_FORMS else "",
    )
    if verdict == "mismatch" and log_mismatch:
        LOGGER.error("Diagnosis model provenance mismatch; completed answer retained.")


def principal_sha256(value) -> str | None:
    if type(value) is str and len(value) <= 64:
        try:
            return sha256(str(UUID(value)).encode("utf-8")).hexdigest()
        except ValueError:
            pass
    return None


def resource_id_sha256(value) -> str | None:
    if type(value) is str and len(value) <= 2048 and _RESOURCE_ID.fullmatch(value):
        return sha256(value.lower().encode("utf-8")).hexdigest()
    return None


def _is_digest(value) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _request_id(value) -> str:
    if type(value) is str and len(value) <= 64 and (
        re.fullmatch(_UUID, value) or re.fullmatch(r"req_[0-9a-f]{32}", value)
    ):
        return value
    return "unknown"


def _safe_token_attributes(attributes) -> dict:
    safe = {}
    for key, allowed in _TOKEN_ENUMS.items():
        value = attributes.get(key)
        if type(value) is str and value in allowed:
            safe[key] = value
    for field in ("oid_sha256", "xms_mirid_sha256"):
        key = f"diagnosis.token.{field}"
        if _is_digest(attributes.get(key)):
            safe[key] = attributes[key]
    key = "diagnosis.token.xms_mirid_present"
    if type(attributes.get(key)) is bool:
        safe[key] = attributes[key]
    exp = attributes.get("diagnosis.token.exp")
    if type(exp) is int and 0 < exp <= 253402300799:
        safe["diagnosis.token.exp"] = exp
    return safe


def _authorization_message(value, *, sensitive_values=()) -> tuple[str, bool, bool, bool]:
    # Arbitrary provider prose cannot be made safe with secret regexes. Only emit
    # fixed texts/templates; quoted identities, scopes and unknown actions never survive.
    if type(value) is not str or len(value) > 4096:
        return _AUTHORIZATION_MESSAGE_REDACTED, True, True, type(value) is str
    lines = []
    unrecognized = redacted = truncated = False
    for line in value.split("\n"):
        line = line.strip()
        if any(type(item) is str and item and item in line for item in sensitive_values):
            line = _AUTHORIZATION_MESSAGE_REDACTED
        if line == _AUTHORIZATION_MESSAGE_REDACTED:
            unrecognized = redacted = True
        elif line == _AUTHORIZATION_MESSAGE_TRUNCATED:
            truncated = True
        elif line and line not in _AUTHORIZATION_GENERIC_MESSAGES:
            client = _AUTHORIZATION_CLIENT_MESSAGE.fullmatch(line)
            principal = _AUTHORIZATION_PRINCIPAL_MESSAGE.fullmatch(line)
            action_only = _AUTHORIZATION_ACTION_MESSAGE.fullmatch(line)
            match = client or principal or action_only
            if match:
                candidate = match["action"][1:-1]
                action = next(
                    (item for item in _ACTIONS if item.lower() == candidate.lower()), "[redacted]"
                )
                if client:
                    line = (
                        "The client '[redacted]' with object id '[redacted]' does not have "
                        f"authorization to perform action '{action}' over scope '[redacted]'."
                    )
                elif principal:
                    line = f"The principal '[redacted]' lacks data action '{action}'"
                    line += " on resource '[redacted]'." if match["scope"] else "."
                else:
                    line = f"Lacks data action '{action}'."
                redacted |= bool(client or principal) or action == "[redacted]"
            else:
                line = _AUTHORIZATION_MESSAGE_REDACTED
                unrecognized = redacted = True
        lines.append(line)
    message = "\n".join(lines)
    if len(message.encode("utf-8")) > _AUTHORIZATION_MESSAGE_BYTES:
        suffix = "\n" + _AUTHORIZATION_MESSAGE_TRUNCATED
        prefix = message.encode("utf-8")[
            :_AUTHORIZATION_MESSAGE_BYTES - len(suffix.encode("utf-8"))
        ].decode("utf-8", errors="ignore")
        # Keep complete, revalidatable templates across the second export boundary.
        message = prefix.rsplit("\n", 1)[0] + suffix
        truncated = True
    return message, unrecognized, redacted, truncated


def _loaded_authorization_content(error):
    # Inspect only stored bytes/strings. Never call response.text/json/read/body:
    # those APIs may consume an unread stream, including Azure transport streams.
    response = getattr(error, "response", None)
    try:
        stored = vars(response)
        content = stored.get("_content")
        if type(content) in {str, bytes}:
            return content
        stored = vars(stored.get("internal_response"))
        content = stored.get("_content")
        return content if type(content) in {str, bytes} else None
    except TypeError:
        return None


def _authorization_body(value):
    if type(value) is bytes and len(value) <= 16384:
        try:
            value = value.decode("utf-8")
        except UnicodeError:
            return value
    if type(value) is str and len(value) <= 16384:
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            pass
    return value


def record_token_evidence(span, evidence) -> None:
    attributes = {
        f"diagnosis.token.{key}": value for key, value in evidence.items() if value is not None
    }
    attributes.update({
        "diagnosis.token.oid_hash_method": "sha256:utf8:uuid-lowercase",
        "diagnosis.token.xms_mirid_hash_method": "sha256:utf8:azure-resource-id-lowercase",
    })
    span.set_attributes(_safe_token_attributes(attributes))


def _safe_failure_attributes(attributes) -> dict:
    safe = {}
    for key, allowed in _FAILURE_ENUMS.items():
        value = attributes.get(key)
        if type(value) is str and value in allowed:
            safe[key] = value
    for key in _FAILURE_FLAGS:
        value = attributes.get(key)
        if type(value) is bool:
            safe[key] = value
    for key in ("http.response.status_code", "diagnosis.error.http_status"):
        status = attributes.get(key)
        if type(status) is int and 100 <= status <= 599:
            safe[key] = status
    for key in _FAILURE_HASHES:
        if _is_digest(attributes.get(key)):
            safe[key] = attributes[key]
    for key in _REQUEST_IDS:
        value = attributes.get(key)
        if type(value) is str and (value == "unknown" or _request_id(value) != "unknown"):
            safe[key] = value
    for key, method in (
        ("diagnosis.error.principal_hash_method", "sha256:utf8:uuid-lowercase"),
        ("diagnosis.error.scope_hash_method", "sha256:utf8:azure-resource-id-lowercase"),
    ):
        if attributes.get(key) == method:
            safe[key] = method
    if safe.get("diagnosis.error.http_status") in {401, 403}:
        prefix = "diagnosis.error.authorization_message"
        source = attributes.get(f"{prefix}_source")
        safe[f"{prefix}_source"] = source if type(source) is str and source in {
            "sdk_body", "response_content", "unavailable",
        } else "unavailable"
        for field in _AUTHORIZATION_MESSAGE_FLAGS:
            safe[f"{prefix}_{field}"] = attributes.get(f"{prefix}_{field}") is True
        if prefix in attributes:
            message, unrecognized, redacted, truncated = _authorization_message(attributes[prefix])
            safe[prefix] = message
            safe[f"{prefix}_present"] = True
            for field, value in (
                ("unrecognized", unrecognized), ("redacted", redacted), ("truncated", truncated),
            ):
                safe[f"{prefix}_{field}"] |= value
        key = "diagnosis.error.x_ms_error_code"
        value = attributes.get(key)
        if type(attributes.get(f"{key}_present")) is bool:
            safe[f"{key}_present"] = attributes[f"{key}_present"]
        if safe.get(f"{key}_present"):
            safe[key] = value if type(value) is str and value in _PROVIDER_CODES else "unknown"
    return safe


def _authorization_attributes(error, *, sensitive_values=()) -> dict:
    attributes = {"diagnosis.error.authorization_action": "unknown"}
    actions = set()
    hashes = {"principal": set(), "scope": set()}
    messages = []
    message_unrecognized = message_redacted = message_truncated = False
    body = getattr(error, "body", None)
    source = "sdk_body" if body is not None else "unavailable"

    def named(field, value, normalize):
        key = f"diagnosis.error.{field}"
        attributes[f"{key}_present"] = True
        normalized = normalize(value)
        hashes[field].add(normalized or "unknown")

    def code(value, code_source):
        if value is not None:
            attributes["diagnosis.error.authorization_code_present"] = True
            known = type(value) is str and len(value) <= 128 and value in _PROVIDER_CODES
            if known or "diagnosis.error.authorization_code" not in attributes:
                attributes["diagnosis.error.authorization_code"] = value if known else "unknown"
                attributes["diagnosis.error.authorization_code_source"] = code_source

    code(getattr(error, "code", None), "sdk_error")
    # Inspect only named SDK error fields, with bounded nodes, depth and text in RAM.
    pending = [("", _authorization_body(body), 0)] if body is not None else []
    response_checked = False
    budget = 16384
    for _ in range(32):
        if budget <= 0:
            message_truncated = True
            break
        if not pending:
            if messages or response_checked:
                break
            response_checked = True
            loaded = _loaded_authorization_content(error)
            if loaded is None:
                break
            source = "response_content"
            pending.append(("", _authorization_body(loaded), 0))
        key, value, depth = pending.pop()
        if key == "message" or (key in {"", "error"} and type(value) in {str, bytes}):
            if type(value) is str and len(value) <= min(4096, budget):
                message, unknown, redacted, truncated = _authorization_message(
                    value, sensitive_values=sensitive_values,
                )
            else:
                message, unknown, redacted, truncated = (
                    _AUTHORIZATION_MESSAGE_REDACTED, True, True,
                    type(value) in {str, bytes} and len(value) > min(4096, budget),
                )
            messages.append(message)
            message_unrecognized |= unknown
            message_redacted |= redacted
            message_truncated |= truncated
        if key in {"action", "dataAction"} and type(value) is not str:
            actions.add("unknown")
        if key in {"principalId", "objectId"}:
            named("principal", value, principal_sha256)
        elif key == "scope":
            named("scope", value, resource_id_sha256)
        if type(value) is dict and depth < 4:
            for name in (
                "error", "innererror", "inner_error", "details", "message", "code",
                "action", "dataAction", "scope", "principalId", "objectId",
            ):
                if name in value and len(pending) < 32:
                    pending.append((name, value[name], depth + 1))
        elif type(value) is list and depth < 4:
            pending.extend(("", item, depth + 1) for item in value[:8])
        elif type(value) is str:
            if key == "code":
                code(value, "sdk_body" if source == "sdk_body" else "response_content")
                continue
            text = value[:min(4096, budget)]
            budget -= len(text)
            tokens = re.findall(
                r"(?<![\w./])Microsoft\.CognitiveServices/accounts/[a-zA-Z0-9_./*-]+",
                text, re.IGNORECASE,
            )
            for candidate in tokens:
                actions.add(next(
                    (action for action in _ACTIONS if action.lower() == candidate.lower()), "unknown"
                ))
            if key in {"action", "dataAction"}:
                actions.add(value if len(value) <= 128 and value in _ACTIONS else "unknown")
            elif not tokens and re.search(r"\b(?:data\s+)?action\s*[:=]?\s*['\"`]", text):
                actions.add("unknown")
            if re.search(r"\b(?:principal|object\s+id|oid)\s*[:=]?\s*['\"`]", text):
                attributes["diagnosis.error.principal_present"] = True
            for match in re.finditer(
                rf"\b(?:principal|object\s+id|oid)\s*(?:with\s+(?:object\s+)?id\s*)?"
                rf"[:=]?\s*['\"`]?({_UUID})(?![a-zA-Z0-9-])", text, re.IGNORECASE,
            ):
                named("principal", match[1], principal_sha256)
            for match in re.finditer(
                r"\b(?:scope|resource)\s*[:=]?\s*['\"`]([^'\"`\s]+)['\"`]",
                text, re.IGNORECASE,
            ):
                named("scope", match[1], resource_id_sha256)
    for field, values in hashes.items():
        if len(values) == 1 and "unknown" not in values:
            attributes[f"diagnosis.error.{field}_sha256"] = values.pop()
            attributes[f"diagnosis.error.{field}_hash_method"] = (
                "sha256:utf8:uuid-lowercase" if field == "principal"
                else "sha256:utf8:azure-resource-id-lowercase"
            )
    attributes["diagnosis.error.authorization_action_present"] = bool(actions)
    if len(actions) == 1:
        attributes["diagnosis.error.authorization_action"] = actions.pop()
    headers = getattr(getattr(error, "response", None), "headers", {})
    header_code = headers.get("x-ms-error-code")
    if attributes.get("diagnosis.error.authorization_code", "unknown") == "unknown":
        code(header_code, "x_ms_error_code")
    attributes["diagnosis.error.x_ms_error_code_present"] = header_code is not None
    if header_code is not None:
        attributes["diagnosis.error.x_ms_error_code"] = (
            header_code if type(header_code) is str and header_code in _PROVIDER_CODES else "unknown"
        )
    for header, field in (
        ("apim-request-id", "apim_request_id"), ("x-ms-request-id", "x_ms_request_id"),
        ("x-request-id", "openai_request_id"), ("x-ms-region", "region"),
    ):
        value = headers.get(header)
        if value is None and field == "openai_request_id":
            value = getattr(error, "request_id", None)
        if value is not None:
            key = f"diagnosis.error.{field}"
            attributes[f"{key}_present"] = True
            attributes[key] = (
                value if type(value) is str and len(value) <= 32 and value in _REGIONS else "unknown"
            ) if field == "region" else _request_id(value)
    prefix = "diagnosis.error.authorization_message"
    attributes.update({
        f"{prefix}_source": source, f"{prefix}_present": bool(messages),
        f"{prefix}_unrecognized": message_unrecognized or (source != "unavailable" and not messages),
        f"{prefix}_redacted": message_redacted or (source != "unavailable" and not messages),
        f"{prefix}_truncated": message_truncated,
    })
    if messages:
        message, unknown, redacted, truncated = _authorization_message("\n".join(messages))
        attributes[prefix] = message
        attributes[f"{prefix}_unrecognized"] |= unknown
        attributes[f"{prefix}_redacted"] |= redacted
        attributes[f"{prefix}_truncated"] |= truncated
    return attributes


def _error_family(error: BaseException) -> str:
    for cls in type(error).__mro__:
        family = f"{cls.__module__}.{cls.__name__}"
        if family in _ERROR_FAMILIES:
            return family
    return "unknown"


def _provider_error_attributes(error) -> dict:
    attributes = {}
    for field, allowed in (("type", _PROVIDER_TYPES), ("code", _PROVIDER_CODES)):
        value = getattr(error, field, None)
        key = f"diagnosis.error.provider_{field}"
        attributes[f"{key}_present"] = value is not None
        if value is not None:
            attributes[key] = value if type(value) is str and value in allowed else "unknown"
    return attributes


def record_diagnosis_failure(
    span, error: Exception, *, provider_error=None, sensitive_values=(),
) -> None:
    """Keep vetted facts/templates; inspect authorization bodies only in bounded RAM."""
    from opentelemetry import trace

    attributes = {"diagnosis.error.family": _error_family(error)}
    try:
        chain = []
        current = error
        while current is not None and len(chain) < 8 and all(current is not item for item in chain):
            chain.append(current)
            current = current.__cause__ or (
                None if current.__suppress_context__ else current.__context__
            )
        attributes["diagnosis.error.cause_present"] = len(chain) > 1
        if len(chain) > 1:
            attributes["diagnosis.error.cause_family"] = _error_family(chain[-1])
        attributes["diagnosis.error.http_status_present"] = False
        for item in chain:
            status = getattr(item, "status_code", None)
            if status is not None:
                attributes["diagnosis.error.http_status_present"] = True
                attributes["http.response.status_code"] = status
                # Azure Monitor consumes the semantic key on INTERNAL tool spans.
                attributes["diagnosis.error.http_status"] = status
            if _error_family(item).startswith(("openai.", "azure.core.exceptions.")):
                attributes.update(_provider_error_attributes(item))
                if type(status) is int and status in {401, 403}:
                    try:
                        attributes.update(_authorization_attributes(
                            item, sensitive_values=sensitive_values,
                        ))
                    except Exception:  # noqa: BLE001 - malformed facts must not erase the HTTP status.
                        attributes["diagnosis.error.authorization_action"] = "unknown"
        if provider_error is not None:
            attributes.update(_provider_error_attributes(provider_error))
    except Exception:  # noqa: BLE001 - malformed SDK metadata must not replace the original error.
        attributes = {"diagnosis.error.family": _error_family(error)}
    span.set_attributes(_safe_failure_attributes(attributes))
    span.set_status(trace.Status(trace.StatusCode.ERROR))


def _connection_string() -> str:
    value = os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "")
    try:
        if not value.strip() or len(value) > 4096:
            raise ValueError
        pairs = [item.split("=", 1) for item in value.rstrip(";").split(";")]
        fields = {key.lower(): item for key, item in pairs}
        if len(fields) != len(pairs):
            raise ValueError
        UUID(fields["instrumentationkey"])
        endpoint = urlsplit(fields["ingestionendpoint"])
        if (
            endpoint.scheme != "https"
            or not (endpoint.hostname or "").endswith(".in.applicationinsights.azure.com")
            or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment
            or endpoint.port not in {None, 443} or endpoint.path not in {"", "/"}
            or fields.get("aadaudience", "https://monitor.azure.com").rstrip("/")
            != "https://monitor.azure.com"
        ):
            raise ValueError
    except (ValueError, KeyError):
        raise ToolError(
            "telemetry_configuration",
            "A valid existing-component APPLICATIONINSIGHTS_CONNECTION_STRING with an explicit "
            "HTTPS ingestion endpoint is required.",
        ) from None
    return value


class _RedactSDKLogs(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.name.startswith((
            "azure.monitor.opentelemetry.exporter", "azure.identity", "agent_framework",
        )):
            record.msg = "Work-orders SDK diagnostic (details redacted)"
            record.args = ()
            record.exc_info = record.exc_text = record.stack_info = None
        return True


def _environment(stack: ExitStack, name: str, value: str) -> None:
    previous = os.environ.get(name)
    os.environ[name] = value

    def restore():
        if previous is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = previous

    stack.callback(restore)


def _close(callback) -> None:
    try:
        callback()
    except Exception:  # noqa: BLE001 - resource cleanup must not expose SDK exception content.
        LOGGER.error("Work-orders trace resource cleanup failed.")
        raise ToolError(
            "telemetry_unavailable", "Work-orders trace resource cleanup failed."
        ) from None


@asynccontextmanager
async def service_lifespan(settings: ServerSettings):
    if not settings.diagnosis_enabled:
        yield
        return

    with ExitStack() as stack:
        try:
            from mcp_servers.work_orders.diagnosis import configuration

            config = configuration(settings)
            connection_string = _connection_string()
            for name in _DISABLED_FEATURES:
                _environment(stack, name, "true")
            _environment(stack, "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "false")
            from agent_framework.observability import enable_instrumentation
            from azure.identity import ManagedIdentityCredential
            from azure.monitor.opentelemetry.exporter import (
                ApplicationInsightsSampler,
                AzureMonitorTraceExporter,
            )
            from opentelemetry import trace
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
            from opentelemetry.sdk.trace.export import (
                BatchSpanProcessor,
                SpanExporter,
                SpanExportResult,
            )

            if not isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
                raise ToolError(
                    "telemetry_configuration", "Work-orders requires its own trace provider."
                )
            redactor = _RedactSDKLogs()
            log_targets = [
                *logging.getLogger().handlers,
                *(logger for name, logger in logging.Logger.manager.loggerDict.copy().items()
                  if isinstance(logger, logging.Logger) and name.startswith((
                      "azure.monitor.opentelemetry.exporter", "azure.identity", "agent_framework",
                  ))),
            ]
            processor = None

            def remove_redactor(target):
                # A timed-out worker may still log after lifespan exit. Retain its
                # privacy boundary until process exit rather than exposing late responses.
                if processor is None or not processor._batch_processor._worker_thread.is_alive():
                    target.removeFilter(redactor)

            for target in log_targets:
                target.addFilter(redactor)
                stack.callback(remove_redactor, target)

            resource = Resource({
                "service.name": SERVICE_NAME,
                "identity.type": "service-managed-identity",
            })
            provider = TracerProvider(
                resource=resource, sampler=ApplicationInsightsSampler(1.0), shutdown_on_exit=False,
            )
            provider_stopped = False

            def shutdown_provider():
                nonlocal provider_stopped
                if not provider_stopped:
                    provider_stopped = True
                    provider.shutdown()

            stack.callback(_close, shutdown_provider)
            credential = ManagedIdentityCredential(
                client_id=settings.azure_client_id, connection_timeout=2, read_timeout=2,
                retry_total=0, logging_enable=False,
            )
            stack.callback(_close, credential.close)
            exporter = AzureMonitorTraceExporter(
                connection_string=connection_string, credential=credential,
                disable_offline_storage=True, timeout=EXPORT_TIMEOUT_SECONDS,
                read_timeout=EXPORT_TIMEOUT_SECONDS, retry_total=0, logging_enable=False,
                tracer_provider=provider,
            )
            stack.callback(_close, exporter.client.close)

            class ObservedExporter(SpanExporter):
                failed = False

                def export(self, spans):
                    safe_spans = []
                    for span in spans:
                        operation = span.name.split(" ", 1)[0]
                        attributes = dict(resource.attributes)
                        for key in ("gen_ai.request.model", "gen_ai.response.model"):
                            model = span.attributes.get(key)
                            if public_model_identifier(model, config):
                                attributes[key] = model
                            elif type(model) is str:
                                prefix = (
                                    "diagnosis.provenance.sdk_model" if key == "gen_ai.response.model"
                                    else "diagnosis.request.model"
                                )
                                attributes[prefix + "_present"] = True
                                attributes[prefix + "_classification"] = (
                                    "unrecognized" if model else "missing"
                                )
                                attributes[prefix + "_sha256"] = sha256(
                                    model.encode("utf-8", errors="surrogatepass")
                                ).hexdigest()
                        if operation == "execute_tool":
                            attributes["tool.name"] = "work-orders___deep_diagnosis"
                            attributes.update(_safe_operation_attributes(span.attributes))
                            attributes.update(_safe_provenance_attributes(span.attributes, config))
                            attributes.update(_safe_token_attributes(span.attributes))
                            for key in _REQUEST_FINGERPRINTS:
                                value = span.attributes.get(key)
                                if (
                                    type(value) is str and len(value) == 64
                                    and all(char in "0123456789abcdef" for char in value)
                                ):
                                    attributes[key] = value
                            for key in _REQUEST_OBSERVATIONS:
                                value = span.attributes.get(key)
                                if type(value) is int and 0 <= value <= 2**63 - 1:
                                    attributes[key] = value
                            for key, measurement in _REQUEST_MEASUREMENTS.items():
                                if span.attributes.get(key) == measurement:
                                    attributes[key] = measurement
                            if span.status.status_code is trace.StatusCode.ERROR:
                                attributes.update(_safe_failure_attributes(span.attributes))
                        if operation in {"chat", "invoke_agent"}:
                            attributes["gen_ai.operation.name"] = operation
                        safe_spans.append(ReadableSpan(
                            name=operation if operation in {
                                "mcp.request", "execute_tool", "chat", "invoke_agent",
                            } else "service.operation",
                            context=span.context, parent=span.parent, resource=resource,
                            attributes=attributes, kind=span.kind,
                            status=trace.Status(span.status.status_code),
                            start_time=span.start_time, end_time=span.end_time,
                            instrumentation_scope=span.instrumentation_scope,
                        ))
                    try:
                        result = exporter.export(safe_spans)
                    except Exception:  # noqa: BLE001 - never log exporter/provider response bodies.
                        result = SpanExportResult.FAILURE
                    if result is not SpanExportResult.SUCCESS:
                        self.failed = True
                        LOGGER.error("Work-orders trace export failed; telemetry was not confirmed.")
                    return result

                def shutdown(self):
                    try:
                        exporter.shutdown()
                    except Exception:  # noqa: BLE001 - failure is sticky and surfaced by lifecycle.
                        self.failed = True
                        LOGGER.error("Work-orders trace exporter shutdown failed.")

            observed = ObservedExporter()

            class BoundedBatchSpanProcessor(BatchSpanProcessor):
                timed_out = False

                def shutdown(self):
                    # SDK 1.45.1 ignores force_flush/export_timeout_millis deadlines.
                    # Its pinned batch worker shutdown DOES bound the queue drain/join.
                    self._batch_processor.shutdown(timeout_millis=SHUTDOWN_TIMEOUT_MILLIS)
                    if self._batch_processor._worker_thread.is_alive():
                        self.timed_out = True
                        LOGGER.error("Work-orders trace shutdown exceeded its bounded drain limit.")

            processor = BoundedBatchSpanProcessor(
                observed, max_queue_size=MAX_QUEUE_SIZE,
                max_export_batch_size=MAX_BATCH_SIZE, schedule_delay_millis=SCHEDULE_DELAY_MILLIS,
                export_timeout_millis=EXPORT_TIMEOUT_SECONDS * 1000,
            )
            provider.add_span_processor(processor)
            enable_instrumentation(
                enable_sensitive_data=False, enable_message_events=False, force=True,
            )
            trace.set_tracer_provider(provider)
            if trace.get_tracer_provider() is not provider:
                raise ToolError(
                    "telemetry_configuration", "Work-orders could not install its trace provider."
                )
        except ToolError:
            LOGGER.error("Work-orders trace startup configuration failed.")
            raise
        except Exception:  # noqa: BLE001 - configuration/SDK errors must be explicit and redacted.
            LOGGER.error("Work-orders trace startup failed.")
            raise ToolError(
                "telemetry_configuration", "Work-orders trace exporter initialization failed."
            ) from None

        try:
            yield
        finally:
            try:
                await asyncio.to_thread(shutdown_provider)
            except Exception:  # noqa: BLE001 - preserve cleanup while redacting SDK exceptions.
                LOGGER.error("Work-orders trace shutdown failed.")
                raise ToolError("telemetry_unavailable", "Work-orders trace shutdown failed.") from None
            if observed.failed or processor.timed_out:
                raise ToolError(
                    "telemetry_unavailable", "Work-orders trace export or bounded drain failed."
                )
