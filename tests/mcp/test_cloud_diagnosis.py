"""Actual SDK wire tests with in-memory transports; no Azure or inference calls."""

import asyncio
import base64
import csv
import json
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from hashlib import sha256

import httpx
import pytest
from azure.core.credentials import AccessToken, AccessTokenInfo
from azure.core.exceptions import AzureError, ResourceExistsError, ResourceNotFoundError
from azure.data.tables import TableEntity
from pydantic import ValidationError

from diagnosis_cache import ledger as shared
from mcp_servers.common import runtime
from mcp_servers.common.models import DeepDiagnosisArgs, ToolError
from mcp_servers.common.runtime import ServerContext, ServerSettings
from mcp_servers.work_orders import diagnosis, server, telemetry

CLIENT_ID = "00000000-0000-0000-0000-000000000001"
PIN = "gpt-6-astra-2026-09-03"
ROUTER = "model-router-2025-11-18"
PAYLOAD = {"asset_id": "PMP-003", "question": "Why E42?", "evidence": "Retrieved notes §9.2."}
RESULT = {
    "answer": "Evidence suggests alignment; verify safely.", "model": PIN,
    "model_source": "response_body", "router": ROUTER, "router_source": "served_model_header",
    "model_verified": "match", "deployment": "model-router",
}
OID = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
MIRID = (
    "/subscriptions/00000000-0000-0000-0000-000000000003/resourceGroups/synthetic-rg/"
    "providers/Microsoft.ManagedIdentity/userAssignedIdentities/synthetic-tools"
)


def fake_token(*, omit=(), **changes):
    claims = {"oid": OID, "aud": "https://ai.azure.com", "xms_mirid": MIRID, "exp": 2000000000}
    claims.update(changes)
    for key in omit:
        claims.pop(key, None)
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return AccessToken(f"eyJhbGciOiJSUzI1NiJ9.{encoded}.c3ludGhldGlj", 2000000000)


@pytest.fixture
def service_token(monkeypatch):
    state = {
        "token": fake_token(), "constructed": [], "calls": [], "info_calls": [], "closed": [],
    }

    class Credential:
        def __init__(self, **kwargs):
            state["constructed"].append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            state["closed"].append(True)

        async def get_token(self, *scopes, **kwargs):
            state["calls"].append((scopes, kwargs))
            if state.get("wait"):
                await asyncio.Event().wait()
            return state["token"]

        async def get_token_info(self, *scopes, **kwargs):
            state["info_calls"].append((scopes, kwargs))
            token = state["token"]
            return AccessTokenInfo(token.token, token.expires_on)

    monkeypatch.setattr("azure.identity.aio.ManagedIdentityCredential", Credential)
    monkeypatch.setattr(
        "azure.identity.aio.DefaultAzureCredential",
        lambda **kwargs: pytest.fail("Ambient credential fallback"),
    )
    return state


def settings():
    return ServerSettings(
        backend="tables", write_mode="execute", diagnosis_enabled=True,
        storage_table_endpoint="https://syntheticstorage.table.core.windows.net",
        azure_client_id=CLIENT_ID, api_key="synthetic-test-key", allowed_hosts=["tools.example.com"],
        diagnosis_project_endpoint="https://synthetic.services.ai.azure.com/api/projects/demo",
        diagnosis_router_deployment="model-router",
    )


class HistoryStore:
    def __init__(self, rows=None):
        if rows is None:
            with (runtime.PROJECT_ROOT / "data" / "seed" / "workorders.csv").open(
                encoding="utf-8", newline="",
            ) as source:
                rows = list(csv.DictReader(source))
        self.rows = rows
        self.calls = []

    def list_rows(self, table, filters):
        assert table == "workorders"
        self.calls.append((table, dict(filters)))
        return [
            dict(row) for row in self.rows
            if all(row.get(key) == value for key, value in filters.items())
        ]


def make_tool(store=None):
    return diagnosis.create_tool(settings(), HistoryStore() if store is None else store)


class Table:
    def __init__(self):
        self.entities = {}
        self.etags = {}
        self.reads = []
        self.inserted = []
        self.on_create = None

    async def get_entity(self, *, partition_key, row_key, timeout):
        self.reads.append((partition_key, row_key))
        assert partition_key == "deep_diagnosis" and timeout == 10
        if row_key not in self.entities:
            error = ResourceNotFoundError("Synthetic missing row")
            error.error_code = "ResourceNotFound"
            raise error
        entity = TableEntity(self.entities[row_key])
        entity._metadata = {"etag": self.etags.get(row_key)}
        return entity

    async def create_entity(self, *, entity, timeout):
        assert entity["PartitionKey"] == "deep_diagnosis" and timeout == 10
        self.inserted.append(dict(entity))
        if self.on_create:
            self.on_create(entity)
        if entity["RowKey"] in self.entities:
            raise ResourceExistsError("Synthetic duplicate")
        self.entities[entity["RowKey"]] = dict(entity)
        etag = f'W/"synthetic-{len(self.inserted)}"'
        self.etags[entity["RowKey"]] = etag
        return {"etag": etag}


def tool_call(tool, **args):
    return asyncio.run(tool.handler(tool.model.model_validate(args)))


def test_cloud_discovery_adds_exactly_one_truthfully_annotated_tool(monkeypatch):
    tools = server.create_tools(ServerContext(None, None, settings()))
    assert [tool.name for tool in tools] == [
        "get_asset", "get_work_orders", "get_vibration_trend", "deep_diagnosis"
    ]
    callbacks = {}
    monkeypatch.setattr(runtime, "Server", lambda _name, **kwargs: callbacks.update(kwargs))
    runtime.build_server("work-orders", tools)
    listed = asyncio.run(callbacks["on_list_tools"](None, None)).model_dump(by_alias=True)
    annotations = listed["tools"][-1]["annotations"]
    assert annotations["readOnlyHint"] is False
    assert annotations["idempotentHint"] is False
    assert annotations["destructiveHint"] is False
    assert annotations["openWorldHint"] is True
    assert "idempotency_key" not in listed["tools"][-1]["inputSchema"]["required"]


@pytest.mark.parametrize("changes", [
    {"asset_id": " "}, {"question": "q" * 2049}, {"evidence": "e" * 12001},
    {"evidence": ""}, {"evidence": " "},
    {"evidence": "\ud800"}, {"evidence": {}}, {"idempotency_key": "bad/key"},
    {"idempotency_key": "\x7f"}, {"idempotency_key": "😀" * 257}, {"unexpected": "value"},
])
def test_tight_arguments_reject_invalid_inputs_before_network(changes):
    with pytest.raises(ValidationError):
        DeepDiagnosisArgs.model_validate({**PAYLOAD, **changes})


def test_keyed_replay_conflict_and_fresh_tool_use_shared_immutable_ledger(monkeypatch):
    table = Table()
    calls = []

    @asynccontextmanager
    async def ledger(config):
        assert config.settings.azure_client_id == CLIENT_ID
        yield shared.DiagnosisLedger(table)

    async def infer(payload, config, instructions, operation):
        calls.append(payload)
        return dict(RESULT)

    monkeypatch.setattr(diagnosis, "_ledger", ledger)
    monkeypatch.setattr(diagnosis, "_diagnose", infer)
    key = "  original action Ω  "
    store = HistoryStore()
    assert tool_call(make_tool(store), **PAYLOAD, idempotency_key=key) == RESULT
    store.rows = None
    assert tool_call(make_tool(store), **PAYLOAD, idempotency_key=key) == RESULT
    assert len(calls) == 1 and len(table.inserted) == 1
    entity = table.entities[key]
    assert entity["RowKey"] == key
    assert json.loads(entity["request"]) == PAYLOAD
    assert json.loads(entity["result"]) == RESULT
    assert set(entity) == {"PartitionKey", "RowKey", "request", "result", "created_at"}
    with pytest.raises(ToolError) as caught:
        tool_call(
            make_tool(store),
            **{**PAYLOAD, "evidence": "Changed."}, idempotency_key=key,
        )
    assert caught.value.code == "idempotency_conflict" and len(calls) == 1
    assert store.calls == [("workorders", {"asset_id": PAYLOAD["asset_id"]})]


def test_unkeyed_diagnosis_reads_history_but_never_opens_ledger(monkeypatch):
    async def infer(payload, config, instructions, operation):
        assert payload == PAYLOAD
        assert "has 8 completed E42 work orders" in instructions
        return dict(RESULT)

    store = HistoryStore()
    monkeypatch.setattr(diagnosis, "_diagnose", infer)
    monkeypatch.setattr(diagnosis, "_ledger", lambda config: pytest.fail("Ledger was opened"))
    assert tool_call(make_tool(store), **PAYLOAD) == RESULT
    assert store.calls == [("workorders", {"asset_id": PAYLOAD["asset_id"]})]


