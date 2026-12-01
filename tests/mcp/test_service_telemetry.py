"""Real pinned exporter/AF pipeline with closed network and synthetic transport data."""

import asyncio
import builtins
import json
import os
import socket
import threading
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
import pytest
from azure.core.exceptions import ServiceRequestError
from opentelemetry import trace
from opentelemetry.util._once import Once
from test_cloud_diagnosis import (
    CLIENT_ID,
    MIRID,
    OID,
    PAYLOAD,
    PIN,
    RESULT,
    ROUTER,
    Table,
    make_tool,
    settings,
)
from test_cloud_diagnosis import sdk_wire as _sdk_wire
from test_cloud_diagnosis import service_token as _service_token

from mcp_servers.common import runtime
from mcp_servers.common.models import DeepDiagnosisArgs, ToolError
from mcp_servers.common.runtime import ServerContext, ServerSettings
from mcp_servers.work_orders import diagnosis, server, telemetry

sdk_wire = _sdk_wire
service_token = _service_token

CONNECTION = (
    "InstrumentationKey=00000000-0000-0000-0000-000000000002;"
    "IngestionEndpoint=https://westus3-0.in.applicationinsights.azure.com/"
)


@pytest.fixture(autouse=True)
def closed_network(monkeypatch):
    # Windows creates a loopback socketpair for the event loop itself.
    loop = asyncio.new_event_loop()
    run = asyncio.run
    monkeypatch.setattr(asyncio, "run", lambda coro: run(coro, loop_factory=lambda: loop))
    def forbidden(*args, **kwargs):
        pytest.fail("Offline telemetry regression attempted a socket connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", None)
    monkeypatch.setattr(trace, "_TRACER_PROVIDER_SET_ONCE", Once())
    monkeypatch.delenv("OTEL_PYTHON_TRACER_PROVIDER", raising=False)
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    yield
    if not loop.is_closed():
        loop.close()


@pytest.fixture
def exporter_sdk():
    exporter = pytest.importorskip("azure.monitor.opentelemetry.exporter")
    pytest.importorskip("agent_framework.observability")
    return exporter


@pytest.fixture
def blocked_cloud_sdk_imports(monkeypatch):
    original = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name.startswith((
            "azure.monitor", "azure.identity", "agent_framework", "opentelemetry.sdk",
        )):
            pytest.fail(f"Guarded service path imported an optional cloud SDK: {name}")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)


@pytest.fixture
def monitor(monkeypatch, exporter_sdk):
    from azure.monitor.opentelemetry.exporter._generated.exporter.models import TrackResponse

    exporter_type = exporter_sdk.AzureMonitorTraceExporter
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", CONNECTION)
    state = {"exporters": [], "batches": [], "spans": [], "failure": False, "closed": []}

    def create(**kwargs):
        native = exporter_type(**kwargs)
        state["exporters"].append((native, kwargs))

        def track(envelopes, **kwargs):
            state["batches"].append(envelopes)
            if state["failure"]:
                raise ServiceRequestError("synthetic-secret-export-response")
            return TrackResponse(
                items_received=len(envelopes), items_accepted=len(envelopes), errors=[],
            )

        monkeypatch.setattr(native.client, "track", track)
        export = native.export

        def capture(spans):
            state["spans"].extend(spans)
            return export(spans)

        monkeypatch.setattr(native, "export", capture)
        close = native.client.close

        def closed():
            state["closed"].append(True)
            close()

        monkeypatch.setattr(native.client, "close", closed)
        return native

    monkeypatch.setattr("azure.monitor.opentelemetry.exporter.AzureMonitorTraceExporter", create)
    return state


def test_disabled_service_never_initializes_credentials_exporter_or_cloud_configuration(
    monkeypatch, blocked_cloud_sdk_imports,
):
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "invalid-synthetic-secret")
    before = dict(os.environ)

    async def scenario():
        async with telemetry.service_lifespan(ServerSettings()):
            assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)
            tools = server.create_tools(ServerContext(None, None, ServerSettings()))
            assert [tool.name for tool in tools] == [
                "get_asset", "get_work_orders", "get_vibration_trend",
            ]

    asyncio.run(scenario())
    assert dict(os.environ) == before


@pytest.mark.parametrize("connection", [
    "", "synthetic-secret", "InstrumentationKey=synthetic-secret",
    CONNECTION.replace("https:", "http:"),
    CONNECTION.replace(".in.applicationinsights.azure.com/", ".example.com/"),
    CONNECTION + "?sig=synthetic-secret",
    CONNECTION + ";InstrumentationKey=00000000-0000-0000-0000-000000000003",
    CONNECTION + ";AADAudience=https://synthetic-secret.example.com",
])
def test_invalid_or_missing_component_configuration_fails_without_sdk_or_secret_echo(
    connection, monkeypatch, caplog, blocked_cloud_sdk_imports,
):
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", connection)

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            pytest.fail("Invalid telemetry configuration started")

    with pytest.raises(ToolError) as caught:
        asyncio.run(scenario())
    assert caught.value.code == "telemetry_configuration"
    assert "synthetic-secret" not in str(caught.value) + caplog.text
    assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)


def test_native_exporter_is_aad_only_bounded_without_disk_or_extra_workers(monitor, monkeypatch):
    from azure.identity import ManagedIdentityCredential

    credentials = []
    closes = []
    original = ManagedIdentityCredential

    def managed(**kwargs):
        credential = original(**kwargs)
        credentials.append((credential, kwargs))
        close = credential.close

        def closed():
            closes.append(True)
            close()

        monkeypatch.setattr(credential, "close", closed)
        return credential

    monkeypatch.setattr("azure.identity.ManagedIdentityCredential", managed)
    monkeypatch.setattr(
        "azure.identity.DefaultAzureCredential", lambda **kwargs: pytest.fail("Developer fallback"),
    )
    monkeypatch.setenv("APPLICATIONINSIGHTS_AUTHENTICATION_STRING", "invalid-synthetic-secret")
    workers = set(threading.enumerate())

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            native, kwargs = monitor["exporters"][0]
            assert native._credential is credentials[0][0]
            assert kwargs["disable_offline_storage"] is True
            assert native.storage is None and native._storage_directory is None
            assert kwargs["timeout"] == kwargs["read_timeout"] == 5
            assert kwargs["retry_total"] == 0 and kwargs["logging_enable"] is False
            assert native._should_collect_stats() is False
            assert native._should_collect_customer_sdkstats() is False
            assert native._should_collect_otel_resource_metric() is False
            provider = trace.get_tracer_provider()
            assert provider.resource.attributes["service.name"] == telemetry.SERVICE_NAME
            with trace.get_tracer("synthetic").start_as_current_span("execute_tool"):
                pass
            assert not monitor["batches"]

    asyncio.run(scenario())
    assert credentials[0][1]["client_id"] == CLIENT_ID and closes == [True]
    assert monitor["batches"] and monitor["closed"] == [True]
    assert set(threading.enumerate()) <= workers


