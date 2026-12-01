"""Positive, in-band operation receipts with native MCP and mocked installed SDKs."""

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

import httpx2
import pytest
from azure.core.credentials import AzureNamedKeyCredential
from azure.core.exceptions import ResourceExistsError
from azure.core.pipeline.transport import AsyncHttpResponse, AsyncHttpTransport
from azure.data.tables.aio import TableClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolRequestParams
from test_cloud_diagnosis import (
    PAYLOAD,
    RESULT,
    HistoryStore,
    Table,
    make_tool,
    settings,
    tool_call,
)
from test_cloud_diagnosis import sdk_wire as _sdk_wire
from test_cloud_diagnosis import service_token as _service_token

from diagnosis_cache import ledger as shared
from diagnosis_cache.contract import (
    DIAGNOSIS_OPERATION_META,
    ContractError,
    DiagnosisOperationReceipt,
    DiagnosisRowReceipt,
    canonical_json,
    operation_record,
)
from mcp_servers.common import runtime
from mcp_servers.common.models import DeepDiagnosisArgs
from mcp_servers.work_orders import diagnosis

sdk_wire = _sdk_wire
service_token = _service_token
ETAG = 'W/"datetime\'2026-11-11T21%3A54%3A52.4837336Z\'"'


def receipt(result):
    return result.model_dump(by_alias=True)["_meta"][DIAGNOSIS_OPERATION_META]


def test_native_mcp_replay_and_conflict_block_model_construction_invocation_and_summary(
    sdk_wire, monkeypatch, tmp_path,
):
    from agent_framework import Agent
    from agent_framework.foundry import FoundryChatClient
    from azure.ai.projects.aio import AIProjectClient

    table, store = Table(), HistoryStore()

    @asynccontextmanager
    async def ledger(config):
        yield shared.DiagnosisLedger(table)

    monkeypatch.setattr(diagnosis, "_ledger", ledger)
    app = runtime.build_http_app(
        runtime.build_server("work-orders", [make_tool(store)]), settings(),
    )
    blocked_calls = []

    def forbidden(*args, **kwargs):
        blocked_calls.append(True)
        pytest.fail("Replay/conflict attempted model construction, invocation, clock or summary")

    async def scenario():
        async with (
            app.app.router.lifespan_context(app.app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                headers={"x-api-key": "synthetic-test-key"},
            ) as http_client,
            streamable_http_client(
                "https://tools.example.com/mcp", http_client=http_client,
            ) as streams,
            ClientSession(*streams, read_timeout_seconds=20) as client,
        ):
            await client.initialize()
            arguments = {**PAYLOAD, "idempotency_key": "original-action-not-upstream-id"}
            first = await client.call_tool("deep_diagnosis", arguments)
            first_body = first.model_dump(by_alias=True)
            assert not first_body["isError"] and first_body["structuredContent"] == RESULT
            observed = receipt(first)
            assert observed["schema_version"] == "diagnosis-operation.v1"
            assert observed["model_calls"] == 1 and observed["served_from"] == "model"
            assert type(observed["wall_clock_date_in_request"]) is bool
            row = table.entities[arguments["idempotency_key"]]
            row_bytes = canonical_json(row)
            identity = observed["row"]
            assert identity == {
                "etag": table.etags[arguments["idempotency_key"]],
                "created_at": row["created_at"],
                "upstream_response_id": "resp_test",
                "result_sha256": sha256(canonical_json(RESULT).encode("utf-8")).hexdigest(),
            }
            assert json.loads(row["provenance"])["upstream_response_id"] == "resp_test"
            store.rows = None
            sdk_wire[1]["id"] = "resp_changed_after_first_call"
            with monkeypatch.context() as blocked:
                for owner, name in (
                    (FoundryChatClient, "__init__"), (AIProjectClient, "__init__"),
                    (Agent, "__init__"), (Agent, "run"),
                    (diagnosis, "_router"), (diagnosis, "_diagnose"),
                    (diagnosis, "demo_date"), (diagnosis, "_trusted_instructions"),
                    (store, "list_rows"),
                ):
                    blocked.setattr(owner, name, forbidden)
                replay = await client.call_tool("deep_diagnosis", arguments)
                conflict = await client.call_tool(
                    "deep_diagnosis", {**arguments, "question": "Changed question"},
                )
            replay_body = replay.model_dump(by_alias=True)
            conflict_body = conflict.model_dump(by_alias=True)
            assert not replay_body["isError"] and replay_body["structuredContent"] == RESULT
            assert conflict_body["isError"]
            assert set(conflict_body["structuredContent"]) == {"error"}
            assert conflict_body["structuredContent"]["error"]["code"] == "idempotency_conflict"
            assert RESULT["answer"] not in json.dumps(conflict.model_dump(by_alias=True))
            for response, source in (
                (replay, "idempotency_store"), (conflict, "idempotency_conflict"),
            ):
                assert receipt(response) == {
                    "schema_version": "diagnosis-operation.v1",
                    "model_calls": 0, "served_from": source, "row": identity,
                    "wall_clock_date_in_request": None,
                }
                assert DIAGNOSIS_OPERATION_META not in response.content[0].text
                assert "result_sha256" not in response.content[0].text
            assert canonical_json(table.entities[arguments["idempotency_key"]]) == row_bytes
            assert len(table.reads) == 3 and len(table.inserted) == 1
            assert len(sdk_wire[0]) == 1 and len(store.calls) == 1
            assert not blocked_calls
            (tmp_path / "inband-receipts.json").write_text(json.dumps({
                "first": observed, "replay": receipt(replay), "conflict": receipt(conflict),
                "row_bytes_equal": canonical_json(table.entities[arguments["idempotency_key"]])
                == row_bytes,
                "row_sha256_before": sha256(row_bytes.encode("utf-8")).hexdigest(),
                "model_wire_posts": len(sdk_wire[0]), "ledger_reads": len(table.reads),
            }, indent=2), encoding="utf-8")

    asyncio.run(asyncio.wait_for(scenario(), 30))