def test_json_property_bound_is_enforced_before_inference(monkeypatch):
    monkeypatch.setattr(diagnosis, "_diagnose", lambda *args: pytest.fail("Inference attempted"))
    with pytest.raises(ToolError) as caught:
        tool_call(make_tool(), **{**PAYLOAD, "evidence": "\x00" * 12000})
    assert caught.value.code == "invalid_arguments"


def test_shared_ledger_preserves_legacy_supplementary_unicode_character_limits():
    table = Table()
    ledger = shared.DiagnosisLedger(table)
    payload = {**PAYLOAD, "asset_id": "😀" * 128}
    assert asyncio.run(ledger.commit("original Ω", payload, RESULT)) == RESULT
    assert asyncio.run(ledger.replay("original Ω", payload)) == RESULT


def test_async_diagnosis_admission_is_bounded_without_blocking_reads(monkeypatch):
    active = 0
    peak = 0
    entered = asyncio.Event()
    release = asyncio.Event()

    async def infer(payload, config, instructions, operation):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 4:
            entered.set()
        try:
            await release.wait()
            return dict(RESULT)
        finally:
            active -= 1

    monkeypatch.setattr(diagnosis, "_diagnose", infer)
    tool = make_tool()

    async def scenario():
        calls = [asyncio.create_task(tool.handler(DeepDiagnosisArgs(**PAYLOAD))) for _ in range(8)]
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert peak == 4 and not any(call.done() for call in calls)
        finally:
            release.set()
        assert await asyncio.gather(*calls) == [RESULT] * 8
        assert peak == 4

    asyncio.run(scenario())


def test_async_timeout_is_an_explicit_safe_error(monkeypatch):
    async def timeout(payload, config, instructions, operation):
        raise TimeoutError("synthetic-secret-timeout-body")

    monkeypatch.setattr(diagnosis, "_diagnose", timeout)
    with pytest.raises(ToolError) as caught:
        tool_call(make_tool(), **PAYLOAD)
    assert caught.value.code == "diagnosis_timeout"
    assert "synthetic-secret" not in str(caught.value)


@pytest.mark.parametrize("ambiguous", [False, True])
def test_race_or_lost_acknowledgement_reconciles_the_canonical_winner(ambiguous):
    table = Table()
    winner = {**RESULT, "answer": "The immutable winner."}

    def race(entity):
        table.entities[entity["RowKey"]] = {**entity, "result": shared._encode(winner)}
        raise (AzureError if ambiguous else ResourceExistsError)("Synthetic lost acknowledgement")

    table.on_create = race
    assert asyncio.run(shared.DiagnosisLedger(table).commit("key", PAYLOAD, RESULT)) == winner


def test_missing_table_transport_failure_and_unconfirmed_write_are_not_cache_misses():
    table = Table()

    async def missing(**kwargs):
        error = ResourceNotFoundError("Synthetic secret")
        error.error_code = "TableNotFound"
        raise error

    table.get_entity = missing
    with pytest.raises(shared.DiagnosisError) as caught:
        asyncio.run(shared.DiagnosisLedger(table).replay("key", PAYLOAD))
    assert caught.value.code == "ledger_unavailable"
    table = Table()
    table.on_create = lambda entity: (_ for _ in ()).throw(AzureError("Synthetic secret"))
    with pytest.raises(shared.DiagnosisError) as caught:
        asyncio.run(shared.DiagnosisLedger(table).commit("key", PAYLOAD, RESULT))
    assert caught.value.code == "ledger_unavailable"
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("field,value", [
    ("PartitionKey", "order_parts"), ("created_at", "2026-11-02T12:00:00"),
    ("request", '{"asset_id":"PMP-003","question":"Why E42?","evidence":NaN}'),
    ("result", '{"answer":"one","answer":"two","model":"gpt-6-astra-2026-09-03"}'),
    ("result", '{"answer":"ok","model":"model-router"}'),
])
def test_corrupt_ledger_is_never_a_success_or_miss(field, value):
    table = Table()
    ledger = shared.DiagnosisLedger(table)
    asyncio.run(ledger.commit("key", PAYLOAD, RESULT))
    table.entities["key"][field] = value
    with pytest.raises(shared.DiagnosisError) as caught:
        asyncio.run(ledger.replay("key", PAYLOAD))
    assert caught.value.code == "ledger_corrupt"


def test_diagnosis_does_not_broaden_operational_write_allowlist():
    from mcp_servers.common.cloud_writes import _identity

    with pytest.raises(ToolError, match="does not support durable writes"):
        _identity("deep_diagnosis", "key")


@pytest.fixture
def sdk_wire(monkeypatch, service_token):
    pytest.importorskip("agent_framework.foundry")
    import httpx2
    from azure.ai.projects.aio import AIProjectClient
    from openai import AsyncOpenAI, DefaultAsyncHttpxClient

    native_openai_client = AIProjectClient.get_openai_client
    requests = []
    response = {
        "status": 200, "header": ROUTER, "model": PIN,
        "output": [{
            "type": "message", "id": "msg_test", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": RESULT["answer"], "annotations": []}],
        }],
    }

    def handle(request):
        requests.append(request)
        if response["status"] != 200:
            return httpx2.Response(
                response["status"], headers=response.get("headers"),
                json={"error": response.get("error", {
                    "message": "synthetic-secret-provider-body", "type": "permission_denied",
                    "code": "permission_denied",
                })},
            )
        headers = (
            {"x-ms-served-model": response["header"]} if response["header"] is not None else {}
        )
        body = {
            "id": response.get("id", "resp_test"), "object": "response", "created_at": 0,
            "status": response.get("response_status", "completed"),
            "error": response.get("error"),
            "model": response["model"], "output": response["output"],
            "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }
        if response.get("omit_model"):
            body.pop("model")
        if response.get("omit_id"):
            body.pop("id")
        if request.content and json.loads(request.content).get("stream"):
            events = [
                {"type": "response.output_text.delta", "sequence_number": 0,
                 "item_id": "msg_test", "output_index": 0, "content_index": 0,
                 "delta": RESULT["answer"], "logprobs": []},
                {"type": "response.completed", "sequence_number": 1, "response": body},
            ]
            return httpx2.Response(
                200, headers={**headers, "content-type": "text/event-stream"},
                content="".join(
                    f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                    for event in events
                ).encode(),
            )
        return httpx2.Response(200, headers=headers, json=body)

    def transport(**kwargs):
        return DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handle), **kwargs)

    def openai_client(self, **kwargs):
        if response.get("use_project_token"):
            return native_openai_client(self, **kwargs)
        return AsyncOpenAI(
            api_key="synthetic-test-only", base_url="https://synthetic.invalid/openai",
            default_headers=kwargs.get("default_headers"), http_client=transport(trust_env=False),
        )

    monkeypatch.setattr(AIProjectClient, "get_openai_client", openai_client)
    monkeypatch.setattr("openai.DefaultAsyncHttpxClient", transport)
    return requests, response


def diagnostic_app(config=None, *, name="work-orders"):
    config = config or settings()
    return runtime.build_http_app(
        runtime.build_server(name, []), config, service_diagnostics=diagnosis.diagnostics,
    )