def test_startup_exporter_error_closes_owned_credential_and_redacts_error(
    monkeypatch, caplog, exporter_sdk,
):
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", CONNECTION)
    closed = []

    class Credential:
        def __init__(self, **kwargs):
            pass

        def close(self):
            closed.append(True)

    def unavailable(**kwargs):
        raise RuntimeError("synthetic-secret-initialization")

    monkeypatch.setattr("azure.identity.ManagedIdentityCredential", Credential)
    monkeypatch.setattr("azure.monitor.opentelemetry.exporter.AzureMonitorTraceExporter", unavailable)

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            pytest.fail("Unavailable exporter started")

    with pytest.raises(ToolError) as caught:
        asyncio.run(scenario())
    assert caught.value.code == "telemetry_configuration" and closed == [True]
    assert "synthetic-secret" not in str(caught.value) + caplog.text


@pytest.mark.parametrize("failure", ["response", "timeout"])
def test_export_failure_is_logged_and_shutdown_is_not_a_success(monitor, caplog, monkeypatch, failure):
    monitor["failure"] = True

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            if failure == "timeout":
                def timeout(spans):
                    raise TimeoutError("synthetic-secret-export-timeout")

                monkeypatch.setattr(monitor["exporters"][0][0], "export", timeout)
            with trace.get_tracer("synthetic").start_as_current_span("execute_tool"):
                pass

    with pytest.raises(ToolError) as caught:
        asyncio.run(scenario())
    assert caught.value.code == "telemetry_unavailable"
    assert "trace export failed" in caplog.text
    assert "synthetic-secret" not in str(caught.value) + caplog.text
    assert monitor["closed"] == [True]


def test_export_boundary_drops_contents_events_exception_text_and_resource_inputs(monitor):
    async def scenario():
        async with telemetry.service_lifespan(settings()):
            with trace.get_tracer("synthetic").start_as_current_span(
                "synthetic-secret-name", record_exception=False, set_status_on_exception=False,
            ) as span:
                span.set_attribute("gen_ai.input.messages", "synthetic-secret-prompt")
                span.set_attribute("gen_ai.output.messages", "synthetic-secret-answer")
                span.set_attribute("idempotency_key", "synthetic-secret-key")
                span.set_attribute("authorization", "synthetic-secret-jwt")
                span.set_attribute("gen_ai.response.model", ["synthetic-secret"])
                span.set_attribute("diagnosis.error.family", "synthetic-secret-family")
                span.set_attribute("diagnosis.error.provider_code", "synthetic-secret-code")
                span.set_attribute("diagnosis.error.provider_type_present", "synthetic-secret")
                span.set_attribute("http.response.status_code", True)
                span.set_attribute("diagnosis.request.input_sha256", "synthetic-secret")
                span.add_event("synthetic-secret-event", {"evidence": "synthetic-secret-evidence"})
                span.set_status(trace.Status(trace.StatusCode.ERROR, "synthetic-secret-exception"))
            for invalid_status in (True, 99, 600, "synthetic-secret"):
                with trace.get_tracer("synthetic").start_as_current_span("execute_tool") as span:
                    span.set_attribute("diagnosis.error.family", "synthetic-secret-family")
                    span.set_attribute("diagnosis.error.provider_type", "synthetic-secret-type")
                    span.set_attribute("diagnosis.error.provider_code", "synthetic-secret-code")
                    span.set_attribute("diagnosis.error.provider_code_present", "synthetic-secret")
                    span.set_attribute("http.response.status_code", True)
                    span.set_attribute("diagnosis.error.http_status", invalid_status)
                    span.set_attribute("diagnosis.request.endpoint_sha256", "synthetic-secret")
                    span.set_attribute("diagnosis.token.audience", "synthetic-secret")
                    span.set_attribute("diagnosis.token.oid_sha256", "synthetic-secret")
                    span.set_attribute("diagnosis.token.exp", invalid_status)
                    span.set_attribute("diagnosis.error.authorization_action", "synthetic-secret")
                    span.set_attribute("diagnosis.error.apim_request_id", "synthetic-secret")
                    span.add_event("exception", {"exception.message": "synthetic-secret-event"})
                    span.set_status(trace.Status(
                        trace.StatusCode.ERROR, "synthetic-secret-description",
                    ))

    asyncio.run(scenario())
    exported = monitor["spans"]
    assert exported and exported[0].status.status_code is trace.StatusCode.ERROR
    assert exported[0].events == () and exported[0].links == ()
    assert "synthetic-secret" not in str([
        (span.name, span.attributes, span.resource.attributes, span.status.description)
        for span in exported
    ])
    assert all(not span.events and not span.links for span in exported)
    assert all("http.response.status_code" not in span.attributes for span in exported)
    assert all("diagnosis.error.http_status" not in span.attributes for span in exported)
    envelopes = [item.as_dict() for batch in monitor["batches"] for item in batch]
    assert all(
        "diagnosis.error.http_status" not in item["data"]["baseData"]["properties"]
        for item in envelopes
    )