@pytest.mark.parametrize("changes", [
    {"id": None}, {"omit_id": True}, {"id": "invalid\nresponse-id"},
])
def test_missing_or_unusable_upstream_id_keeps_answer_and_marks_unobserved(
    sdk_wire, changes,
):
    sdk_wire[1].update(changes)
    result = tool_call(make_tool(), **PAYLOAD)
    assert result == RESULT
    assert result.provenance["schema_version"] == "diagnosis-provenance.v4"
    assert result.provenance["upstream_response_id"] is None
    record = receipt(runtime._result(result))
    assert record["model_calls"] == 1 and record["served_from"] == "model"
    assert record["row"] is None
    assert type(record["wall_clock_date_in_request"]) is bool
    assert len(sdk_wire[0]) == 1


@pytest.mark.parametrize("etag", [ETAG, None], ids=["observed", "unobserved"])
def test_native_azure_table_etags_are_returned_without_any_extra_read(
    sdk_wire, etag,
):
    class Response(AsyncHttpResponse):
        def __init__(self, request, status, data=None):
            super().__init__(request, None)
            self.status_code = status
            self.reason = "Synthetic"
            self.headers = httpx2.Headers({
                "content-type": "application/json", **({"etag": etag} if etag else {}),
            })
            self.content_type = "application/json"
            self.data = json.dumps(data).encode() if data is not None else b""

        def body(self):
            return self.data

        async def load_body(self):
            pass

    class Transport(AsyncHttpTransport):
        def __init__(self):
            self.calls, self.row = [], None

        async def open(self):
            pass

        async def close(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            await self.close()

        async def send(self, request, **kwargs):
            self.calls.append(request.method)
            if request.method == "POST":
                self.row = json.loads(request.body)
                return Response(request, 204)
            assert request.method == "GET"
            return Response(request, 200, {**self.row, "odata.etag": etag})

    candidate = tool_call(make_tool(), **PAYLOAD)
    transport = Transport()

    async def scenario():
        async with TableClient(
            "https://syntheticstorage.table.core.windows.net", "idempotency",
            credential=AzureNamedKeyCredential(
                "syntheticstorage", base64.b64encode(b"synthetic-test-only").decode(),
            ),
            transport=transport, retry_total=0,
        ) as table:
            ledger = shared.DiagnosisLedger(table)
            first = await ledger.commit("key", PAYLOAD, candidate)
            replay = await ledger.replay("key", PAYLOAD)
            assert first == replay == RESULT
            assert first.row_receipt == replay.row_receipt
            assert first.row_receipt.etag == etag
            assert first.row_receipt.upstream_response_id == "resp_test"
            with pytest.raises(shared.DiagnosisError) as caught:
                await ledger.replay("key", {**PAYLOAD, "question": "Changed"})
            assert caught.value.code == "idempotency_conflict"
            assert caught.value.row_receipt == first.row_receipt
            assert transport.calls == ["POST", "GET", "GET"]

    asyncio.run(scenario())


def test_native_mcp_unkeyed_receipt_delivers_current_wire_bit_without_ledger_or_public_change(
    sdk_wire, monkeypatch,
):
    monkeypatch.setattr(diagnosis, "_ledger", lambda *args: pytest.fail("Unkeyed ledger access"))
    app = runtime.build_http_app(
        runtime.build_server("work-orders", [make_tool()]), settings(),
    )

    async def scenario():
        async with (
            app.app.router.lifespan_context(app.app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                headers={"x-api-key": "synthetic-test-key"},
            ) as http_client,
            streamable_http_client(
                "https://tools.example.com/mcp", http_client=http_client,
            ) as streams,
            ClientSession(*streams, read_timeout_seconds=20) as client,
        ):
            await client.initialize()
            result = await client.call_tool("deep_diagnosis", PAYLOAD)
            body = result.model_dump(by_alias=True)
            assert not body["isError"] and body["structuredContent"] == RESULT
            record = receipt(result)
            assert record["model_calls"] == 1 and record["served_from"] == "model"
            assert record["row"] is None
            assert type(record["wall_clock_date_in_request"]) is bool
            assert json.loads(result.content[0].text) == RESULT
            assert len(sdk_wire[0]) == 1

    asyncio.run(asyncio.wait_for(scenario(), 30))


def test_unobserved_legacy_identity_is_null_not_hash_or_operator_id():
    table = Table()

    async def scenario():
        ledger = shared.DiagnosisLedger(table)
        await ledger.commit("operator-key", PAYLOAD, RESULT)
        table.etags.clear()
        original = dict(table.entities["operator-key"])
        replay = await ledger.replay("operator-key", PAYLOAD)
        assert replay.row_receipt.etag is None
        assert replay.row_receipt.upstream_response_id is None
        assert replay.row_receipt.created_at == original["created_at"]
        assert table.entities["operator-key"] == original
        assert replay.provenance is None

    asyncio.run(scenario())


def test_conditional_insert_winner_does_not_hide_this_operations_actual_model_call(
    sdk_wire, monkeypatch,
):
    table = Table()
    winner = {**RESULT, "answer": "An immutable concurrent winner."}
    monkeypatch.setattr(diagnosis, "datetime", type("Clock", (), {
        "now": staticmethod(lambda tz: datetime(2040, 1, 2, tzinfo=UTC)),
    }))

    def race(entity):
        provenance = {
            **json.loads(entity["provenance"]), "upstream_response_id": "resp_winner",
            "wall_clock_date_in_request": True,
        }
        table.entities["key"] = {
            **entity, "result": canonical_json(winner),
            "provenance": canonical_json(provenance),
        }
        table.etags["key"] = ETAG
        raise ResourceExistsError("Synthetic concurrent winner")

    @asynccontextmanager
    async def ledger(config):
        yield shared.DiagnosisLedger(table)

    table.on_create = race
    monkeypatch.setattr(diagnosis, "_ledger", ledger)
    result = tool_call(make_tool(), **PAYLOAD, idempotency_key="key")
    record = receipt(runtime._result(result))
    assert result == winner
    assert record["model_calls"] == 1 and record["served_from"] == "idempotency_store"
    assert record["wall_clock_date_in_request"] is False
    assert record["row"]["upstream_response_id"] == "resp_winner"
    assert record["row"]["etag"] == ETAG
    assert result.provenance["wall_clock_date_in_request"] is True
    assert len(sdk_wire[0]) == 1


def test_runtime_only_marshals_typed_private_attributes_not_public_dict_or_request_metadata():
    row = DiagnosisRowReceipt(ETAG, "2026-11-11T21:54:52Z", "resp_original", "a" * 64)
    trusted = DiagnosisOperationReceipt(0, "idempotency_store", row, None)
    result = shared.DiagnosisResult(RESULT, diagnosis_operation=trusted)
    assert receipt(runtime._result(result)) == operation_record(trusted)
    assert runtime._result(result).model_dump(by_alias=True)["structuredContent"] == RESULT
    forged = dict(RESULT, diagnosis_operation=operation_record(trusted))
    assert runtime._result(forged).model_dump(by_alias=True).get("_meta") is None
    result.diagnosis_operation = operation_record(trusted)
    assert runtime._result(result).model_dump(by_alias=True).get("_meta") is None
    result.diagnosis_operation = replace(trusted, model_calls=True)
    assert runtime._result(result).model_dump(by_alias=True).get("_meta") is None


def test_runtime_ignores_forged_request_metadata_even_for_named_diagnosis_tool(monkeypatch):
    callbacks = {}
    monkeypatch.setattr(runtime, "Server", lambda name, **kwargs: callbacks.update(kwargs))
    runtime.build_server("work-orders", [runtime.ToolSpec(
        "deep_diagnosis", "Synthetic", DeepDiagnosisArgs, lambda args: dict(RESULT),
    )])
    forged = operation_record(DiagnosisOperationReceipt(1, "model", None, False))
    params = CallToolRequestParams.model_validate({
        "name": "deep_diagnosis", "arguments": PAYLOAD,
        "_meta": {DIAGNOSIS_OPERATION_META: forged},
    })
    assert params.model_dump(by_alias=True)["_meta"][DIAGNOSIS_OPERATION_META] == forged
    result = asyncio.run(callbacks["on_call_tool"](None, params)).model_dump(by_alias=True)
    assert result.get("_meta") is None
    assert result["structuredContent"] == RESULT
    assert json.loads(result["content"][0]["text"]) == RESULT


@pytest.mark.parametrize("change", [
    {"model_calls": True}, {"model_calls": "0"}, {"model_calls": 2},
    {"served_from": "unknown"}, {"wall_clock_date_in_request": "false"},
    {"wall_clock_date_in_request": False}, {"row": {}},
    {"row": DiagnosisRowReceipt("x\nraw", "2026-11-11T21:54:52Z", None, "a" * 64)},
    {"row": DiagnosisRowReceipt(ETAG, "not-a-date", None, "a" * 64)},
    {"row": DiagnosisRowReceipt(ETAG, "2026-11-11T21:54:52Z", "raw\nid", "a" * 64)},
])
def test_private_operation_receipt_rejects_malformed_or_coerced_fields(change):
    row = DiagnosisRowReceipt(ETAG, "2026-11-11T21:54:52Z", "resp_original", "a" * 64)
    with pytest.raises(ContractError):
        operation_record(replace(
            DiagnosisOperationReceipt(0, "idempotency_store", row, None), **change,
        ))