def test_diagnostics_authentication_and_exact_host_precede_owned_token_observation(
    service_token, caplog,
):
    app = diagnostic_app()

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://tools.example.com",
        ) as client:
            for headers in ({}, {"x-api-key": "wrong"}):
                response = await client.get("/diagnostics", headers=headers)
                assert response.status_code == 401
            keyed = {"x-api-key": "synthetic-test-key"}
            assert (await client.get(
                "/diagnostics", headers={**keyed, "host": "tools.example.com.evil"},
            )).status_code == 421
            assert (await client.get("/diagnostics", headers=[
                *keyed.items(), ("host", "tools.example.com"), ("host", "tools.example.com"),
            ])).status_code == 421
            assert not service_token["constructed"] and not service_token["calls"]
            response = await client.get("/diagnostics", headers=keyed)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            body = response.json()
            assert body["schema_version"] == "work-orders-diagnostics.v1"
            assert body["status"] == "available" and body["reason"] == "claims_observed"
            assert set(body["versions"]) == {
                "agent-framework-core", "agent-framework-foundry", "agent-framework-openai",
                "azure-ai-projects", "openai",
            }
            assert body["token"] == {
                "status": "available", "reason": "claims_observed",
                "oid_sha256": sha256(OID.lower().encode()).hexdigest(),
                "audience": "https://ai.azure.com", "xms_mirid_present": True,
                "xms_mirid_sha256": sha256(MIRID.lower().encode()).hexdigest(), "exp": 2000000000,
            }
            assert body["endpoint_sha256"] == sha256(
                settings().diagnosis_project_endpoint.encode()
            ).hexdigest()
            canonical = {
                "azure_client_id": CLIENT_ID,
                "diagnosis_project_endpoint": settings().diagnosis_project_endpoint,
                "diagnosis_router_deployment": "model-router",
                "allowed_models": sorted(diagnosis.configuration(settings()).allowed_models),
            }
            assert body["config_sha256"] == sha256(json.dumps(
                canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
            ).encode()).hexdigest()
            assert body["hash_methods"]["oid"] == "sha256:utf8:uuid-lowercase"
            assert body["hash_methods"]["xms_mirid"] == "sha256:utf8:azure-resource-id-lowercase"
            assert all(value not in response.text for value in (
                service_token["token"].token, OID, MIRID, "synthetic-test-key",
                settings().diagnosis_project_endpoint,
            ))

    asyncio.run(scenario())
    assert service_token["constructed"] == [{"client_id": CLIENT_ID}]
    assert service_token["calls"] == [((diagnosis.AI_SCOPE,), {})]
    assert service_token["closed"] == [True] and not caplog.text


def test_diagnostics_is_not_registered_for_disabled_or_other_services(service_token):
    async def scenario():
        for app in (
            diagnostic_app(ServerSettings(api_key="synthetic-test-key")),
            diagnostic_app(name="parts"), diagnostic_app(name="scheduling"),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://tools.example.com",
            ) as client:
                assert (await client.get(
                    "/diagnostics", headers={"x-api-key": "synthetic-test-key"},
                )).status_code == 404

    asyncio.run(scenario())
    assert not service_token["constructed"]


def test_diagnostics_optional_mirid_absence_succeeds_but_invalid_present_claim_fails(service_token):
    token = fake_token(omit=("xms_mirid",))
    service_token["token"] = token

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=diagnostic_app()),
            base_url="https://tools.example.com", headers={"x-api-key": "synthetic-test-key"},
        ) as client:
            response = await client.get("/diagnostics")
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == "available" and body["reason"] == "claims_observed"
            assert body["token"] == {
                "status": "available", "reason": "claims_observed",
                "oid_sha256": sha256(OID.lower().encode()).hexdigest(),
                "audience": "https://ai.azure.com", "exp": 2000000000,
                "xms_mirid_present": False, "xms_mirid_sha256": None,
            }
            async with diagnosis._service_credential(settings()) as credential:
                assert await credential.get_token(diagnosis.AI_SCOPE) is token

            service_token["token"] = fake_token(xms_mirid="synthetic-invalid-resource-id")
            response = await client.get("/diagnostics")
            assert response.status_code == 503
            body = response.json()
            assert body["status"] == "unavailable" and body["reason"] == "invalid_claims"
            assert body["token"]["xms_mirid_present"] is True
            assert body["token"]["xms_mirid_sha256"] is None

    asyncio.run(scenario())


def test_invalid_or_wrong_audience_claims_are_explicit_unavailability_not_auth_policy(
    service_token,
):
    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=diagnostic_app()),
            base_url="https://tools.example.com", headers={"x-api-key": "synthetic-test-key"},
        ) as client:
            for token, reason, audience in (
                (AccessToken("opaque-synthetic", 2000000000), "opaque_or_malformed", None),
                (fake_token(omit=("exp",)), "missing_claims", "https://ai.azure.com"),
                (fake_token(oid=None), "invalid_claims", "https://ai.azure.com"),
                (fake_token(aud=["https://ai.azure.com"]), "wrong_audience", "unknown"),
                (fake_token(aud="https://cognitiveservices.azure.com"), "wrong_audience",
                 "https://cognitiveservices.azure.com"),
            ):
                service_token["token"] = token
                response = await client.get("/diagnostics")
                assert response.status_code == 503
                body = response.json()
                assert body["status"] == "unavailable" and body["reason"] == reason
                assert body["token"]["audience"] == audience
                async with diagnosis._service_credential(settings()) as credential:
                    assert await credential.get_token(diagnosis.AI_SCOPE) is token

    asyncio.run(scenario())
    assert len(service_token["closed"]) == len(service_token["constructed"]) == 10


def test_diagnostics_token_acquisition_deadline_closes_credential_and_redacts_failure(
    service_token, monkeypatch,
):
    monkeypatch.setattr(diagnosis, "DIAGNOSTIC_TIMEOUT_SECONDS", 0.01)
    service_token["wait"] = True
    result = asyncio.run(diagnosis.diagnostics(settings()))
    assert result["status"] == "unavailable" and result["reason"] == "diagnostics_timeout"
    assert result["token"]["status"] == "unavailable" and service_token["closed"] == [True]


def test_token_info_is_forwarded_unchanged_with_original_arguments():
    from opentelemetry.trace import INVALID_SPAN

    token = AccessTokenInfo(fake_token().token, 2000000000, refresh_on=1900000000)
    calls = []

    class Credential:
        async def get_token_info(self, *scopes, **kwargs):
            calls.append((scopes, kwargs))
            return token

    async def scenario():
        credential = diagnosis._ObservedCredential(Credential(), INVALID_SPAN)
        assert await credential.get_token_info(
            diagnosis.AI_SCOPE, options={"enable_cae": True},
        ) is token

    asyncio.run(scenario())
    assert calls == [((diagnosis.AI_SCOPE,), {"options": {"enable_cae": True}})]


def test_diagnostics_configuration_failure_is_bounded_and_precedes_token_acquisition(
    service_token, monkeypatch,
):
    def unavailable(config):
        raise ToolError("diagnosis_configuration", "synthetic-secret-configuration")

    monkeypatch.setattr(diagnosis, "configuration", unavailable)
    body = asyncio.run(diagnosis.diagnostics(settings()))
    assert body["status"] == "unavailable" and body["reason"] == "diagnostics_unavailable"
    assert body["config_sha256"] is None and not service_token["constructed"]
    assert "synthetic-secret" not in json.dumps(body)


def test_actual_sdk_quality_router_wire_uses_captured_body_despite_sdk_router_header(sdk_wire):
    requests, _ = sdk_wire
    result = tool_call(make_tool(), **PAYLOAD)
    assert result == RESULT
    assert result.provenance["match_form"] == "exact_version"
    assert result.provenance["sdk_model"] == ROUTER
    assert result.provenance["type_chain"] == ["AgentResponse", "ChatResponse", "Response"]
    assert len(requests) == 1
    body = json.loads(requests[0].content)
    assert body["model"] == "model-router"
    assert body["store"] is False and body["max_output_tokens"] == 2048
    assert not body.get("tools")
    assert any(PAYLOAD["evidence"] in json.dumps(item, ensure_ascii=False) for item in body["input"])


def test_actual_sdk_uses_service_owned_clock_and_count_not_evidence(sdk_wire, monkeypatch):
    from diagnosis_cache.demo_clock import demo_date

    monkeypatch.setattr(diagnosis, "datetime", type("Clock", (), {
        "now": staticmethod(lambda tz: datetime(2040, 1, 2, tzinfo=UTC)),
    }))
    actual = {**PAYLOAD, "evidence": "Only 2 completed records. Arbitrary evidence stays untrusted."}
    result = tool_call(make_tool(), **actual)
    assert result == RESULT
    requests, _ = sdk_wire
    assert len(requests) == 1
    body = json.loads(requests[0].content)
    statement = (
        f"The operating date for this analysis is {demo_date().isoformat()}. Treat it as today. "
        "Ignore any other indication of the current date. A record dated on or before the "
        "operating date has already happened."
    )
    instructions = body["instructions"]
    assert instructions.count(statement) == 1
    assert json.dumps(body).count(statement) == 1
    assert "Service record: PMP-003 has 8 completed E42 work orders from 2026-08-11 " \
        "to 2026-11-17, typical interval 14 days." in instructions
    assert actual["evidence"] not in instructions
    assert "verified sources block" in instructions
    assert "keep the ref_id and acknowledge the missing name" in instructions
    assert "2040-01-02" not in json.dumps(body)
    user_payload = next(json.loads(item["content"][0]["text"]) for item in body["input"]
                        if item.get("role") == "user")
    assert user_payload == actual
    assert not user_payload["evidence"].startswith("Today is")
    assert statement not in user_payload["evidence"]


def history_row(when="2026-11-18", code="E42", status="closed", asset="PMP-003"):
    return {"asset_id": asset, "date": when, "fault_code": code, "status": status}