@pytest.mark.parametrize("nested_error", [False, True])
def test_actual_sdk_failures_retain_only_vetted_metadata_without_retry(
    monitor, sdk_wire, caplog, nested_error,
):
    requests, response = sdk_wire
    if nested_error:
        response.update(
            response_status="failed", output=[],
            error={"type": "server_error", "code": "server_error",
                   "message": "synthetic-secret-nested-error", "param": "synthetic-secret-param"},
        )
    else:
        response["status"] = 403

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            tool = make_tool()
            with pytest.raises(ToolError) as caught:
                await tool.handler(DeepDiagnosisArgs(**PAYLOAD))
            assert caught.value.code == (
                "invalid_response" if nested_error else "diagnosis_unavailable"
            )
            assert "synthetic-secret" not in str(caught.value)

    asyncio.run(scenario())
    assert len(requests) == 1
    span, = [item for item in monitor["spans"] if item.name == "execute_tool"]
    assert span.attributes["model_calls"] == 1
    assert span.attributes["served_from"] == "model"
    assert span.status.status_code is trace.StatusCode.ERROR and span.status.description is None
    expected = "server_error" if nested_error else "permission_denied"
    for field in ("type", "code"):
        assert span.attributes[f"diagnosis.error.provider_{field}"] == expected
        assert span.attributes[f"diagnosis.error.provider_{field}_present"] is True
    if nested_error:
        assert span.attributes["diagnosis.error.family"] == "diagnosis_cache.ledger.DiagnosisError"
        # Responses objects retain the nested error, not the original HTTP response/status.
        assert span.attributes["diagnosis.error.http_status_present"] is False
        assert "http.response.status_code" not in span.attributes
        assert "diagnosis.error.http_status" not in span.attributes
    else:
        assert span.attributes["diagnosis.error.family"] == (
            "agent_framework.exceptions.ChatClientException"
        )
        assert span.attributes["diagnosis.error.cause_family"] == "openai.PermissionDeniedError"
        assert span.attributes["diagnosis.error.cause_present"] is True
        assert span.attributes["diagnosis.error.http_status_present"] is True
        assert span.attributes["http.response.status_code"] == 403
    assert len(span.attributes["diagnosis.request.input_sha256"]) == 64
    assert len(span.attributes["diagnosis.request.endpoint_sha256"]) == 64
    envelopes = [item.as_dict() for batch in monitor["batches"] for item in batch]
    assert any(
        item["data"]["baseData"]["properties"].get("diagnosis.error.provider_code") == expected
        for item in envelopes
    )
    converted, = [
        item["data"]["baseData"] for item in envelopes
        if item["data"]["baseData"]["name"] == "execute_tool"
    ]
    assert converted["success"] is False
    if nested_error:
        assert "diagnosis.error.http_status" not in converted["properties"]
    else:
        assert converted["properties"]["diagnosis.error.http_status"] == "403"
        assert span.attributes["diagnosis.error.http_status"] == 403
    assert "synthetic-secret" not in json.dumps(envelopes) + caplog.text
    assert all(not item.events and not item.links for item in monitor["spans"])


def test_actual_project_token_path_exports_claim_hashes_without_changing_model_authentication(
    monitor, sdk_wire, service_token,
):
    from hashlib import sha256

    from azure.core.credentials import AccessToken

    requests, response = sdk_wire
    response["use_project_token"] = True

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            tool = make_tool()
            assert await tool.handler(DeepDiagnosisArgs(**PAYLOAD)) == RESULT
            service_token["token"] = AccessToken("opaque-synthetic-token", 2000000000)
            assert await tool.handler(DeepDiagnosisArgs(**PAYLOAD)) == RESULT

    asyncio.run(scenario())
    assert len(requests) == 2 and requests[1].headers["authorization"] == (
        "Bearer opaque-synthetic-token"
    )
    assert not service_token["calls"]
    assert service_token["info_calls"] == [((diagnosis.AI_SCOPE,), {"options": {}})] * 2
    assert service_token["constructed"] == [{"client_id": CLIENT_ID}] * 2
    assert service_token["closed"] == [True, True]
    spans = [span for span in monitor["spans"] if span.name == "execute_tool"]
    first, second = [span.attributes for span in spans]
    assert first["diagnosis.token.status"] == "available"
    assert first["diagnosis.token.oid_sha256"] == sha256(OID.lower().encode()).hexdigest()
    assert first["diagnosis.token.xms_mirid_sha256"] == sha256(MIRID.lower().encode()).hexdigest()
    assert first["diagnosis.token.audience"] == "https://ai.azure.com"
    assert first["diagnosis.token.exp"] == 2000000000
    assert first["diagnosis.token.oid_hash_method"] == "sha256:utf8:uuid-lowercase"
    assert second["diagnosis.token.status"] == "unavailable"
    assert second["diagnosis.token.reason"] == "opaque_or_malformed"
    assert "diagnosis.token.oid_sha256" not in second
    exported = json.dumps([item.as_dict() for batch in monitor["batches"] for item in batch])
    assert all(value not in exported for value in (OID, MIRID, "opaque-synthetic-token"))


