"""Explicit project reads, external registration and ledger-scoped log queries."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

AGENT_ID = "contoso-field-agent-local"
NETWORK_TARGET = Path(__file__).resolve().parents[1] / ".runtime" / "network-target.json"


class FloorObservationError(RuntimeError):
    pass


@dataclass(frozen=True)
class OfflinePreparation:
    connection_string: str = field(repr=False)
    ingestion_host: str = field(repr=False)
    token_expiry: str


class OfflinePreparationError(FloorObservationError):
    def __init__(self, *, phase: str, reason: str, error_type: str, http_status=None):
        self.phase, self.reason, self.error_type, self.http_status = phase, reason, error_type, http_status
        messages = {
            "dns_unavailable": "Azure endpoint name resolution failed during ONLINE preparation. Restore internet and rerun --check-only; do not disconnect before Armed.",
            "network_unavailable": "An Azure network request failed during ONLINE preparation. Restore connectivity before retrying --check-only.",
            "access_denied": "Azure rejected the existing access during ONLINE preparation. Stay online and report the access error; do not change identity or authentication mode.",
            "credentials_unavailable": "Existing Azure credentials were unavailable during ONLINE preparation. Stay online and report this before retrying; any sign-in is user-owned.",
            "preparation_unavailable": "ONLINE preparation could not complete. Stay online and report the phase and error type.",
        }
        super().__init__(messages[reason])


def prepare_offline_configuration(environment_file: Path, cache_path: Path) -> OfflinePreparation:
    from azure.core.exceptions import (
        ClientAuthenticationError,
        HttpResponseError,
        ServiceRequestError,
    )
    from azure.identity import DefaultAzureCredential

    logger = logging.getLogger("azure.identity")
    previous_handlers, previous_propagate = list(logger.handlers), logger.propagate
    quiet = logging.NullHandler()
    for handler in previous_handlers:
        logger.removeHandler(handler)
    logger.addHandler(quiet)
    logger.propagate = False
    phase = "project_configuration"
    try:
        connection = connection_string_in_memory(environment_file)
        parts = {key.lower(): value for item in connection.split(";") if "=" in item
                 for key, value in [item.split("=", 1)]}
        audience = parts.get("aadaudience", "https://monitor.azure.com/")
        phase = "monitor_credential"
        with DefaultAzureCredential(exclude_interactive_browser_credential=True, process_timeout=5,
                                    retry_total=0, logging_enable=False) as credential:
            token = credential.get_token(f"{audience}/.default")
            expiry = datetime.fromtimestamp(token.expires_on).astimezone().isoformat()
        phase = "probe_target"
        host = load_probe_host(cache_path, environment_file)
        return OfflinePreparation(connection, host, expiry)
    except (ClientAuthenticationError, HttpResponseError, ServiceRequestError, FloorObservationError, OSError, ValueError) as error:
        detail = str(error).casefold()
        status = getattr(error, "status_code", None)
        if status in {401, 403}:
            reason = "access_denied"
        elif any(marker in detail for marker in ("nameresolutionerror", "getaddrinfo failed", "no such host")):
            reason = "dns_unavailable"
        elif isinstance(error, ClientAuthenticationError):
            reason = "credentials_unavailable"
        elif isinstance(error, ServiceRequestError):
            reason = "network_unavailable"
        else:
            reason = "preparation_unavailable"
        raise OfflinePreparationError(phase=phase, reason=reason, error_type=type(error).__name__,
                                      http_status=status) from None
    finally:
        logger.removeHandler(quiet)
        for handler in previous_handlers:
            logger.addHandler(handler)
        logger.propagate = previous_propagate


def load_probe_host(cache_path: Path | None = None, environment_file: Path | None = None,
                    *, refresh: bool = False) -> str:
    cache_path = cache_path or NETWORK_TARGET
    if cache_path.is_file() and not refresh:
        value = json.loads(cache_path.read_text(encoding="utf-8"))
        host = value.get("ingestion_host")
    else:
        connection = connection_string_in_memory(environment_file)
        parts = dict(item.split("=", 1) for item in connection.split(";") if "=" in item)
        endpoint = urlsplit(parts.get("IngestionEndpoint", ""))
        if endpoint.scheme != "https" or endpoint.username or endpoint.password:
            raise FloorObservationError("The project ingestion endpoint is not available for a probe.")
        host = endpoint.hostname
        if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
            raise FloorObservationError("The project ingestion host is invalid.")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({"ingestion_host": host,
                                         "source": "project-linked Application Insights; no credentials"}),
                              encoding="utf-8")
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
        raise FloorObservationError("The saved network probe target is invalid.")
    return host


def project_endpoint(environment_file: Path | None = None) -> str:
    endpoint = os.environ.get("AZURE_AI_PROJECT_ENDPOINT", "").strip() if environment_file is None else ""
    if environment_file is not None:
        for line in Path(environment_file).read_text(encoding="utf-8-sig").splitlines():
            key, separator, value = line.partition("=")
            if separator and key.strip() == "AZURE_AI_PROJECT_ENDPOINT":
                value = value.strip()
                endpoint = json.loads(value) if value.startswith('"') else value.strip("'")
    if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
        raise FloorObservationError("The registered project endpoint is not configured.")
    return endpoint


def connection_string_in_memory(environment_file: Path | None = None) -> str:
    configured = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING", "").strip()
    if configured:
        if "InstrumentationKey=" not in configured:
            raise FloorObservationError("The in-memory telemetry configuration is invalid.")
        return configured
    from azure.ai.projects import AIProjectClient
    from azure.identity import DefaultAzureCredential

    with DefaultAzureCredential(
        exclude_interactive_browser_credential=True, process_timeout=5,
        connection_timeout=2, read_timeout=2, retry_total=0, logging_enable=False,
    ) as credential, AIProjectClient(
        endpoint=project_endpoint(environment_file), credential=credential,
        connection_timeout=5, read_timeout=5, retry_total=0, logging_enable=False,
    ) as client:
        value = client.telemetry.get_application_insights_connection_string()
    if not value or "InstrumentationKey=" not in value:
        raise FloorObservationError("The project-linked telemetry configuration is unavailable.")
    return value


def ensure_external_registration(client) -> dict:
    from azure.ai.projects.models import ExternalAgentDefinition
    from azure.core.exceptions import ResourceNotFoundError

    created = False
    try:
        record = client.agents.get(agent_name=AGENT_ID)
    except ResourceNotFoundError:
        client.agents.create_version(
            agent_name=AGENT_ID,
            definition=ExternalAgentDefinition(otel_agent_id=AGENT_ID),
            description="Local synthetic field-agent demonstration; telemetry-only registration.",
        )
        created = True
        record = client.agents.get(agent_name=AGENT_ID)
    latest = getattr(getattr(record, "versions", None), "latest", None)
    definition = getattr(latest, "definition", None)
    if (
        getattr(record, "name", None) != AGENT_ID
        or getattr(definition, "kind", None) != "external"
        or getattr(definition, "otel_agent_id", None) != AGENT_ID
    ):
        raise FloorObservationError("External registration conflicts or cannot be verified; left unchanged.")
    return {"name": AGENT_ID, "otel_agent_id": AGENT_ID, "kind": "external",
            "created": created, "record_confirmed": True}


def build_ledger_query(records: list[dict], start: datetime, end: datetime) -> str:
    if start.tzinfo is None or end.tzinfo is None or not start < end:
        raise FloorObservationError("A positive explicit timezone-aware query window is required.")
    traces = sorted({row["trace_id"] for row in records})
    if not traces or len(traces) > 500 or any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value) for value in traces
    ):
        raise FloorObservationError("Expected ledger trace identities are missing or invalid.")
    ids = ",".join(json.dumps(value) for value in traces)
    return f'''union requests, dependencies
| where timestamp >= datetime({start.isoformat()}) and timestamp < datetime({end.isoformat()})
| where operation_Id in ({ids})
| project trace_id=tostring(operation_Id), span_id=tostring(id), name,
    agent_id=tostring(customDimensions["gen_ai.agent.id"]),
    runtime=tostring(customDimensions["contoso.runtime"]),
    model=coalesce(tostring(customDimensions["gen_ai.response.model"]),
                   tostring(customDimensions["gen_ai.request.model"])),
    operation=tostring(customDimensions["gen_ai.operation.name"])
| take {max(100, len(records) * 4)}'''


def compare_ledger_rows(records: list[dict], rows: list[dict]) -> dict:
    expected = {(row["trace_id"], row["span_id"]) for row in records}
    if not expected:
        raise FloorObservationError("An empty ledger is not evidence of delivery.")
    observed = {(row["trace_id"], row["span_id"]) for row in rows}
    matching = [row for row in rows if (row["trace_id"], row["span_id"]) in expected]
    methods = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
    support_prefixes = ("fastapi.", *(method + " " for method in methods))
    support = {(row["trace_id"], row["span_id"]) for row in records
               if isinstance(name := row.get("name"), str) and (
                   name in methods or name.startswith(support_prefixes))}
    invalid = [row for row in matching if (row["trace_id"], row["span_id"]) not in support and (
        row.get("agent_id") != AGENT_ID or row.get("runtime") != "local" or not row.get("model"))]
    missing = expected - observed
    return {
        "recorded_spans": len(expected), "arrived_spans": len(expected & observed),
        "missing_spans": len(missing), "attribute_failures": len(invalid),
        "duplicate_rows": len(rows) - len(observed),
        "support_span_count": len(support), "agent_or_unknown_span_count": len(expected - support),
        "attribute_scope": "Agent/model/tool and unknown spans require agent/runtime/model; known HTTP/FastAPI support spans still require arrival, not a fictional model.",
        "complete": not missing and not invalid,
        "missing_identities": [{"trace_id": trace_id, "span_id": span_id}
                               for trace_id, span_id in sorted(missing)],
    }


def query_ledger(client, resource_id: str, records: list[dict], start: datetime, end: datetime) -> dict:
    from azure.monitor.query import LogsQueryStatus

    query = build_ledger_query(records, start, end)
    result = client.query_resource(
        resource_id, query, timespan=(start, end), server_timeout=30,
        include_statistics=False, include_visualization=False,
    )
    if result.status != LogsQueryStatus.SUCCESS:
        raise FloorObservationError("Application Insights query was partial or failed; no count inferred.")
    rows = [dict(zip(table.columns, row, strict=True)) for table in result.tables for row in table.rows]
    verdict = compare_ledger_rows(records, rows)
    verdict.update(query=query, start=start.isoformat(), end=end.isoformat())
    return verdict