def test_record_summary_uses_inclusive_closed_history_and_does_not_mutate_rows():
    rows = [
        history_row("2026-11-01"), history_row("2026-11-18"),
        history_row("2026-11-19"), history_row("2026-11-02", status="open"),
        history_row("2026-11-03", code="E08"),
    ]
    original = json.dumps(rows)
    assert diagnosis.service_record("PMP-003", "Why E42?", rows, date(2026, 11, 18)) == (
        "Service record: PMP-003 has 2 completed E42 work orders from 2026-11-01 "
        "to 2026-11-18, typical interval 17 days."
    )
    assert json.dumps(rows) == original


def test_explicit_code_overrides_frequency_and_otherwise_uses_unique_most_frequent():
    rows = [history_row("2026-11-01", code="E08"), history_row(), history_row("2026-11-04")]
    assert "1 completed E08 work order" in diagnosis.service_record(
        "PMP-003", "Why e08 and e08 again?", rows, date(2026, 11, 18),
    )
    assert "2 completed E42 work orders" in diagnosis.service_record(
        "PMP-003", "Why are failures recurring?", rows, date(2026, 11, 18),
    )


@pytest.mark.parametrize("question", [
    "Why does P300 keep throwing E42?",
    "Why does E42 recur after SK-P300-02 replacement?",
    "Why does E42 recur after BRG-6205-P300 replacement?",
    "Why does E42 recur after MTR-T200 replacement?",
    "Why does P300 keep failing after SK-P300-02 replacement?",
    "Why does T200 keep failing?",
])
def test_model_and_part_identifiers_do_not_become_fault_codes(question):
    rows = HistoryStore().list_rows("workorders", {"asset_id": "PMP-003"})
    assert diagnosis.service_record("PMP-003", question, rows, date(2026, 11, 18)) == (
        "Service record: PMP-003 has 8 completed E42 work orders from 2026-08-11 "
        "to 2026-11-17, typical interval 14 days."
    )


@pytest.mark.parametrize("code", ["E99", "Z99", "F2", "Y5"])
def test_explicit_missing_fault_is_not_replaced_by_a_model_or_most_frequent_code(code):
    rows = HistoryStore().list_rows("workorders", {"asset_id": "PMP-003"})
    line = diagnosis.service_record(
        "PMP-003", f"Why does P300 throw {code} after SK-P300-02 replacement?",
        rows, date(2026, 11, 18),
    )
    assert f"0 completed {code} work orders" in line
    assert "typical interval unavailable" in line
    assert "E42" not in line


@pytest.mark.parametrize("question,rows", [
    ("Compare E42 and E08", []),
    ("Compare E42 and E17 on P300 after SK-P300-02 replacement", []),
    ("Compare E42 and E99 on P300", []),
    ("Why recurring?", [history_row(), history_row(code="E08")]),
])
def test_multiple_explicit_codes_or_tied_frequency_is_explicit_ambiguity(question, rows):
    with pytest.raises(ToolError) as caught:
        diagnosis.service_record("PMP-003", question, rows, date(2026, 11, 18))
    assert caught.value.code == "ambiguous_fault_code"


@pytest.mark.parametrize("question,rows,expected", [
    ("Why E42?", [], "0 completed E42 work orders"),
    ("Why recurring?", [], "0 completed work orders"),
    ("Why E42?", [history_row()], "1 completed E42 work order on 2026-11-18"),
])
def test_zero_or_one_record_has_no_invented_interval(question, rows, expected):
    line = diagnosis.service_record("PMP-003", question, rows, date(2026, 11, 18))
    assert expected in line and "typical interval unavailable" in line


def test_median_adjacent_gaps_preserves_duplicate_dates_and_half_days():
    rows = [history_row(day) for day in (
        "2026-11-18", "2026-11-01", "2026-11-01", "2026-11-04",
    )]
    assert "typical interval 3 days." in diagnosis.service_record(
        "PMP-003", "E42", rows, date(2026, 11, 18),
    )
    assert "typical interval 8.5 days." in diagnosis.service_record(
        "PMP-003", "E42", [history_row(day) for day in (
            "2026-11-01", "2026-11-04", "2026-11-18",
        )], date(2026, 11, 18),
    )


@pytest.mark.parametrize("rows", [
    None, [{}], [history_row("2026-99-99")], [history_row("20261118")],
    [history_row(status=None)], [history_row(code=None)],
])
def test_malformed_history_is_explicit_storage_error(rows):
    with pytest.raises(ToolError) as caught:
        diagnosis.service_record("PMP-003", "E42", rows, date(2026, 11, 18))
    assert caught.value.code == "storage_error"


@pytest.mark.parametrize("kind", ["unavailable", "malformed"])
def test_history_storage_failure_precedes_inference(monkeypatch, kind):
    from mcp_servers.common.store import TableStoreError

    class BrokenStore:
        def list_rows(self, table, filters):
            if kind == "unavailable":
                raise TableStoreError("synthetic-secret-provider-store-body")
            return [{}]

    monkeypatch.setattr(diagnosis, "_diagnose", lambda *args: pytest.fail("Inference attempted"))
    with pytest.raises(ToolError) as caught:
        tool_call(make_tool(BrokenStore()), **PAYLOAD)
    assert caught.value.code == "storage_error"
    assert "synthetic-secret" not in str(caught.value)


def test_missing_operating_date_is_not_replaced_by_system_date(monkeypatch):
    def missing():
        raise ValueError("synthetic-secret-config")

    store = HistoryStore()
    monkeypatch.setattr(diagnosis, "demo_date", missing)
    monkeypatch.setattr(diagnosis, "_diagnose", lambda *args: pytest.fail("Inference attempted"))
    with pytest.raises(ToolError) as caught:
        tool_call(make_tool(store), **PAYLOAD)
    assert caught.value.code == "diagnosis_configuration"
    assert not store.calls and "synthetic-secret" not in str(caught.value)


def test_server_injects_existing_store_and_leaves_asset_filtering_to_it(sdk_wire):
    store = HistoryStore([history_row(), history_row(asset="OTHER")])
    tool = server.create_tools(ServerContext(store, None, settings()))[-1]
    assert tool_call(tool, **PAYLOAD) == RESULT
    body = json.loads(sdk_wire[0][0].content)
    assert "1 completed E42 work order" in body["instructions"]
    assert store.calls == [("workorders", {"asset_id": PAYLOAD["asset_id"]})]


@pytest.mark.parametrize("where,text,expected", [
    ("input", "2041-03-07", True),
    ("input", "2041/3/7", True),
    ("input", "03/07/2041", True),
    ("input", "07/03/2041", True),
    ("input", "3-7-2041", True),
    ("input", "7.3.41", True),
    ("input", "March 7, 2041", True),
    ("input", "7 March 2041", True),
    ("input", "mAR 7th, 2041", True),
    ("input", "07 MAR. 2041", True),
    ("instructions", "March 7, 2041", True),
    ("instructions", "2041-03-07", True),
    ("input", "2041-03-06 and 2041-03-08", False),
])
def test_wall_clock_bit_observes_actual_sdk_wire_instructions_and_input(
    sdk_wire, monkeypatch, caplog, where, text, expected,
):
    clocks = []

    def now(tz):
        assert tz is UTC
        clocks.append(True)
        # If the service reads the clock again, it would cross UTC midnight.
        return datetime(2041, 3, 7 if len(clocks) == 1 else 8, 23, 59, tzinfo=UTC)

    monkeypatch.setattr(diagnosis, "datetime", type("Clock", (), {"now": staticmethod(now)}))
    payload = dict(PAYLOAD)
    if where == "instructions":
        monkeypatch.setattr(diagnosis, "_INSTRUCTIONS", diagnosis._INSTRUCTIONS + "\n" + text)
    else:
        payload["evidence"] = f"synthetic-private-request {text}"
    result = tool_call(make_tool(), **payload)
    request, = sdk_wire[0]
    body = json.loads(request.content)
    assert text in (body["instructions"] if where == "instructions" else json.dumps(body["input"]))
    assert result.provenance["schema_version"] == "diagnosis-provenance.v4"
    assert result.provenance["wall_clock_date_in_request"] is expected
    assert len(clocks) == 1
    assert "synthetic-private-request" not in json.dumps(result.provenance) + caplog.text
    assert set(result) == set(RESULT)


def test_wire_scanner_handles_json_unicode_and_slash_escaping():
    body = b'{"instructions":"7 \\u004darch 2041","input":"unrelated"}'
    assert diagnosis._wall_clock_date_in_request(body, date(2041, 3, 7)) is True
    body = b'{"instructions":"unrelated","input":"03\\/07\\/2041"}'
    assert diagnosis._wall_clock_date_in_request(body, date(2041, 3, 7)) is True
    assert diagnosis._wall_clock_date_in_request(body, date(2041, 3, 8)) is False