def test_actual_sdk_forbidden_retains_only_vetted_action_identity_scope_and_headers(
    monitor, sdk_wire, caplog,
):
    from hashlib import sha256

    _, response = sdk_wire
    scope = (
        "/subscriptions/00000000-0000-0000-0000-000000000003/resourceGroups/synthetic-rg/"
        "providers/Microsoft.CognitiveServices/accounts/synthetic-account"
    )
    action = "Microsoft.CognitiveServices/accounts/AIServices/agents/write"
    response.update(
        status=403, headers={
            "x-ms-error-code": "AuthorizationFailed",
            "apim-request-id": "00000000-0000-0000-0000-000000000010",
            "x-ms-request-id": "synthetic-secret-header",
            "x-ms-region": "westus3",
            "www-authenticate": "synthetic-secret-auth",
        },
        error={
            "type": "permission_denied", "code": "synthetic-secret-code",
            "message": f"The principal '{OID}' lacks data action '{action}' on resource '{scope}'.",
            "private": "synthetic-secret-body Bearer synthetic-secret-jwt",
        },
    )

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            with pytest.raises(ToolError) as caught:
                await make_tool().handler(DeepDiagnosisArgs(**PAYLOAD))
            assert caught.value.code == "diagnosis_unavailable"
            for operation in ("read", "write"):
                response["error"]["message"] = (
                    "Lacks data action "
                    f"'Microsoft.CognitiveServices/accounts/AIServices/agents/storage/{operation}'"
                )
                with pytest.raises(ToolError):
                    await make_tool().handler(DeepDiagnosisArgs(**PAYLOAD))
            response["error"]["message"] = (
                "Unknown action Microsoft.CognitiveServices/accounts/unknown/synthetic-secret-action"
            )
            response["headers"]["x-ms-region"] = "synthetic-secret-region"
            with pytest.raises(ToolError):
                await make_tool().handler(DeepDiagnosisArgs(**PAYLOAD))

    asyncio.run(scenario())
    first, storage_read, storage_write, second = [
        span.attributes for span in monitor["spans"] if span.name == "execute_tool"
    ]
    assert first["diagnosis.error.http_status"] == 403
    assert first["diagnosis.error.authorization_action"] == action
    assert first["diagnosis.error.authorization_code"] == "AuthorizationFailed"
    assert first["diagnosis.error.x_ms_error_code"] == "AuthorizationFailed"
    assert first["diagnosis.error.authorization_message"] == (
        f"The principal '[redacted]' lacks data action '{action}' on resource '[redacted]'."
    )
    assert first["diagnosis.error.authorization_message_source"] == "sdk_body"
    assert first["diagnosis.error.authorization_message_present"] is True
    assert first["diagnosis.error.authorization_message_redacted"] is True
    assert first["diagnosis.error.authorization_message_unrecognized"] is False
    assert first["diagnosis.error.authorization_message_truncated"] is False
    assert first["diagnosis.error.principal_sha256"] == sha256(OID.lower().encode()).hexdigest()
    assert first["diagnosis.error.scope_sha256"] == sha256(scope.lower().encode()).hexdigest()
    assert first["diagnosis.error.apim_request_id"] == "00000000-0000-0000-0000-000000000010"
    assert first["diagnosis.error.x_ms_request_id_present"] is True
    assert first["diagnosis.error.x_ms_request_id"] == "unknown"
    assert first["diagnosis.error.region"] == "westus3"
    for operation, attributes in (("read", storage_read), ("write", storage_write)):
        assert attributes["diagnosis.error.authorization_action"] == (
            f"Microsoft.CognitiveServices/accounts/AIServices/agents/storage/{operation}"
        )
    assert second["diagnosis.error.authorization_action_present"] is True
    assert second["diagnosis.error.authorization_action"] == "unknown"
    assert second["diagnosis.error.region"] == "unknown"
    assert second["diagnosis.error.authorization_message"] == (
        "[redacted: unrecognized authorization message]"
    )
    assert second["diagnosis.error.authorization_message_unrecognized"] is True
    envelopes = [item.as_dict() for batch in monitor["batches"] for item in batch]
    records = [
        item["data"]["baseData"]["properties"] for item in envelopes
        if item["data"]["baseData"]["name"] == "execute_tool"
    ]
    assert records[0]["diagnosis.error.authorization_message"] == (
        first["diagnosis.error.authorization_message"]
    )
    assert records[0]["diagnosis.error.x_ms_error_code"] == "AuthorizationFailed"
    assert records[0]["diagnosis.error.authorization_message_redacted"] == "True"
    assert type(first["diagnosis.request.model_input_bytes"]) is int
    assert type(first["diagnosis.request.elapsed_ms"]) is int
    exported = json.dumps([item.as_dict() for batch in monitor["batches"] for item in batch])
    assert all(value not in exported + caplog.text for value in (
        OID, scope, "synthetic-secret", "www-authenticate",
    ))


def test_exporter_revalidates_authorization_message_and_observation_fields(monitor):
    async def scenario():
        async with telemetry.service_lifespan(settings()):
            with trace.get_tracer("test").start_as_current_span("execute_tool") as span:
                span.set_attributes({
                    "diagnosis.error.http_status": 403,
                    "diagnosis.error.authorization_message":
                        "Forbidden\nBearer synthetic-secret-token operator@example.invalid "
                        "password=synthetic-secret-password ?sig=synthetic-secret-query",
                    "diagnosis.error.authorization_message_source": ["synthetic-secret-source"],
                    "diagnosis.error.authorization_message_present": False,
                    "diagnosis.error.authorization_message_redacted": False,
                    "diagnosis.error.authorization_message_unrecognized": False,
                    "diagnosis.error.x_ms_error_code": "synthetic-secret-code",
                    "diagnosis.error.x_ms_error_code_present": True,
                    "diagnosis.request.model_input_bytes": True,
                    "diagnosis.request.elapsed_ms": -1,
                    "diagnosis.request.model_input_measurement": "synthetic-secret-scope",
                })
                span.set_status(trace.Status(trace.StatusCode.ERROR))

    asyncio.run(scenario())
    span, = monitor["spans"]
    prefix = "diagnosis.error.authorization_message"
    assert span.attributes[prefix] == "Forbidden\n[redacted: unrecognized authorization message]"
    assert span.attributes[f"{prefix}_source"] == "unavailable"
    assert span.attributes[f"{prefix}_present"] is True
    assert span.attributes[f"{prefix}_redacted"] is True
    assert span.attributes[f"{prefix}_unrecognized"] is True
    assert span.attributes["diagnosis.error.x_ms_error_code"] == "unknown"
    assert "diagnosis.request.model_input_bytes" not in span.attributes
    assert "diagnosis.request.elapsed_ms" not in span.attributes
    assert "diagnosis.request.model_input_measurement" not in span.attributes
    exported = json.dumps([item.as_dict() for batch in monitor["batches"] for item in batch])
    assert all(value not in exported for value in ("synthetic-secret", "operator@", "Bearer"))


