"""Explicit local trace setup; imports and disabled configuration perform no I/O."""

from __future__ import annotations

import asyncio
import os
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from importlib.metadata import version
from typing import TYPE_CHECKING

from field_agent.clients import ConfigurationError

if TYPE_CHECKING:
    from azure.core.pipeline.transport import HttpTransport

_TURN: ContextVar[dict | None] = ContextVar("contoso_local_trace_turn", default=None)
_DISABLED_FEATURES = (
    "APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL",
    "APPLICATIONINSIGHTS_SDKSTATS_DISABLED",
    "APPLICATIONINSIGHTS_CONTROLPLANE_DISABLED",
    "APPLICATIONINSIGHTS_OPENTELEMETRY_RESOURCE_METRIC_DISABLED",
)


class LocalTelemetry:
    def __init__(self, resources: ExitStack | None = None, *, provider=None, exporter=None,
                 ledger=None, agent_id: str | None = None):
        self._resources = resources
        self._provider, self._exporter = provider, exporter
        self.ledger, self.agent_id = ledger, agent_id

    @property
    def status(self) -> dict:
        return self._status()

    @property
    def agent_status(self) -> dict:
        return self._status(agent_only=True)

    def _status(self, *, agent_only=False) -> dict:
        result = {
            "enabled": self._resources is not None,
            "reason": "Configured; offline delivery is not yet verified."
            if self._resources is not None else
            "Local telemetry is disabled; explicit opt-in and external configuration are required.",
        }
        if self.ledger is not None:
            result.update(self.ledger.status(agent_only=agent_only) if agent_only else self.ledger.status())
            result["agent_id"] = self.agent_id
            if result.get("storage_error"):
                result["reason"] = "Local telemetry cache persistence failed. Preserve the evidence; pending spans are not verified stored or delivered."
        return result

    @contextmanager
    def turn(self, session_id: str, *, offline: bool | None = None, beat: str | None = None,
             model_name: str | None = None):
        if (
            not isinstance(session_id, str) or not 1 <= len(session_id) <= 128
            or any(ord(char) < 32 for char in session_id)
            or (offline is not None and type(offline) is not bool)
            or (beat is not None and (not isinstance(beat, str) or beat not in {"0", "4"}))
            or (model_name is not None and (
                not isinstance(model_name, str) or not 1 <= len(model_name) <= 256
                or any(ord(char) < 32 for char in model_name)
            ))
        ):
            raise ConfigurationError("Invalid local telemetry turn attributes.")
        attributes = {
            "contoso.runtime": "local", "contoso.session_id": session_id,
            "contoso.device": "surface-laptop-ultra", "contoso.cost_usd": 0.0,
        }
        if offline is not None:
            attributes["contoso.offline"] = offline
        if beat is not None:
            attributes["contoso.beat"] = beat
        if self.agent_id is not None:
            attributes["gen_ai.agent.id"] = self.agent_id
            attributes["gen_ai.agent.name"] = self.agent_id
        if model_name is not None:
            attributes["gen_ai.request.model"] = model_name
        token = _TURN.set(attributes if self._resources is not None else None)
        try:
            yield
        finally:
            _TURN.reset(token)

    async def force_flush(self, timeout_millis: int = 5_000) -> bool:
        if self._resources is None or self._provider is None or self._exporter is None:
            raise ConfigurationError("Local telemetry is not configured for flushing.")
        from opentelemetry.sdk.trace.export import SpanExportResult

        flushed = await asyncio.to_thread(self._provider.force_flush, timeout_millis)
        result = await asyncio.to_thread(self._exporter.export, ())
        accepted = self.ledger is None or self.ledger.status()["pending_spans"] == 0
        return bool(flushed) and result == SpanExportResult.SUCCESS and accepted

    async def aclose(self) -> None:
        resources, self._resources = self._resources, None
        if resources is not None:
            from azure.core.exceptions import AzureError

            try:
                await asyncio.to_thread(resources.close)
            except (AzureError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
                # Exporter/identity exception messages may contain external configuration.
                raise ConfigurationError("Local trace shutdown failed; delivery is unverified.") from None


def _environment(stack: ExitStack, name: str, value: str) -> None:
    previous = os.environ.get(name)
    os.environ[name] = value

    def restore():
        if previous is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = previous

    stack.callback(restore)


def _turn_processor(ledger=None):
    from opentelemetry.sdk.trace import SpanProcessor

    class TurnProcessor(SpanProcessor):
        def on_start(self, span, parent_context=None):
            attributes = _TURN.get()
            if attributes is not None:
                span.set_attributes(attributes)

        def on_end(self, span):
            if ledger is not None:
                ledger.finished(span)

    return TurnProcessor()


def configure_local_telemetry(*, connection_string: str | None = None,
                              transport: HttpTransport | None = None) -> LocalTelemetry:
    """Only explicit environment configuration enables an owned Azure exporter.

    Connection strings are supplied by the operator's external secure cache;
    this function never discovers, retrieves, prints or writes them.
    """
    enabled = os.environ.get("LOCAL_TELEMETRY_ENABLED", "0")
    if enabled not in {"0", "1"}:
        raise ConfigurationError("LOCAL_TELEMETRY_ENABLED must be 0 or 1.")
    if enabled == "0":
        return LocalTelemetry()
    connection_string = (
        connection_string if connection_string is not None
        else os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING", "")
    ).strip()
    if not connection_string:
        raise ConfigurationError("Enabled local telemetry requires external Application Insights configuration.")
    try:
        from azure.core.exceptions import AzureError
    except ImportError:
        raise ConfigurationError("The pinned local telemetry dependencies are required.") from None
    from .model_manager import LocalRuntimeError, safe_output_path

    storage_directory = os.environ.get("TELEMETRY_DIR")
    if not storage_directory:
        raise ConfigurationError("TELEMETRY_DIR must name a separate approved OUTPUTS directory.")
    try:
        directory = safe_output_path(storage_directory)
        for setting in ("LOCAL_DATA_DIR", "OUTBOX_DIR"):
            if os.environ.get(setting):
                other = safe_output_path(os.environ[setting])
                if directory.is_relative_to(other) or other.is_relative_to(directory):
                    raise ConfigurationError("Telemetry, snapshot and outbox directories must be separate.")
    except LocalRuntimeError:
        raise ConfigurationError("TELEMETRY_DIR must be an unlinked absolute OUTPUTS path.") from None

    resources = ExitStack()
    try:
        # Match the existing bounded exporter in work_orders.telemetry. The
        # distro enables resource discovery/auxiliary services inappropriate offline.
        if version("opentelemetry-sdk") != "1.45.1":
            raise ConfigurationError("Bounded local trace shutdown requires OpenTelemetry SDK 1.45.1.")
        for name in _DISABLED_FEATURES:
            _environment(resources, name, "true")
        from agent_framework.observability import enable_instrumentation
        from azure.identity import DefaultAzureCredential
        from azure.monitor.opentelemetry.exporter import (
            ApplicationInsightsSampler,
            AzureMonitorTraceExporter,
        )
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        if not isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
            raise ConfigurationError("Local console telemetry requires its own process trace provider.")
        directory.mkdir(parents=True, exist_ok=True)
        ledger = None
        ledger_path = os.environ.get("LOCAL_TELEMETRY_LEDGER")
        agent_id = "contoso-field-agent-local" if ledger_path else None
        if ledger_path:
            from .span_ledger import SpanLedger, observed_exporter_type

            path = safe_output_path(ledger_path)
            if path.is_relative_to(directory) or path.is_dir():
                raise ConfigurationError("The span ledger must be a file outside the exporter cache.")
            ledger = SpanLedger(path, directory)
        provider = TracerProvider(
            resource=Resource({"service.name": agent_id or "contoso-field-agent"}),
            sampler=ApplicationInsightsSampler(1.0), shutdown_on_exit=False,
        )
        provider_stopped = False

        def shutdown_provider():
            nonlocal provider_stopped
            if not provider_stopped:
                provider_stopped = True
                provider.shutdown()

        resources.callback(shutdown_provider)
        processor = None

        def worker_stopped():
            # A timed-out worker must retain its live transport and identity.
            return processor is None or not processor._batch_processor._worker_thread.is_alive()

        credential = DefaultAzureCredential(
            exclude_interactive_browser_credential=True, connection_timeout=2,
            read_timeout=2, process_timeout=2, retry_total=0, logging_enable=False,
        )
        resources.callback(lambda: credential.close() if worker_stopped() else None)
        exporter_class = observed_exporter_type(AzureMonitorTraceExporter) if ledger else AzureMonitorTraceExporter
        exporter = exporter_class(
            **({"span_ledger": ledger} if ledger is not None else {}),
            **({"transport": transport} if transport is not None else {}),
            connection_string=connection_string, credential=credential, tracer_provider=provider,
            disable_offline_storage=False, storage_directory=str(directory),
            storage_retention_period=48 * 60 * 60, storage_min_retry_interval=60,
            timeout=2, read_timeout=2, retry_total=0, logging_enable=False,
        )
        resources.callback(lambda: exporter.client.close() if worker_stopped() else None)

        class BoundedBatchSpanProcessor(BatchSpanProcessor):
            def shutdown(self):
                self._batch_processor.shutdown(timeout_millis=5_000)
                if self._batch_processor._worker_thread.is_alive():
                    raise ConfigurationError("Local trace shutdown timed out; delivery is unverified.")

        processor = BoundedBatchSpanProcessor(
            exporter, max_queue_size=128, max_export_batch_size=32, schedule_delay_millis=5_000,
            export_timeout_millis=2_000,
        )
        provider.add_span_processor(_turn_processor(ledger))
        provider.add_span_processor(processor)
        # Stop the worker before closing its transport and credential.
        resources.callback(shutdown_provider)
        enable_instrumentation(enable_sensitive_data=True, enable_message_events=True, force=True)
        trace.set_tracer_provider(provider)
        if trace.get_tracer_provider() is not provider:
            raise ConfigurationError("Local console trace provider could not be installed.")
        return LocalTelemetry(resources.pop_all(), provider=provider, exporter=exporter,
                              ledger=ledger, agent_id=agent_id)
    except (AzureError, ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
        try:
            resources.close()
        except (AzureError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
            raise ConfigurationError("Local trace startup cleanup failed; delivery is unverified.") from None
        raise ConfigurationError("Local trace startup failed; external configuration was not logged.") from None