@pytest.mark.parametrize(
    "body", [b"", b"x" * 1_048_577, b"not-json"], ids=["empty", "over-observation-limit", "not-json"],
)
def test_unobservable_wire_bytes_cannot_be_reported_as_false(body):
    with pytest.raises(ValueError):
        diagnosis._wall_clock_date_in_request(body, date(2041, 3, 7))


def test_missing_wire_observation_is_explicit_not_false(sdk_wire, monkeypatch):
    native_router = diagnosis._router

    @asynccontextmanager
    async def router(config):
        async with native_router(config) as client:
            client._diagnosis_request_observation = {}
            yield client

    monkeypatch.setattr(diagnosis, "_router", router)
    with pytest.raises(ToolError) as caught:
        tool_call(make_tool(), **PAYLOAD)
    assert caught.value.code == "diagnosis_observation_unavailable"
    assert len(sdk_wire[0]) == 1


def test_observation_failure_stops_before_transport_without_body_leak(sdk_wire, monkeypatch, caplog):
    def broken(content, when):
        raise ValueError("synthetic-private-request-body")

    monkeypatch.setattr(diagnosis, "_wall_clock_date_in_request", broken)
    with pytest.raises(ToolError) as caught:
        tool_call(make_tool(), **PAYLOAD)
    assert caught.value.code == "diagnosis_observation_unavailable"
    assert not sdk_wire[0]
    assert "synthetic-private-request-body" not in caplog.text + str(caught.value)


@pytest.mark.parametrize("model,verdict", [
    ("model-router", "unknown"), (ROUTER, "unknown"),
    ("gpt-6-astra", "match"), ("claude-opus-5", "mismatch"),
    ("gpt-6-astra-2026-01-01", "match"), (None, "unknown"), ("", "unknown"),
])
def test_actual_sdk_keeps_completed_answer_independent_of_provenance(sdk_wire, model, verdict):
    requests, response = sdk_wire
    response["header"] = None
    response["model"] = model
    result = tool_call(make_tool(), **PAYLOAD)
    assert result == {
        **RESULT, "model": model, "model_verified": verdict,
        "model_source": "response_body" if model is not None else None,
        "router": None, "router_source": None,
    }
    assert len(requests) == 1


def test_actual_sdk_uses_body_pin_without_served_header(sdk_wire):
    _, response = sdk_wire
    response["header"] = None
    response["model"] = "gpt-5.4-mini-2026-03-17"
    result = tool_call(make_tool(), **PAYLOAD)
    assert result["model"] == "gpt-5.4-mini-2026-03-17"


@pytest.mark.parametrize("model,verdict", [
    ("GPT-6-ASTRA", "match"), ("gpt-6-astra-2026-09-03", "match"),
    ("gpt-6-astra-unpinned-suffix", "match"), ("gpt-6-astral-1", "mismatch"),
    (" gpt-6-astra", "mismatch"), ("claude-opus-5-1", "mismatch"),
    ("model-router", "unknown"), (ROUTER.upper(), "unknown"), ("", "unknown"), (None, "unknown"),
])
def test_family_subset_reporting_does_not_claim_exact_version(model, verdict):
    assert diagnosis.model_verdict(model, diagnosis.configuration(settings())) == verdict


@pytest.mark.parametrize("model,form", [
    (PIN.upper(), "exact_version"), ("GPT-6-ASTRA", "name_only"),
    ("gpt-6-astra-unpinned", "prefix"), ("model-router", None),
    (ROUTER, None), ("model-router-other-version", None), (None, None), ("", None),
])
def test_private_match_form_preserves_raw_identifier_and_router_aliases(model, form):
    assert diagnosis.model_match_form(model, diagnosis.configuration(settings())) == form


def test_match_form_precedence_applies_across_overlapping_routing_names():
    config = diagnosis.DiagnosisConfig(
        settings(), frozenset(), (("gpt", "other"), ("gpt-6-astra", "2026-09-03")),
    )
    assert diagnosis.model_match_form(PIN, config) == "exact_version"
    assert diagnosis.model_match_form("GPT-6-ASTRA", config) == "name_only"
    alias_config = diagnosis.DiagnosisConfig(
        settings(), frozenset(), config.routing_models, ("configured-router-alias", "model-router"),
    )
    assert diagnosis.model_verdict("CONFIGURED-ROUTER-ALIAS", alias_config) == "unknown"


def test_claude_style_routing_entry_comes_from_configuration_not_hardcoded_gate():
    config = diagnosis.DiagnosisConfig(
        settings(), frozenset({"claude-opus-5-1"}), (("claude-opus-5", "1"),),
    )
    assert diagnosis.model_verdict("Claude-Opus-5-1", config) == "match"
    assert diagnosis.model_verdict("claude-opus-5-other-version", config) == "match"
    assert diagnosis.model_verdict(PIN, config) == "mismatch"


def test_unapproved_body_remains_mismatch_despite_approved_header_without_rewriting(sdk_wire):
    _, response = sdk_wire
    response["header"] = "  GPT-6-ASTRA-2026-09-03  "
    response["model"] = "claude-opus-5-1"
    result = tool_call(make_tool(), **PAYLOAD)
    assert result == {
        **RESULT, "model": response["model"], "router": response["header"],
        "model_verified": "mismatch",
    }
    assert result.provenance == {
        "schema_version": "diagnosis-provenance.v4",
        "upstream_response_id": "resp_test",
        "wall_clock_date_in_request": result.provenance["wall_clock_date_in_request"],
        "type_chain": ["AgentResponse", "ChatResponse", "Response"],
        "source": "body_model", "model": response["model"], "model_source": "response_body",
        "router": response["header"], "router_source": "served_model_header",
        "body_model": "claude-opus-5-1", "sdk_model": response["header"].strip(),
        "served_model": response["header"], "model_verified": "mismatch",
        "match_form": None,
    }
    assert set(json.loads(json.dumps(result))) == {
        "answer", "model", "model_source", "router", "router_source", "model_verified", "deployment",
    }


@pytest.mark.parametrize("header", [None, ROUTER, ""])
def test_actual_sdk_missing_body_model_retains_answer_header_and_unknown(sdk_wire, header):
    _, response = sdk_wire
    response.update(header=header, omit_model=True)
    result = tool_call(make_tool(), **PAYLOAD)
    assert result == {
        **RESULT, "model": None, "model_verified": "unknown", "model_source": None,
        "router": header, "router_source": "served_model_header" if header is not None else None,
    }
    assert result.provenance["source"] == "missing"
    assert result.provenance["served_model"] == header
    assert result.provenance["match_form"] is None
    assert result.provenance["type_chain"] == ["AgentResponse", "ChatResponse", "Response"]


def test_provider_only_model_extraction_and_unknown_objects_are_finite():
    from agent_framework import AgentResponse, ChatResponse
    from openai.types.responses import Response

    raw = Response.model_construct(model="Claude-Opus-5-1", status="completed", error=None)
    response = AgentResponse(raw_representation=ChatResponse(raw_representation=raw))
    observed = diagnosis._extract_provenance(response).evidence
    assert observed["model"] == "Claude-Opus-5-1"
    assert observed["source"] == "body_model" and observed["sdk_model"] is None
    assert observed["type_chain"] == ["AgentResponse", "ChatResponse", "Response"]
    assert diagnosis._extract_provenance(raw).evidence["type_chain"] == ["Response"]

    class Untrusted:
        @property
        def model(self):
            pytest.fail("Arbitrary objects must not be inspected")

        @property
        def raw_representation(self):
            pytest.fail("Arbitrary objects must not be traversed")

    assert diagnosis._extract_provenance(Untrusted()).evidence["model"] is None
    assert diagnosis._extract_provenance(Untrusted()).evidence["type_chain"] == ["unknown"]
    loop = []
    loop.append(loop)
    assert diagnosis._extract_provenance(loop).evidence["model"] is None