def test_actual_sdk_observes_message_bytes_and_elapsed_without_modifying_request(
    monitor, sdk_wire, monkeypatch,
):
    captured = []
    native_observation = diagnosis._model_observation

    def observe(span):
        middleware = native_observation(span)
        process = middleware.process

        async def capture(context, call_next):
            captured.append([message.to_dict() for message in context.messages])
            await process(context, call_next)

        middleware.process = capture
        return middleware

    times = iter((10_000_000, 12_345_678))
    monkeypatch.setattr(diagnosis, "_model_observation", observe)
    monkeypatch.setattr(diagnosis, "perf_counter_ns", lambda: next(times))
    requests, _ = sdk_wire

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            assert await make_tool().handler(DeepDiagnosisArgs(**PAYLOAD)) == (
                RESULT
            )

    asyncio.run(scenario())
    span, = [item for item in monitor["spans"] if item.name == "execute_tool"]
    measured = len(json.dumps(
        captured[0], ensure_ascii=False, allow_nan=False, separators=(",", ":"),
    ).encode("utf-8"))
    assert span.attributes["diagnosis.request.model_input_bytes"] == measured
    assert measured > len(diagnosis._encode(PAYLOAD).encode("utf-8"))
    assert span.attributes["diagnosis.request.model_input_measurement"] == (
        "sdk-chat-messages-json-utf8"
    )
    assert span.attributes["diagnosis.request.elapsed_ms"] == 2
    assert span.attributes["diagnosis.request.elapsed_measurement"] == "sdk-chat-call"
    assert not any(key.startswith("diagnosis.error.") for key in span.attributes)
    assert len(requests) == 1
    wire = json.loads(requests[0].content)
    assert wire["store"] is False and wire["max_output_tokens"] == 2048
    envelopes = [item.as_dict() for batch in monitor["batches"] for item in batch]
    properties, = [
        item["data"]["baseData"]["properties"] for item in envelopes
        if item["data"]["baseData"]["name"] == "execute_tool"
    ]
    assert properties["diagnosis.request.model_input_bytes"] == str(measured)
    assert properties["diagnosis.request.elapsed_ms"] == "2"
    assert PAYLOAD["question"] not in json.dumps(envelopes)
    assert PAYLOAD["evidence"] not in json.dumps(envelopes)


@pytest.mark.parametrize("model,verdict,classification", [
    (PIN, "match", "public"), ("model-router", "unknown", "public"),
    ("claude-opus-5-1", "mismatch", "public"),
    ("gpt-6-astra-private-customer", "match", "unrecognized"),
    ("synthetic-secret-provider-id", "mismatch", "unrecognized"),
    (None, "unknown", "missing"), ("", "unknown", "missing"),
])
def test_model_observation_survives_native_monitor_conversion_before_verdict(
    monitor, sdk_wire, monkeypatch, caplog, model, verdict, classification,
):
    from hashlib import sha256

    _, response = sdk_wire
    response.update(header=None, model=model)
    classify = diagnosis.model_verdict
    observed_before_verdict = []

    def evidence_first(value, config):
        attributes = trace.get_current_span().attributes
        prefix = "diagnosis.provenance."
        assert json.loads(attributes[prefix + "type_chain"]) == [
            "AgentResponse", "ChatResponse", "Response",
        ]
        assert prefix + "model_verified" not in attributes
        assert attributes[prefix + "model_classification"] == classification
        if classification == "public":
            assert attributes[prefix + "model"] == value
        observed_before_verdict.append(True)
        return classify(value, config)

    monkeypatch.setattr(diagnosis, "model_verdict", evidence_first)

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            result = await make_tool().handler(DeepDiagnosisArgs(**PAYLOAD))
            assert result == {
                **RESULT, "model": model, "model_verified": verdict,
                "model_source": "response_body" if model is not None else None,
                "router": None, "router_source": None,
            }

    asyncio.run(scenario())
    assert observed_before_verdict == [True]
    span, = [item for item in monitor["spans"] if item.name == "execute_tool"]
    prefix = "diagnosis.provenance."
    assert span.status.status_code is not trace.StatusCode.ERROR
    assert span.attributes[prefix + "model_verified"] == verdict
    assert span.attributes[prefix + "model_classification"] == classification
    assert span.attributes[prefix + "model_present"] is (model is not None)
    assert span.attributes[prefix + "source"] == ("body_model" if model is not None else "missing")
    if model is not None:
        assert span.attributes[prefix + "model_sha256"] == sha256(model.encode()).hexdigest()
    if classification == "public":
        assert span.attributes[prefix + "model"] == model
        assert span.attributes[prefix + "body_model"] == model
        assert span.attributes[prefix + "sdk_model"] == model
        assert span.attributes["gen_ai.response.model"] == model
    else:
        assert prefix + "model" not in span.attributes
    envelopes = [item.as_dict() for batch in monitor["batches"] for item in batch]
    converted, = [
        item["data"]["baseData"] for item in envelopes
        if item["data"]["baseData"]["name"] == "execute_tool"
    ]
    assert converted["success"] is True
    assert converted["properties"][prefix + "model_verified"] == verdict
    assert json.loads(converted["properties"][prefix + "type_chain"]) == [
        "AgentResponse", "ChatResponse", "Response",
    ]
    if classification == "public":
        assert converted["properties"][prefix + "model"] == model
    if classification == "unrecognized":
        assert model not in json.dumps(envelopes) + caplog.text
    errors = [item for item in caplog.records if item.levelname == "ERROR"]
    assert bool(errors) is (verdict == "mismatch")
    assert "synthetic-secret" not in json.dumps(envelopes) + caplog.text


def test_header_body_and_sdk_are_separate_exact_vetted_export_fields(monitor, sdk_wire):
    _, response = sdk_wire
    response.update(header="GPT-6-ASTRA-2026-09-03", model="claude-opus-5-1")

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            result = await make_tool().handler(DeepDiagnosisArgs(**PAYLOAD))
            assert result["model"] == response["model"] and result["model_verified"] == "mismatch"
            assert result["router"] == response["header"]

    asyncio.run(scenario())
    span, = [item for item in monitor["spans"] if item.name == "execute_tool"]
    prefix = "diagnosis.provenance."
    assert span.attributes[prefix + "source"] == "body_model"
    assert span.attributes[prefix + "model"] == response["model"]
    assert span.attributes[prefix + "router"] == response["header"]
    assert span.attributes[prefix + "model_source"] == "response_body"
    assert span.attributes[prefix + "router_source"] == "served_model_header"
    assert prefix + "match_form" not in span.attributes
    assert span.attributes[prefix + "served_model"] == response["header"]
    assert span.attributes[prefix + "sdk_model"] == response["header"]
    assert span.attributes[prefix + "body_model"] == response["model"]


def test_captured_model_and_router_layers_export_exact_match_form(monitor, sdk_wire):
    async def scenario():
        async with telemetry.service_lifespan(settings()):
            result = await make_tool().handler(DeepDiagnosisArgs(**PAYLOAD))
            assert result == RESULT and "match_form" not in result

    asyncio.run(scenario())
    span, = [item for item in monitor["spans"] if item.name == "execute_tool"]
    prefix = "diagnosis.provenance."
    assert span.attributes[prefix + "schema_version"] == "diagnosis-provenance.v4"
    assert type(span.attributes[prefix + "wall_clock_date_in_request"]) is bool
    assert span.attributes[prefix + "model"] == PIN
    assert span.attributes[prefix + "body_model"] == PIN
    assert span.attributes[prefix + "sdk_model"] == ROUTER
    assert span.attributes[prefix + "router"] == ROUTER
    assert span.attributes[prefix + "served_model"] == ROUTER
    assert span.attributes[prefix + "model_source"] == "response_body"
    assert span.attributes[prefix + "router_source"] == "served_model_header"
    assert span.attributes[prefix + "model_verified"] == "match"
    assert span.attributes[prefix + "match_form"] == "exact_version"
    properties, = [
        item.as_dict()["data"]["baseData"]["properties"]
        for batch in monitor["batches"] for item in batch
        if item.as_dict()["data"]["baseData"]["name"] == "execute_tool"
    ]
    assert properties[prefix + "match_form"] == "exact_version"
    assert properties[prefix + "wall_clock_date_in_request"] == str(
        span.attributes[prefix + "wall_clock_date_in_request"],
    )
    assert properties[prefix + "model"] == PIN and properties[prefix + "router"] == ROUTER


@pytest.mark.parametrize("present", [False, True])
def test_private_wire_boolean_exports_without_request_body(
    monitor, sdk_wire, monkeypatch, caplog, present,
):
    when = datetime(2026, 11, 18, tzinfo=UTC) if present else datetime(2040, 1, 2, tzinfo=UTC)
    monkeypatch.setattr(diagnosis, "datetime", type("Clock", (), {
        "now": staticmethod(lambda tz: when),
    }))
    payload = {**PAYLOAD, "evidence": "synthetic-private-request-body"}

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            result = await make_tool().handler(DeepDiagnosisArgs(**payload))
            assert result.provenance["wall_clock_date_in_request"] is present
            assert set(result) == set(RESULT)

    asyncio.run(scenario())
    span, = [item for item in monitor["spans"] if item.name == "execute_tool"]
    key = "diagnosis.provenance.wall_clock_date_in_request"
    assert span.attributes[key] is present
    properties, = [
        item.as_dict()["data"]["baseData"]["properties"]
        for batch in monitor["batches"] for item in batch
        if item.as_dict()["data"]["baseData"]["name"] == "execute_tool"
    ]
    assert properties[key] == str(present)
    exported = json.dumps([
        item.as_dict() for batch in monitor["batches"] for item in batch
    ]) + caplog.text
    assert payload["evidence"] not in exported
    assert diagnosis._INSTRUCTIONS not in exported
    assert len(sdk_wire[0]) == 1


def test_model_call_counter_and_served_from_are_positive_exported_operation_evidence(
    monitor, sdk_wire, monkeypatch, tmp_path,
):
    from diagnosis_cache.ledger import DiagnosisLedger

    table = Table()

    @asynccontextmanager
    async def ledger(config):
        yield DiagnosisLedger(table)

    monkeypatch.setattr(diagnosis, "_ledger", ledger)

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            tool = make_tool()
            args = DeepDiagnosisArgs(**PAYLOAD, idempotency_key="operation-key")
            first = await tool.handler(args)
            replay = await tool.handler(args)
            assert first == replay == RESULT
            with pytest.raises(ToolError) as caught:
                await tool.handler(DeepDiagnosisArgs(
                    **{**PAYLOAD, "evidence": "changed"}, idempotency_key="operation-key",
                ))
            assert caught.value.code == "idempotency_conflict"

    asyncio.run(scenario())
    spans = [item for item in monitor["spans"] if item.name == "execute_tool"]
    assert [(span.attributes["model_calls"], span.attributes["served_from"]) for span in spans] == [
        (1, "model"), (0, "idempotency_store"), (0, "idempotency_conflict"),
    ]
    exported = [
        item.as_dict()["data"]["baseData"]["properties"]
        for batch in monitor["batches"] for item in batch
        if item.as_dict()["data"]["baseData"]["name"] == "execute_tool"
    ]
    assert [(item["model_calls"], item["served_from"]) for item in exported] == [
        ("1", "model"), ("0", "idempotency_store"), ("0", "idempotency_conflict"),
    ]
    assert "resp_test" not in json.dumps(exported)
    assert len(sdk_wire[0]) == 1
    (tmp_path / "operation-span-evidence.json").write_text(json.dumps({
        "spans": [{
            field: span.attributes[field] for field in ("model_calls", "served_from")
        } for span in spans],
        "exported": [{
            field: item[field] for field in ("model_calls", "served_from")
        } for item in exported],
    }, indent=2), encoding="utf-8")


@pytest.mark.parametrize("attributes", [
    {"model_calls": True, "served_from": "forged"},
    {"model_calls": "0", "served_from": None},
    {"model_calls": 2, "served_from": 1},
    {},
])
def test_operation_sanitizer_never_invents_zero_or_coerces_unknown_values(attributes):
    assert telemetry._safe_operation_attributes(attributes) == {}


@pytest.mark.parametrize("value", [0, 1, "false", None])
def test_export_sanitizer_never_coerces_missing_or_malformed_wire_boolean(value):
    key = "diagnosis.provenance.wall_clock_date_in_request"
    assert key not in telemetry._safe_provenance_attributes({key: value})
    assert key not in telemetry._safe_provenance_attributes({})


@pytest.mark.parametrize("body", [None, "", ROUTER])
def test_unknown_body_does_not_hide_populated_header_at_export(monitor, sdk_wire, body):
    _, response = sdk_wire
    response.update(model=body, header=ROUTER)

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            result = await make_tool().handler(DeepDiagnosisArgs(**PAYLOAD))
            assert result["answer"] and result["model"] == body
            assert result["model_verified"] == "unknown" and result["router"] == ROUTER

    asyncio.run(scenario())
    span, = [item for item in monitor["spans"] if item.name == "execute_tool"]
    prefix = "diagnosis.provenance."
    assert span.status.status_code is not trace.StatusCode.ERROR
    assert span.attributes[prefix + "router"] == ROUTER
    assert span.attributes[prefix + "served_model"] == ROUTER
    assert span.attributes[prefix + "sdk_model"] == ROUTER
    assert span.attributes[prefix + "model_present"] is (body is not None)
    assert span.attributes[prefix + "source"] == ("missing" if body is None else "body_model")
    assert prefix + "match_form" not in span.attributes