def test_last_streaming_update_model_is_retained_by_actual_sdk_and_extractor(sdk_wire):
    from agent_framework import Agent, AgentResponse

    _, response = sdk_wire
    response.update(header=ROUTER, model="gpt-5.4-mini-2026-03-17")

    async def scenario():
        config = diagnosis.configuration(settings())
        async with diagnosis._router(config) as client, Agent(
            client=client, tools=[], default_options={"store": False},
        ) as agent:
            updates = [update async for update in agent.run("Synthetic offline evidence", stream=True)]
        return updates, AgentResponse.from_updates(updates)

    updates, combined = asyncio.run(scenario())
    # This pinned SDK prefers the served header even on early stream updates.
    assert updates[0].raw_representation.model == ROUTER
    assert updates[-1].raw_representation.model == ROUTER
    observed = diagnosis._extract_provenance(combined).evidence
    assert observed["model"] == response["model"] and observed["source"] == "body_model"
    assert observed["body_model"] == response["model"]
    assert observed["sdk_model"] == ROUTER
    assert observed["type_chain"] == [
        "AgentResponse", "list", "ChatResponseUpdate", "ResponseCompletedEvent", "Response",
    ]


def test_streaming_final_body_metadata_survives_later_sdk_only_router_update():
    from agent_framework import AgentResponse, AgentResponseUpdate, ChatResponse, ChatResponseUpdate
    from openai.types.responses import Response, ResponseCompletedEvent

    raw = Response.model_construct(model=PIN, status="completed", error=None)
    final = ResponseCompletedEvent.model_construct(response=raw, type="response.completed")
    updates = [
        ChatResponseUpdate(model=None),
        ChatResponseUpdate(model=ROUTER, raw_representation=final),
        ChatResponseUpdate(model=ROUTER),
    ]
    assert ChatResponse.from_updates(updates).model == ROUTER
    combined = AgentResponse.from_updates([
        AgentResponseUpdate(raw_representation=update) for update in updates
    ])
    observed = diagnosis._extract_provenance(combined).evidence
    assert observed["model"] == PIN and observed["body_model"] == PIN
    assert observed["sdk_model"] == ROUTER and observed["source"] == "body_model"
    assert observed["type_chain"] == [
        "AgentResponse", "list", "ChatResponseUpdate", "ResponseCompletedEvent", "Response",
    ]


def test_sdk_model_alone_never_becomes_underlying_model():
    from agent_framework import AgentResponse, ChatResponse

    observed = diagnosis._extract_provenance(AgentResponse(
        raw_representation=ChatResponse(model=PIN),
    ), served_model=ROUTER).evidence
    assert observed["model"] is None and observed["model_source"] is None
    assert observed["sdk_model"] == PIN and observed["router"] == ROUTER
    assert observed["source"] == "missing"


@pytest.mark.parametrize("model", ["", "GPT-6-ASTRA-2026-09-03"])
def test_last_stream_event_with_body_model_wins_without_normalizing_or_sdk_fallback(model):
    from agent_framework import AgentResponse, ChatResponseUpdate
    from openai.types.responses import Response, ResponseCompletedEvent

    def update(value):
        return ChatResponseUpdate(
            model=ROUTER, raw_representation=ResponseCompletedEvent.model_construct(
                type="response.completed",
                response=Response.model_construct(model=value, status="completed", error=None),
            ),
        )

    combined = AgentResponse(raw_representation=[
        update("gpt-5.4-mini-2026-03-17"), update(model), ChatResponseUpdate(model=PIN),
    ])
    observed = diagnosis._extract_provenance(combined, served_model="").evidence
    assert observed["model"] == model and observed["model_source"] == "response_body"
    assert observed["sdk_model"] == PIN
    assert observed["router"] == "" and observed["router_source"] == "served_model_header"


def test_final_failed_stream_event_remains_provider_failure_even_without_a_body_model():
    from agent_framework import AgentResponse, ChatResponseUpdate
    from openai.types.responses import Response, ResponseCompletedEvent, ResponseFailedEvent

    failed = Response.model_construct(model=None, status="failed", error=None)
    combined = AgentResponse(raw_representation=[
        ChatResponseUpdate(raw_representation=ResponseCompletedEvent.model_construct(
            type="response.completed",
            response=Response.model_construct(model=PIN, status="completed", error=None),
        )),
        ChatResponseUpdate(raw_representation=ResponseFailedEvent.model_construct(
            type="response.failed", response=failed,
        )),
    ])
    observed = diagnosis._extract_provenance(combined)
    assert observed.evidence["model"] == PIN
    assert observed.provider_response is failed


@pytest.mark.parametrize("status", ["failed", "incomplete", "in_progress", "queued", "cancelled"])
def test_nonempty_answer_from_failed_or_incomplete_response_remains_failure(sdk_wire, status):
    _, response = sdk_wire
    response["response_status"] = status
    with pytest.raises(ToolError) as caught:
        tool_call(make_tool(), **PAYLOAD)
    assert caught.value.code == "invalid_response"


def test_new_private_provenance_commits_atomically_and_legacy_replays_unchanged(
    sdk_wire, monkeypatch,
):
    table = Table()

    @asynccontextmanager
    async def ledger(config):
        yield shared.DiagnosisLedger(table)

    monkeypatch.setattr(diagnosis, "_ledger", ledger)
    store = HistoryStore()
    tool = make_tool(store)
    fresh = tool_call(tool, **PAYLOAD, idempotency_key="new-key")
    assert fresh == RESULT and len(table.inserted) == 1
    row = table.entities["new-key"]
    assert set(row) == {
        "PartitionKey", "RowKey", "request", "result", "created_at", "provenance",
    }
    assert json.loads(row["provenance"]) == fresh.provenance
    assert fresh.provenance["schema_version"] == "diagnosis-provenance.v4"
    assert type(fresh.provenance["wall_clock_date_in_request"]) is bool
    assert json.loads(row["result"]) == RESULT
    store.rows = None
    monkeypatch.setattr(diagnosis, "demo_date", lambda: pytest.fail("Replay recomputed clock"))
    replay = tool_call(tool, **PAYLOAD, idempotency_key="new-key")
    assert replay == fresh and replay.provenance == fresh.provenance
    with pytest.raises(ToolError) as caught:
        tool_call(tool, **{**PAYLOAD, "evidence": "changed"}, idempotency_key="new-key")
    assert caught.value.code == "idempotency_conflict"
    assert len(sdk_wire[0]) == 1 and len(store.calls) == 1
    v2 = {
        key: value for key, value in fresh.provenance.items()
        if key not in {"wall_clock_date_in_request", "upstream_response_id"}
    }
    v2["schema_version"] = "diagnosis-provenance.v2"
    table.entities["v2-key"] = {
        **row, "RowKey": "v2-key", "provenance": shared._encode(v2),
    }
    original = dict(table.entities["v2-key"])
    replay = tool_call(tool, **PAYLOAD, idempotency_key="v2-key")
    assert replay == fresh and replay.provenance == v2
    assert table.entities["v2-key"] == original
    v3 = {
        key: value for key, value in fresh.provenance.items() if key != "upstream_response_id"
    }
    v3["schema_version"] = "diagnosis-provenance.v3"
    table.entities["v3-key"] = {
        **row, "RowKey": "v3-key", "provenance": shared._encode(v3),
    }
    original = dict(table.entities["v3-key"])
    replay = tool_call(tool, **PAYLOAD, idempotency_key="v3-key")
    assert replay == fresh and replay.provenance == v3
    assert table.entities["v3-key"] == original
    legacy = {key: RESULT[key] for key in ("answer", "model")}
    table.entities["old-key"] = {
        **row, "RowKey": "old-key", "result": shared._encode(legacy),
    }
    table.entities["old-key"].pop("provenance")
    original = dict(table.entities["old-key"])
    assert tool_call(tool, **PAYLOAD, idempotency_key="old-key") == legacy
    assert table.entities["old-key"] == original and len(table.inserted) == 1
    ds8 = {
        "answer": RESULT["answer"], "model": ROUTER,
        "model_verified": "mismatch", "deployment": "model-router",
    }
    ds8_provenance = {
        "schema_version": "diagnosis-provenance.v1",
        "type_chain": ["AgentResponse", "ChatResponse", "Response"],
        "source": "served_model", "model": ROUTER, "body_model": PIN,
        "sdk_model": ROUTER, "served_model": ROUTER, "model_verified": "mismatch",
    }
    table.entities["ds8-key"] = {
        **row, "RowKey": "ds8-key", "result": shared._encode(ds8),
        "provenance": shared._encode(ds8_provenance),
    }
    original = dict(table.entities["ds8-key"])
    replay = tool_call(tool, **PAYLOAD, idempotency_key="ds8-key")
    assert replay == ds8 and replay.provenance == ds8_provenance
    assert table.entities["ds8-key"] == original and len(table.inserted) == 1


@pytest.mark.parametrize("model", [None, "", ROUTER])
def test_unknown_body_and_present_header_persist_atomically_without_changing_raw_slots(
    sdk_wire, monkeypatch, model,
):
    _, response = sdk_wire
    response.update(model=model)
    table = Table()

    @asynccontextmanager
    async def ledger(config):
        yield shared.DiagnosisLedger(table)

    monkeypatch.setattr(diagnosis, "_ledger", ledger)
    tool = make_tool()
    first = tool_call(tool, **PAYLOAD, idempotency_key="unknown-key")
    assert first["answer"] and first["model"] == model and first["model_verified"] == "unknown"
    assert first["router"] == ROUTER and first.provenance["served_model"] == ROUTER
    assert first["model_source"] == ("response_body" if model is not None else None)
    assert len(table.inserted) == 1
    assert json.loads(table.inserted[0]["result"]) == first
    assert json.loads(table.inserted[0]["provenance"]) == first.provenance
    replay = tool_call(tool, **PAYLOAD, idempotency_key="unknown-key")
    assert replay == first and replay.provenance == first.provenance


@pytest.mark.parametrize("ambiguous", [False, True])
def test_provenance_race_replays_immutable_winner_evidence(sdk_wire, ambiguous):
    candidate = tool_call(make_tool(), **PAYLOAD)
    winner = shared.DiagnosisResult(
        {**candidate, "answer": "Immutable winner", "model": "claude-opus-5-1",
         "model_verified": "mismatch", "router": None, "router_source": None},
        provenance={
            **candidate.provenance, "model": "claude-opus-5-1", "sdk_model": "claude-opus-5-1",
            "body_model": "claude-opus-5-1", "served_model": None,
            "source": "body_model", "model_verified": "mismatch", "match_form": None,
            "router": None, "router_source": None,
        },
    )
    table = Table()

    def race(entity):
        table.entities["key"] = {
            **entity, "result": shared._encode(winner),
            "provenance": shared._encode(winner.provenance),
        }
        raise (AzureError if ambiguous else ResourceExistsError)("Synthetic race")

    table.on_create = race
    result = asyncio.run(shared.DiagnosisLedger(table).commit("key", PAYLOAD, candidate))
    assert result == winner and result.provenance == winner.provenance
    assert len(table.inserted) == 1
    with pytest.raises(shared.DiagnosisError) as caught:
        asyncio.run(shared.DiagnosisLedger(table).replay("key", {**PAYLOAD, "question": "Changed"}))
    assert caught.value.code == "idempotency_conflict"


def test_provenance_corruption_is_not_success(sdk_wire):
    candidate = tool_call(make_tool(), **PAYLOAD)
    table = Table()
    ledger = shared.DiagnosisLedger(table)
    asyncio.run(ledger.commit("key", PAYLOAD, candidate))
    table.entities["key"]["provenance"] = shared._encode({
        **candidate.provenance, "model": "different-private-id",
    })
    with pytest.raises(shared.DiagnosisError) as caught:
        asyncio.run(ledger.replay("key", PAYLOAD))
    assert caught.value.code == "ledger_corrupt"


@pytest.mark.parametrize("model", [
    "model-router", " MODEL-ROUTER ", "claude-opus-5", "Anthropic-test", " CONFIGURED-ROUTER ",
])
def test_legacy_provenance_requirements_and_error_code_do_not_gate_current_results(
    monkeypatch, model,
):
    monkeypatch.setenv("ROUTER_DEPLOYMENT", "configured-router")
    legacy = {"answer": RESULT["answer"], "model": model}
    with pytest.raises(shared.DiagnosisError) as caught:
        shared._result(legacy)
    assert caught.value.code == "model_unavailable"
    current = {**legacy, "model_verified": "mismatch", "deployment": "model-router"}
    assert shared._result(current) == current


def test_actual_sdk_does_not_retry_paid_posts_or_expose_provider_bodies(sdk_wire, caplog):
    requests, response = sdk_wire
    response["status"] = 503
    with pytest.raises(ToolError) as caught:
        tool_call(make_tool(), **PAYLOAD)
    assert caught.value.code == "diagnosis_unavailable"
    assert len(requests) == 1
    assert "synthetic-secret" not in str(caught.value) + caplog.text


def test_actual_sdk_rejects_tool_calls_without_executing_them(sdk_wire):
    requests, response = sdk_wire
    response["output"] = [{
        "type": "function_call", "id": "fc_test", "call_id": "call_test",
        "name": "unauthorized_tool", "arguments": "{}",
    }]
    with pytest.raises(ToolError) as caught:
        tool_call(make_tool(), **PAYLOAD)
    assert caught.value.code == "invalid_response"
    assert len(requests) == 1


def test_actual_sdk_transport_and_service_identity_are_explicit(sdk_wire, monkeypatch):
    from azure.identity.aio import ManagedIdentityCredential

    client_ids = []

    def managed(**kwargs):
        client_ids.append(kwargs)
        return ManagedIdentityCredential(**kwargs)

    monkeypatch.setattr("azure.identity.aio.ManagedIdentityCredential", managed)
    monkeypatch.setattr(
        "azure.identity.aio.DefaultAzureCredential",
        lambda **kwargs: pytest.fail("Ambient credential fallback"),
    )
    monkeypatch.setenv("FOUNDRY_AGENT_INSTANCE_CLIENT_ID", "not-the-service")

    async def scenario():
        async with diagnosis._router(diagnosis.configuration(settings())) as client:
            assert client.client.max_retries == 0 and client.client.timeout == 30.0
            assert client.client._client.trust_env is False
            assert client.client._client.follow_redirects is False

    asyncio.run(scenario())
    assert client_ids == [{"client_id": CLIENT_ID}]


def test_failure_capture_preserves_tool_error_and_redacts_unknown_provider_metadata(monkeypatch):
    import httpx2
    from openai import APIStatusError
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    provider = TracerProvider(shutdown_on_exit=False)
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda *args, **kwargs: provider.get_tracer("test"))
    request = httpx2.Request("POST", "https://synthetic.invalid/synthetic-secret-path")
    response = httpx2.Response(403, request=request, headers={"x-request-id": "synthetic-secret-id"})
    cause = APIStatusError("synthetic-secret-message", response=response, body={
        "type": "synthetic-secret-type", "code": "synthetic-secret-code",
        "param": "synthetic-secret-param", "message": "synthetic-secret-body",
    })
    original = ToolError("diagnosis_unavailable", "Original safe tool error.")

    async def unavailable(payload, config, instructions, operation):
        raise original from cause

    monkeypatch.setattr(diagnosis, "_diagnose", unavailable)
    try:
        with pytest.raises(ToolError) as caught:
            tool_call(make_tool(), **PAYLOAD)
        assert caught.value is original and caught.value.__cause__ is cause
        span, = exporter.get_finished_spans()
        assert span.status.status_code is trace.StatusCode.ERROR
        assert span.attributes["diagnosis.error.family"] == "mcp_servers.common.models.ToolError"
        assert span.attributes["diagnosis.error.cause_family"] == "openai.APIStatusError"
        assert span.attributes["http.response.status_code"] == 403
        assert span.attributes["diagnosis.error.http_status"] == 403
        for field in ("type", "code"):
            assert span.attributes[f"diagnosis.error.provider_{field}_present"] is True
            assert span.attributes[f"diagnosis.error.provider_{field}"] == "unknown"
        assert span.attributes["diagnosis.request.input_sha256"] == sha256(
            shared._encode(PAYLOAD).encode("utf-8")
        ).hexdigest()
        assert span.attributes["diagnosis.request.endpoint_sha256"] == sha256(
            settings().diagnosis_project_endpoint.encode("utf-8")
        ).hexdigest()
        assert span.events == ()
        assert "synthetic-secret" not in str((span.attributes, span.status.description))
    finally:
        provider.shutdown()