def test_exporter_revalidates_provenance_fields_instead_of_trusting_span_claims(monitor):
    from hashlib import sha256

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            with trace.get_tracer("test").start_as_current_span("execute_tool") as span:
                span.set_attributes({
                    "diagnosis.provenance.type_chain": '["synthetic-secret-type"]',
                    "diagnosis.provenance.source": "synthetic-secret-source",
                    "diagnosis.provenance.model_verified": "synthetic-secret-verdict",
                    "diagnosis.provenance.schema_version": "synthetic-secret-schema",
                    "diagnosis.provenance.model_source": "synthetic-secret-source",
                    "diagnosis.provenance.router_source": "synthetic-secret-source",
                    "diagnosis.provenance.match_form": "synthetic-secret-form",
                    "diagnosis.provenance.wall_clock_date_in_request": "synthetic-secret-body",
                    "diagnosis.provenance.router": "synthetic-secret-router",
                    "diagnosis.provenance.router_classification": "public",
                    "diagnosis.provenance.model": "synthetic-secret-model",
                    "diagnosis.provenance.model_classification": "public",
                    "diagnosis.provenance.model_sha256": "synthetic-secret-hash",
                    "gen_ai.response.model": "synthetic-secret-sdk-model",
                })

    asyncio.run(scenario())
    span, = monitor["spans"]
    prefix = "diagnosis.provenance."
    assert prefix + "type_chain" not in span.attributes
    assert prefix + "source" not in span.attributes
    assert prefix + "model_verified" not in span.attributes
    for field in (
        "schema_version", "model_source", "router_source", "match_form", "router",
        "wall_clock_date_in_request",
    ):
        assert prefix + field not in span.attributes
    assert prefix + "model" not in span.attributes
    assert span.attributes[prefix + "model_classification"] == "unrecognized"
    assert span.attributes[prefix + "model_sha256"] == sha256(b"synthetic-secret-model").hexdigest()
    assert "synthetic-secret" not in json.dumps([
        item.as_dict() for batch in monitor["batches"] for item in batch
    ])


def test_reobserving_immutable_winner_clears_losing_public_provenance_slots(monitor):
    from hashlib import sha256

    candidate = {
        "type_chain": ["AgentResponse", "ChatResponse", "Response"],
        "source": "body_model", "model": PIN, "sdk_model": ROUTER,
        "body_model": PIN, "served_model": ROUTER, "router": ROUTER,
        "model_source": "response_body", "router_source": "served_model_header",
        "wall_clock_date_in_request": True,
    }
    winner = {
        **candidate, "model": None, "body_model": None, "source": "missing", "model_source": None,
        "sdk_model": "synthetic-private-winner", "served_model": None,
        "router": None, "router_source": None,
    }
    winner.pop("wall_clock_date_in_request")

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            with trace.get_tracer("test").start_as_current_span("execute_tool") as span:
                telemetry.record_model_observation(span, candidate)
                telemetry.record_model_observation(span, winner)
                telemetry.record_model_verdict(span, "mismatch")

    asyncio.run(scenario())
    span, = monitor["spans"]
    prefix = "diagnosis.provenance."
    assert prefix + "model" not in span.attributes
    assert prefix + "sdk_model" not in span.attributes
    assert prefix + "body_model" not in span.attributes
    assert prefix + "router" not in span.attributes
    assert prefix + "router_sha256" not in span.attributes
    assert prefix + "model_source" not in span.attributes
    assert prefix + "router_source" not in span.attributes
    assert prefix + "body_model_sha256" not in span.attributes
    assert prefix + "wall_clock_date_in_request" not in span.attributes
    assert span.attributes[prefix + "body_model_present"] is False
    assert span.attributes[prefix + "sdk_model_sha256"] == sha256(b"synthetic-private-winner").hexdigest()
    assert "synthetic-private-winner" not in json.dumps([
        item.as_dict() for batch in monitor["batches"] for item in batch
    ])


def test_routing_membership_does_not_authorize_public_identifier_disclosure():
    config = diagnosis.DiagnosisConfig(
        settings(), frozenset({"gpt-private-customer-1"}), (("gpt-private-customer", "1"),),
    )
    assert diagnosis.model_verdict("gpt-private-customer-1", config) == "match"
    assert telemetry.public_model_identifier("gpt-private-customer-1", config) is False
    assert telemetry.public_model_identifier("GPT-6-ASTRA-2026-09-03", config) is True


def test_existing_provider_is_rejected_before_exporter_instead_of_silent_override(monitor, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider

    provider = TracerProvider(shutdown_on_exit=False)
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", provider)

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            pytest.fail("Existing trace provider was silently replaced")

    try:
        with pytest.raises(ToolError, match="own trace provider"):
            asyncio.run(scenario())
        assert monitor["exporters"] == [] and trace.get_tracer_provider() is provider
    finally:
        provider.shutdown()


def test_exporter_shutdown_error_is_redacted_and_transport_still_closes(monitor, monkeypatch, caplog):
    async def scenario():
        async with telemetry.service_lifespan(settings()):
            def shutdown():
                raise RuntimeError("synthetic-secret-shutdown")

            monkeypatch.setattr(monitor["exporters"][0][0], "shutdown", shutdown)

    with pytest.raises(ToolError) as caught:
        asyncio.run(scenario())
    assert caught.value.code == "telemetry_unavailable" and monitor["closed"] == [True]
    assert "synthetic-secret" not in str(caught.value) + caplog.text


def test_cancelled_service_drains_queued_trace_and_closes_transport(monitor):
    async def scenario():
        async with telemetry.service_lifespan(settings()):
            with trace.get_tracer("synthetic").start_as_current_span("execute_tool"):
                pass
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scenario())
    assert monitor["batches"] and monitor["closed"] == [True]


def test_shutdown_drain_is_actually_bounded_despite_sdk_ignored_flush_timeout(monitor, monkeypatch):
    monkeypatch.setattr(telemetry, "SHUTDOWN_TIMEOUT_MILLIS", 20)
    release = threading.Event()
    finished = threading.Event()

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            native = monitor["exporters"][0][0]

            def slow(spans):
                try:
                    release.wait(2)
                    from opentelemetry.sdk.trace.export import SpanExportResult

                    return SpanExportResult.SUCCESS
                finally:
                    finished.set()

            monkeypatch.setattr(native, "export", slow)
            with trace.get_tracer("synthetic").start_as_current_span("execute_tool"):
                pass

    started = time.monotonic()
    try:
        with pytest.raises(ToolError, match="bounded drain"):
            asyncio.run(scenario())
        assert time.monotonic() - started < 1
        assert monitor["closed"] == [True]
    finally:
        release.set()
        assert finished.wait(2)


def test_timed_out_export_worker_cannot_log_late_private_response(monitor, monkeypatch, caplog):
    monkeypatch.setattr(telemetry, "SHUTDOWN_TIMEOUT_MILLIS", 20)
    release = threading.Event()
    finished = threading.Event()

    async def scenario():
        async with telemetry.service_lifespan(settings()):
            native = monitor["exporters"][0][0]
            export = native.export

            def late_response(envelopes, **kwargs):
                release.wait(2)
                raise ServiceRequestError("synthetic-secret-late-response")

            def observe(spans):
                try:
                    return export(spans)
                finally:
                    finished.set()

            monkeypatch.setattr(native.client, "track", late_response)
            monkeypatch.setattr(native, "export", observe)
            with trace.get_tracer("synthetic").start_as_current_span("execute_tool"):
                pass

    try:
        with pytest.raises(ToolError, match="bounded drain"):
            asyncio.run(scenario())
    finally:
        release.set()
        assert finished.wait(2)
    assert "synthetic-secret" not in caplog.text


def test_authenticated_parent_service_tool_and_actual_sdk_chat_export_privacy(
    monitor, sdk_wire, monkeypatch,
):
    from agent_framework import observability

    monkeypatch.setenv("ENABLE_SENSITIVE_DATA", "true")
    monkeypatch.setenv("ENABLE_MESSAGE_EVENTS", "true")
    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "true")
    observability.disable_instrumentation()
    parent = "00-" + "1" * 32 + "-" + "2" * 16 + "-01"
    seen = []
    payload = {**PAYLOAD, "question": "synthetic-secret-prompt",
               "evidence": "synthetic-secret-evidence"}

    class Manager:
        def __init__(self, *args, **kwargs):
            pass

        @asynccontextmanager
        async def run(self):
            yield

        async def handle_request(self, scope, receive, send):
            seen.append(trace.get_current_span().get_span_context())
            tool = make_tool()
            result = await tool.handler(DeepDiagnosisArgs(**payload))
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": json.dumps(result).encode()})

    monkeypatch.setattr(runtime, "StreamableHTTPSessionManager", Manager)
    app = runtime.build_http_app(None, settings(), service_lifespan=telemetry.service_lifespan)

    async def scenario():
        async with app.app.router.lifespan_context(app.app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://tools.example.com",
        ) as client:
            assert (await client.post("/mcp", headers={"traceparent": parent})).status_code == 401
            assert (await client.post("/mcp", headers={
                "x-api-key": "wrong", "traceparent": parent,
            })).status_code == 401
            assert not seen
            keyed = {"x-api-key": "synthetic-test-key", "traceparent": parent,
                     "baggage": "secret=synthetic-secret", "tracestate": "secret=synthetic-secret",
                     "x-ms-client-principal-id": "synthetic-secret-forged-identity"}
            assert (await client.post("/mcp", headers=keyed)).json() == RESULT
            assert seen[-1].trace_id == int("1" * 32, 16)
            for change in (
                {"host": "tools.example.com.evil"}, {"traceparent": "00-" + "0" * 32 + "-" + "2" * 16 + "-01"},
            ):
                await client.post("/mcp", headers={**keyed, **change})
                assert seen[-1].trace_id != int("1" * 32, 16)
            await client.post("/mcp", headers=[
                ("x-api-key", "synthetic-test-key"), ("traceparent", parent), ("traceparent", parent),
            ])
            assert seen[-1].trace_id != int("1" * 32, 16)
            sdk_wire[1]["status"] = 503
            with pytest.raises(ToolError):
                await client.post("/mcp", headers=keyed)

    asyncio.run(scenario())
    envelopes = [item.as_dict() for batch in monitor["batches"] for item in batch]
    assert "synthetic-secret" not in json.dumps(envelopes)
    assert RESULT["answer"] not in json.dumps(envelopes)
    matching = [item for item in envelopes if item["tags"]["ai.operation.id"] == "1" * 32]
    names = {item["data"]["baseData"]["name"] for item in matching}
    assert {"mcp.request", "execute_tool", "invoke_agent", "chat"} <= names
    request = next(item for item in matching if item["data"]["baseData"]["name"] == "mcp.request")
    assert request["tags"]["ai.operation.parentId"] == "2" * 16
    assert all(item["tags"]["ai.cloud.role"] == telemetry.SERVICE_NAME for item in matching)
    for name, model in (("execute_tool", PIN), ("chat", ROUTER)):
        assert any(
            item["data"]["baseData"]["name"] == name
            and model in json.dumps(item["data"]["baseData"]["properties"])
            for item in matching
        )
    for request in sdk_wire[0]:
        assert "baggage" not in request.headers and "tracestate" not in request.headers
        assert "x-ms-client-principal-id" not in request.headers
    assert sdk_wire[0][0].headers["traceparent"].split("-")[1] == "1" * 32
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is False
    assert observability.OBSERVABILITY_SETTINGS.enable_message_events is False


def test_work_orders_main_is_the_only_service_opted_into_lifecycle(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "run_server", lambda *args, **kwargs: calls.append((args, kwargs)) or 0)
    assert server.main([]) == 0
    (args, options), = calls
    assert args == ("work-orders", server.create_tools, [])
    assert options["service_lifespan"] is telemetry.service_lifespan

    async def diagnostics(config):
        assert config.azure_client_id == CLIENT_ID
        return {"status": "unavailable"}

    monkeypatch.setattr(diagnosis, "diagnostics", diagnostics)
    assert asyncio.run(options["service_diagnostics"](settings())) == {"status": "unavailable"}