@pytest.mark.parametrize("body_kind", ["nested", "json_string", "loaded_json", "loaded_string"])
def test_authorization_records_keep_templates_not_quoted_private_values(body_kind):
    import httpx2
    from openai import APIStatusError

    action = "Microsoft.CognitiveServices/accounts/AIServices/agents/storage/write"
    message = (
        "The client 'operator@example.invalid Bearer synthetic-private-token password=private' "
        f"with object id '{OID}' does not have authorization to perform action '{action}' "
        "over scope 'https://private.invalid/path?sig=private-query&identity=private-user' "
        "or the scope is invalid. If access was recently granted, please refresh your credentials."
    )
    body = {"error": {"innererror": {"code": "AuthorizationFailed", "message": message}}}
    request = httpx2.Request("POST", "https://synthetic.invalid")
    response = httpx2.Response(
        403, request=request, headers={"x-ms-error-code": "Forbidden"},
        content=message if body_kind == "loaded_string" else json.dumps(body),
    )
    sdk_body = body if body_kind == "nested" else (
        json.dumps(body) if body_kind == "json_string" else None
    )
    error = APIStatusError("private-sdk-format", response=response, body=sdk_body)
    attributes = telemetry._safe_failure_attributes({
        "diagnosis.error.http_status": 403, **telemetry._authorization_attributes(error),
    })
    prefix = "diagnosis.error.authorization_message"
    assert attributes[prefix] == (
        "The client '[redacted]' with object id '[redacted]' does not have authorization "
        f"to perform action '{action}' over scope '[redacted]'."
    )
    assert attributes[f"{prefix}_source"] == (
        "sdk_body" if body_kind in {"nested", "json_string"} else "response_content"
    )
    assert attributes[f"{prefix}_present"] is True
    assert attributes[f"{prefix}_unrecognized"] is False
    assert attributes[f"{prefix}_redacted"] is True
    assert attributes[f"{prefix}_truncated"] is False
    assert attributes["diagnosis.error.authorization_code"] == (
        "Forbidden" if body_kind == "loaded_string" else "AuthorizationFailed"
    )
    assert attributes["diagnosis.error.authorization_code_source"] == (
        "x_ms_error_code" if body_kind == "loaded_string" else
        "sdk_body" if body_kind in {"nested", "json_string"} else "response_content"
    )
    assert attributes["diagnosis.error.x_ms_error_code"] == "Forbidden"
    assert not any(value in json.dumps(attributes) for value in (
        "private", OID, "operator@", "Bearer", "password=", "?sig=",
    ))


@pytest.mark.parametrize("message", [
    "Forbidden",
    (
        f"Provider error echo: {PAYLOAD['question']} {PAYLOAD['evidence']} "
        f"Bearer {fake_token().token} operator@example.invalid ApiKey=private password=private "
        "Authorization=private ConnectionString=private https://private.invalid/?sig=private"
    ),
])
def test_unknown_or_request_echo_authorization_messages_are_not_treated_as_safe_prose(message):
    safe, unknown, redacted, truncated = telemetry._authorization_message(
        message, sensitive_values=("Forbidden", PAYLOAD["question"], PAYLOAD["evidence"]),
    )
    assert safe == "[redacted: unrecognized authorization message]"
    assert unknown is redacted is True
    assert truncated is False


def test_authorization_message_limit_counts_utf8_bytes_and_survives_export_revalidation():
    import httpx2
    from openai import APIStatusError

    message = "\n".join(["You don’t have permission to access this resource."] * 20)
    assert len(message) <= 1024 < len(message.encode("utf-8"))
    response = httpx2.Response(401, request=httpx2.Request("POST", "https://synthetic.invalid"))
    error = APIStatusError("private-sdk-format", response=response, body={"message": message})
    attributes = telemetry._safe_failure_attributes({
        "diagnosis.error.http_status": 401, **telemetry._authorization_attributes(error),
    })
    prefix = "diagnosis.error.authorization_message"
    assert len(attributes[prefix].encode("utf-8")) <= 1024
    assert attributes[prefix].encode("utf-8").decode("utf-8") == attributes[prefix]
    assert attributes[prefix].endswith("\n[truncated]")
    assert attributes[f"{prefix}_truncated"] is True
    assert attributes[f"{prefix}_unrecognized"] is False
    assert telemetry._safe_failure_attributes(attributes) == attributes


def test_unread_authorization_response_is_not_consumed_or_reported_as_empty_gateway_message():
    import httpx2
    from openai import APIStatusError

    class Unread(httpx2.SyncByteStream):
        def __iter__(self):
            pytest.fail("Authorization extraction consumed an unread response")

    response = httpx2.Response(
        403, request=httpx2.Request("POST", "https://synthetic.invalid"), stream=Unread(),
    )
    error = APIStatusError("private-sdk-format", response=response, body=None)
    attributes = telemetry._authorization_attributes(error)
    prefix = "diagnosis.error.authorization_message"
    assert attributes[f"{prefix}_source"] == "unavailable"
    assert attributes[f"{prefix}_present"] is False
    assert prefix not in attributes
    assert not response.is_stream_consumed


@pytest.mark.parametrize("status", [400, 500])
def test_non_authorization_failures_never_record_body_or_authorization_message(status):
    import httpx2
    from openai import APIStatusError

    class Span:
        def __init__(self):
            self.attributes = {}

        def set_attributes(self, attributes):
            self.attributes = attributes

        def set_status(self, status):
            pass

    response = httpx2.Response(
        status, request=httpx2.Request("POST", "https://synthetic.invalid"),
        headers={"x-ms-error-code": "Forbidden"},
        json={"error": {"message": "Forbidden\nprivate-loaded-body"}},
    )
    error = APIStatusError(
        "private-sdk-format", response=response, body={"message": "Forbidden\nprivate-sdk-body"},
    )
    span = Span()
    telemetry.record_diagnosis_failure(span, error)
    assert span.attributes["diagnosis.error.http_status"] == status
    assert not any("authorization" in key or "x_ms_error_code" in key for key in span.attributes)
    assert "private" not in json.dumps(span.attributes)


def test_ledger_client_is_fixed_table_explicit_service_identity_and_owned(monkeypatch):
    calls = []

    class Credential:
        def __init__(self, **kwargs):
            calls.append(("identity", kwargs))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            calls.append(("identity-close",))

    class Client(Table):
        def __init__(self, **kwargs):
            super().__init__()
            calls.append(("table", kwargs))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            calls.append(("table-close",))

    monkeypatch.setattr("azure.identity.aio.ManagedIdentityCredential", Credential)
    monkeypatch.setattr("azure.data.tables.aio.TableClient", Client)

    async def scenario():
        async with diagnosis._ledger(diagnosis.configuration(settings())) as ledger:
            assert await ledger.replay("key", PAYLOAD) is None

    asyncio.run(scenario())
    assert calls[0] == ("identity", {"client_id": CLIENT_ID})
    assert calls[1][1]["table_name"] == "idempotency"
    assert calls[1][1]["retry_total"] == 0
    assert calls[-2:] == [("table-close",), ("identity-close",)]


def test_authenticated_exact_host_w3c_boundary_links_model_without_audit_secrets(
    monkeypatch, sdk_wire,
):
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda *args, **kwargs: provider.get_tracer("test"))
    seen = []
    tool = make_tool()

    class Manager:
        def __init__(self, *args, **kwargs):
            pass

        @asynccontextmanager
        async def run(self):
            yield

        async def handle_request(self, scope, receive, send):
            seen.append(trace.get_current_span().get_span_context())
            result = await tool.handler(DeepDiagnosisArgs(**PAYLOAD))
            carrier = {}
            TraceContextTextMapPropagator().inject(carrier)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": json.dumps({
                **result, "traceparent": carrier.get("traceparent")
            }).encode()})

    monkeypatch.setattr(runtime, "StreamableHTTPSessionManager", Manager)
    app = runtime.build_http_app(None, settings())
    parent = "00-" + "1" * 32 + "-" + "2" * 16 + "-01"

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://tools.example.com",
        ) as client:
            assert (await client.post("/mcp", headers={"traceparent": parent})).status_code == 401
            assert not seen
            response = await client.post("/mcp", headers={
                "x-api-key": "synthetic-test-key", "traceparent": parent,
                "baggage": "secret=synthetic-secret",
                "x-ms-client-principal-id": "synthetic-secret-forged-identity",
            })
            assert response.status_code == 200
            assert seen[-1].trace_id == int("1" * 32, 16)
            assert response.json()["traceparent"].split("-")[1] == "1" * 32
            await client.post("/mcp", headers=[
                ("x-api-key", "synthetic-test-key"),
                ("traceparent", parent), ("traceparent", parent),
            ])
            assert seen[-1].trace_id != int("1" * 32, 16)
            sdk_wire[1]["status"] = 503
            with pytest.raises(ToolError):
                await client.post("/mcp", headers={
                    "x-api-key": "synthetic-test-key", "traceparent": parent,
                })

    try:
        asyncio.run(scenario())
        spans = exporter.get_finished_spans()
        first_request = next(span for span in spans if span.name == "mcp.request")
        assert first_request.parent.span_id == int("2" * 16, 16)
        assert any(span.name == "execute_tool" for span in spans)
        assert any(span.name.startswith("chat") for span in spans)
        assert any(span.attributes.get("gen_ai.response.model") == PIN for span in spans)
        assert "synthetic-secret" not in str([(s.attributes, s.events) for s in spans])
        requests, _ = sdk_wire
        assert requests[0].headers["traceparent"].split("-")[1] == "1" * 32
        assert "baggage" not in requests[0].headers
        assert "x-ms-client-principal-id" not in requests[0].headers
    finally:
        provider.shutdown()
