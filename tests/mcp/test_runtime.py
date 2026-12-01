import asyncio
import sqlite3
import threading

import httpx
import pytest
from pydantic import ValidationError

from mcp_servers.common import runtime
from mcp_servers.common.auth import APIKeyAuth
from mcp_servers.common.models import GetAssetArgs, ToolError
from mcp_servers.common.runtime import (
    ServerSettings,
    ToolSpec,
    build_http_app,
    build_server,
    parse_settings,
    run_server,
)
from mcp_servers.common.store import TableStoreError

ENDPOINT = "https://syntheticstorage.table.core.windows.net"
CLIENT_ID = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for name in (
        "DATA_BACKEND",
        "WRITE_MODE",
        "LOCAL_DATA_DIR",
        "OUTBOX_DIR",
        "HOST",
        "PORT",
        "MCP_REQUIRE_KEY",
        "MCP_API_KEY",
        "MCP_ALLOWED_HOSTS",
        "DEMO_DATE",
        "SCHEDULER",
        "STORAGE_TABLE_ENDPOINT",
        "AZURE_CLIENT_ID",
        "AZURE_TOKEN_CREDENTIALS",
        "MCP_DIAGNOSIS_ENABLED",
        "AZURE_AI_PROJECT_ENDPOINT",
        "ROUTER_DEPLOYMENT",
    ):
        monkeypatch.delenv(name, raising=False)


def _app():
    return build_http_app(
        build_server(
            "runtime-test",
            [
                ToolSpec(
                    "get_asset",
                    "Read a test asset",
                    GetAssetArgs,
                    lambda args: {"asset_id": args.asset_id},
                ),
            ],
        ),
        ServerSettings(api_key="synthetic-test-key"),
    )


@pytest.mark.parametrize(
    "headers",
    [{}, {"x-api-key": "wrong"}, [("x-api-key", "synthetic-test-key"), ("x-api-key", "wrong")]],
)
def test_http_rejects_missing_wrong_and_duplicate_keys_before_protocol_handling(headers):
    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app()),
            base_url="http://localhost",
        ) as client:
            response = await client.post("/mcp", headers=headers, content=b"not JSON")
            assert response.status_code == 401
            assert response.json()["error"]["code"] == "unauthorized"
            assert "synthetic-test-key" not in response.text

    asyncio.run(scenario())


def test_http_refuses_missing_key_and_unauthenticated_nonloopback():
    server = build_server("test", [])
    with pytest.raises(ValueError, match="MCP_API_KEY"):
        build_http_app(server, ServerSettings())
    with pytest.raises(ValueError, match="loopback"):
        build_http_app(server, ServerSettings(require_key=False, host="0.0.0.0"))


def test_cli_settings_override_environment_without_printing_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_BACKEND", "sqlite")
    monkeypatch.setenv("WRITE_MODE", "execute")
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path / "old-data"))
    monkeypatch.setenv("OUTBOX_DIR", str(tmp_path / "old-outbox"))
    monkeypatch.setenv("MCP_API_KEY", "synthetic-test-key")
    _, stdio, settings = parse_settings(
        "parts",
        [
            "--stdio",
            "--backend",
            "sqlite",
            "--write-mode",
            "queue",
            "--data",
            str(tmp_path / "data"),
            "--outbox",
            str(tmp_path / "outbox"),
        ],
    )
    assert stdio
    assert settings.write_mode == "queue"
    assert settings.database_path == tmp_path / "data" / "field.db"
    assert settings.outbox == tmp_path / "outbox"
    assert "synthetic-test-key" not in repr(settings)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PORT", "0"),
        ("PORT", "65536"),
        ("PORT", "bad"),
        ("MCP_REQUIRE_KEY", "yes"),
        ("SCHEDULER", "invented"),
        ("DEMO_DATE", "2026-02-29"),
    ],
)
def test_invalid_environment_is_an_explicit_startup_error(name, value, monkeypatch, capsys):
    monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as error:
        parse_settings("parts", [])
    assert error.value.code == 2
    assert "error:" in capsys.readouterr().err


def test_cloud_queue_is_explicitly_rejected_before_any_provider_access(capsys):
    with pytest.raises(SystemExit) as error:
        parse_settings("parts", ["--backend", "tables"])
    assert error.value.code == 2
    assert "Cloud queue mode is unsupported" in capsys.readouterr().err


def test_cloud_settings_require_and_validate_keyless_table_endpoint(monkeypatch, capsys):
    monkeypatch.setenv("DATA_BACKEND", "tables")
    monkeypatch.setenv("WRITE_MODE", "execute")
    with pytest.raises(SystemExit):
        parse_settings("parts", [])
    assert "requires STORAGE_TABLE_ENDPOINT" in capsys.readouterr().err
    monkeypatch.setenv("STORAGE_TABLE_ENDPOINT", ENDPOINT + "/")
    monkeypatch.setenv("AZURE_CLIENT_ID", CLIENT_ID)
    _, stdio, settings = parse_settings("parts", ["--stdio"])
    assert stdio
    assert settings.storage_table_endpoint == ENDPOINT
    assert settings.azure_client_id == CLIENT_ID
    with pytest.raises(ValidationError, match="queue"):
        ServerSettings(backend="tables", storage_table_endpoint=ENDPOINT)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://syntheticstorage.table.core.windows.net",
        "https://example.invalid",
        ENDPOINT + "?sig=synthetic-secret",
        "https://user:synthetic-secret@syntheticstorage.table.core.windows.net",
        ENDPOINT + "/extra",
    ],
)
def test_cloud_endpoint_configuration_errors_do_not_echo_secret_inputs(
    endpoint, monkeypatch, capsys
):
    monkeypatch.setenv("STORAGE_TABLE_ENDPOINT", endpoint)
    with pytest.raises(SystemExit) as error:
        parse_settings("parts", ["--backend", "tables", "--write-mode", "execute"])
    assert error.value.code == 2
    stderr = capsys.readouterr().err
    assert "STORAGE_TABLE_ENDPOINT" in stderr
    assert "synthetic-secret" not in stderr
    assert endpoint not in stderr


@pytest.mark.parametrize(
    "host",
    [
        "*.example.com",
        "https://tools.example.com",
        "tools.example.com:*",
        "tools.example.com/evil",
        "",
        "user@tools.example.com",
    ],
)
def test_nonloopback_allowed_hosts_must_be_exact(host):
    with pytest.raises(ValidationError):
        ServerSettings(allowed_hosts=[host])


def test_exact_cloud_host_and_existing_loopback_port_rules_are_accepted():
    settings = ServerSettings(allowed_hosts=["tools.example.com", "127.0.0.1:*"])
    assert settings.allowed_hosts == ["tools.example.com", "127.0.0.1:*"]


def test_external_http_keeps_exact_host_origin_and_api_key_guards():
    app = build_http_app(
        build_server("cloud-host-test", []),
        ServerSettings(
            host="0.0.0.0",
            api_key="synthetic-test-key",
            allowed_hosts=["tools.example.com"],
        ),
    )

    async def scenario():
        async with (
            app.app.router.lifespan_context(app.app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://tools.example.com",
            ) as client,
        ):
            assert (await client.post("/mcp", content=b"{}")).status_code == 401
            keyed = {"x-api-key": "synthetic-test-key", "content-type": "application/json"}
            wrong_host = await client.post(
                "/mcp", headers={**keyed, "host": "tools.example.com.evil"}, content=b"{}"
            )
            assert wrong_host.status_code == 421
            wrong_origin = await client.post(
                "/mcp", headers={**keyed, "origin": "https://evil.example.com"}, content=b"{}"
            )
            assert wrong_origin.status_code == 403
            exact = await client.post("/mcp", headers=keyed, content=b"{}")
            assert exact.status_code not in {401, 403, 421}

    asyncio.run(scenario())


def test_managed_identity_never_falls_back_to_developer_identity(monkeypatch):
    calls = []

    def managed(**kwargs):
        calls.append(kwargs)
        return object()

    def no_default(**_kwargs):
        raise AssertionError("Cloud identity must never use DefaultAzureCredential")

    monkeypatch.setattr("azure.identity.ManagedIdentityCredential", managed)
    monkeypatch.setattr("azure.identity.DefaultAzureCredential", no_default)
    runtime._credential(ServerSettings(azure_client_id=CLIENT_ID), stdio=False)
    assert calls == [{"client_id": CLIENT_ID}]

    def fail_managed(**_kwargs):
        raise TableStoreError("Identity unavailable")

    monkeypatch.setattr("azure.identity.ManagedIdentityCredential", fail_managed)
    with pytest.raises(TableStoreError):
        runtime._credential(ServerSettings(azure_client_id=CLIENT_ID), stdio=False)
    with pytest.raises(ValueError, match="requires AZURE_CLIENT_ID"):
        runtime._credential(ServerSettings(host="0.0.0.0"), stdio=False)


def test_development_default_credential_only_uses_existing_current_user_cli_session():
    credential = runtime._credential(ServerSettings(), stdio=True)
    try:
        assert [type(item).__name__ for item in credential.credentials] == ["AzureCliCredential"]
    finally:
        credential.close()


def test_cloud_runtime_wires_both_stores_and_closes_clients_without_sqlite(monkeypatch, tmp_path):
    from mcp_servers.common.cloud_writes import AzureWriteStore
    from mcp_servers.common.store import TableStore

    monkeypatch.setenv("DATA_BACKEND", "tables")
    monkeypatch.setenv("WRITE_MODE", "execute")
    monkeypatch.setenv("STORAGE_TABLE_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("AZURE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("MCP_API_KEY", "synthetic-test-key")
    events = []
    credential = type("Credential", (), {"close": lambda self: events.append("credential")})()
    monkeypatch.setattr(runtime, "_credential", lambda settings, stdio: credential)

    def no_local(*_args, **_kwargs):
        raise AssertionError("The cloud backend must never open SQLite or an outbox")

    monkeypatch.setattr(runtime, "SqliteStore", no_local)
    monkeypatch.setattr("mcp_servers.common.idempotency.WriteStore", no_local)

    class Reads:
        def __init__(self, endpoint, **kwargs):
            assert endpoint == ENDPOINT
            assert kwargs == {"credential": credential, "timeout_seconds": 10}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            events.append("reads")

    class Writes:
        def __init__(self, endpoint, **kwargs):
            assert endpoint == ENDPOINT
            assert kwargs == {"credential": credential}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            events.append("writes")

    contexts = []
    monkeypatch.setattr(runtime, "TableStore", Reads)
    monkeypatch.setattr("mcp_servers.common.cloud_writes.AzureWriteStore", Writes)
    monkeypatch.setattr("uvicorn.run", lambda *_args, **_kwargs: events.append("serve"))

    def tools(context):
        contexts.append(context)
        return []

    assert (
        run_server(
            "parts",
            tools,
            ["--data", str(tmp_path / "missing"), "--outbox", str(tmp_path / "unused")],
        )
        == 0
    )
    assert isinstance(contexts[0].store, Reads)
    assert isinstance(contexts[0].writes, Writes)
    assert events == ["serve", "writes", "reads", "credential"]
    assert not (tmp_path / "missing").exists()
    assert not (tmp_path / "unused").exists()
    assert TableStore is not Reads and AzureWriteStore is not Writes


@pytest.mark.parametrize("failure_point", ["read_init", "write_init", "serve"])
def test_cloud_startup_failure_is_secret_safe_and_closes_acquired_resources(
    monkeypatch, capsys, caplog, failure_point
):
    from azure.core.exceptions import HttpResponseError

    monkeypatch.setenv("STORAGE_TABLE_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("MCP_API_KEY", "synthetic-test-key")
    closed = []
    credential = type("Credential", (), {"close": lambda self: closed.append("credential")})()
    monkeypatch.setattr(runtime, "_credential", lambda settings, stdio: credential)

    class Reads:
        def __init__(self, *_args, **_kwargs):
            if failure_point == "read_init":
                raise TableStoreError("synthetic-secret-raw-provider-data")

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            closed.append("reads")

    def fail(*_args, **_kwargs):
        raise HttpResponseError("synthetic-secret-raw-provider-data")

    monkeypatch.setattr(runtime, "TableStore", Reads)
    if failure_point == "write_init":
        monkeypatch.setattr("mcp_servers.common.cloud_writes.AzureWriteStore", fail)
    else:
        monkeypatch.setattr("mcp_servers.common.cloud_writes.AzureWriteStore", Reads)
    monkeypatch.setattr("uvicorn.run", fail)
    with pytest.raises(SystemExit) as error:
        run_server("parts", lambda context: [], ["--backend", "tables", "--write-mode", "execute"])
    assert error.value.code == 2
    assert closed[-1] == "credential"
    assert len(closed) == {"read_init": 1, "write_init": 2, "serve": 3}[failure_point]
    assert "synthetic-secret" not in capsys.readouterr().err + caplog.text


@pytest.mark.parametrize("provider", ["table", "azure", "sqlite"])
def test_storage_errors_are_mcp_tool_errors_without_provider_secrets(provider, monkeypatch, caplog):
    from azure.core.exceptions import HttpResponseError
    from mcp.types import CallToolRequestParams

    error_type = {
        "table": TableStoreError,
        "azure": HttpResponseError,
        "sqlite": sqlite3.OperationalError,
    }[provider]

    def fail(_args):
        raise error_type("synthetic-secret-raw-provider-data")

    callbacks = {}

    def capture_server(_name, **kwargs):
        callbacks.update(kwargs)

    monkeypatch.setattr(runtime, "Server", capture_server)
    build_server("test", [ToolSpec("get_asset", "Test failure", GetAssetArgs, fail)])
    result = asyncio.run(
        callbacks["on_call_tool"](
            None, CallToolRequestParams(name="get_asset", arguments={"asset_id": "PMP-003"})
        )
    )
    value = result.model_dump(by_alias=True)
    assert value["isError"] is True
    assert value["structuredContent"]["error"]["code"] == "storage_error"
    assert "synthetic-secret" not in result.model_dump_json() + caplog.text


def test_local_runtime_still_uses_snapshot_and_local_write_store(context_factory, monkeypatch):
    from mcp_servers.common.idempotency import WriteStore
    from mcp_servers.common.store import SqliteStore

    context = context_factory()
    monkeypatch.setenv("MCP_API_KEY", "synthetic-test-key")
    captured = []
    monkeypatch.setattr("uvicorn.run", lambda *_args, **_kwargs: None)

    def no_cloud(*_args, **_kwargs):
        raise AssertionError("Local runtime must not construct cloud clients or credentials")

    monkeypatch.setattr(runtime, "TableStore", no_cloud)
    monkeypatch.setattr(runtime, "_credential", no_cloud)
    assert (
        run_server(
            "parts",
            lambda value: captured.append(value) or [],
            [
                "--backend",
                "sqlite",
                "--write-mode",
                "queue",
                "--data",
                str(context.settings.data),
                "--outbox",
                str(context.settings.outbox),
            ],
        )
        == 0
    )
    assert isinstance(captured[0].store, SqliteStore)
    assert isinstance(captured[0].writes, WriteStore)


def test_local_settings_ignore_unused_cloud_only_environment(monkeypatch):
    monkeypatch.setenv("STORAGE_TABLE_ENDPOINT", "not-a-cloud-endpoint")
    monkeypatch.setenv("AZURE_CLIENT_ID", "not-a-client-id")
    _, _, settings = parse_settings("parts", ["--backend", "sqlite"])
    assert settings.storage_table_endpoint is None
    assert settings.azure_client_id is None


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("bad_arguments", [False, True])
def test_local_failure_cause_survives_parser_without_private_messages(
    monkeypatch, caplog, local, bad_arguments,
):
    import json

    from mcp.types import CallToolRequestParams

    from field_agent.bounds import MAX_TOOL_FAILURE_BYTES, bounded_tool_result

    secret = "PRIVATE_SYNTHETIC_JOB_AND_PROVIDER_BODY"
    reached = []

    def fail(_args):
        reached.append(True)
        raise ToolError("not_found", secret, reason="unknown_job")

    callbacks = {}
    monkeypatch.setattr(runtime, "Server", lambda _name, **kwargs: callbacks.update(kwargs))
    build_server(
        "test", [ToolSpec("get_asset", "Read", GetAssetArgs, fail)], local_diagnostics=local,
    )
    result = asyncio.run(callbacks["on_call_tool"](None, CallToolRequestParams(
        name="get_asset", arguments={"asset_id": [] if bad_arguments else secret},
    )))
    assert result.is_error
    assert bool(reached) is not bad_arguments
    assert ("diagnostic" in result.structured_content["error"]) is local
    parsed = bounded_tool_result(result, local_diagnostics=local)
    envelope = json.loads(parsed)
    assert envelope["isError"] is True
    assert len(parsed.encode("utf-8")) <= MAX_TOOL_FAILURE_BYTES
    if local:
        assert envelope["error"]["cause"] == {
            "code": "invalid_arguments" if bad_arguments else "not_found",
            "stage": "argument_validation" if bad_arguments else "tool_handler",
            "cause_type": "ValidationError" if bad_arguments else "ToolError",
            "reason": "unavailable" if bad_arguments else "unknown_job",
        }
    else:
        assert "cause" not in envelope["error"]
    assert secret not in parsed + caplog.text + repr([vars(record) for record in caplog.records])


def test_auth_comparison_accepts_utf8_without_type_errors():
    app = APIKeyAuth(_app(), "synthetic-\u00e9")

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
        ) as client:
            response = await client.post("/mcp")
            assert response.status_code == 401

    asyncio.run(scenario())


def _callbacks(monkeypatch, handler, *, offload_sync=False):
    callbacks = {}
    monkeypatch.setattr(runtime, "Server", lambda _name, **kwargs: callbacks.update(kwargs))
    build_server(
        "async-test", [ToolSpec("get_asset", "Read", GetAssetArgs, handler)],
        offload_sync=offload_sync,
    )
    return callbacks


def test_async_handlers_are_awaited_and_preserve_safe_tool_errors(monkeypatch):
    from mcp.types import CallToolRequestParams

    calls = []

    async def handler(args):
        await asyncio.sleep(0)
        calls.append(args.asset_id)
        if args.asset_id == "FAIL":
            raise ToolError("model_unavailable", "The model is unavailable.")
        return {"asset_id": args.asset_id}

    callbacks = _callbacks(monkeypatch, handler)

    async def scenario():
        good = await callbacks["on_call_tool"](
            None, CallToolRequestParams(name="get_asset", arguments={"asset_id": "PMP-003"})
        )
        bad = await callbacks["on_call_tool"](
            None, CallToolRequestParams(name="get_asset", arguments={"asset_id": "FAIL"})
        )
        good = good.model_dump(by_alias=True)
        bad = bad.model_dump(by_alias=True)
        assert good["structuredContent"] == {"asset_id": "PMP-003"}
        assert not good["isError"]
        assert bad["isError"]
        assert bad["structuredContent"]["error"]["code"] == "model_unavailable"

    asyncio.run(scenario())
    assert calls == ["PMP-003", "FAIL"]


def test_cloud_sync_dispatch_is_off_loop_but_local_stays_same_thread(monkeypatch):
    from mcp.types import CallToolRequestParams

    main_thread = threading.get_ident()
    started = threading.Event()
    release = threading.Event()

    def blocking(args):
        started.set()
        assert release.wait(5)
        return {"thread": threading.get_ident(), "asset_id": args.asset_id}

    callbacks = _callbacks(monkeypatch, blocking, offload_sync=True)

    async def scenario():
        call = asyncio.create_task(callbacks["on_call_tool"](
            None, CallToolRequestParams(name="get_asset", arguments={"asset_id": "PMP-003"})
        ))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            assert not call.done()
            release.set()
            assert (await call).model_dump(by_alias=True)["structuredContent"]["thread"] != main_thread
        finally:
            release.set()
            await call

    asyncio.run(scenario())
    local = _callbacks(monkeypatch, lambda args: {"thread": threading.get_ident()})
    result = asyncio.run(local["on_call_tool"](
        None, CallToolRequestParams(name="get_asset", arguments={"asset_id": "PMP-003"})
    ))
    assert result.model_dump(by_alias=True)["structuredContent"]["thread"] == main_thread


def test_sync_wrapper_returning_awaitable_is_supported(monkeypatch):
    from mcp.types import CallToolRequestParams

    async def value(args):
        return {"asset_id": args.asset_id}

    callbacks = _callbacks(monkeypatch, lambda args: value(args), offload_sync=True)
    result = asyncio.run(callbacks["on_call_tool"](
        None, CallToolRequestParams(name="get_asset", arguments={"asset_id": "PMP-003"})
    ))
    assert result.model_dump(by_alias=True)["structuredContent"] == {"asset_id": "PMP-003"}


def _diagnosis_settings(**changes):
    return ServerSettings(**{
        "backend": "tables", "write_mode": "execute", "storage_table_endpoint": ENDPOINT,
        "azure_client_id": CLIENT_ID, "api_key": "synthetic-test-key",
        "allowed_hosts": ["tools.example.com"], "diagnosis_enabled": True,
        "diagnosis_project_endpoint": "https://synthetic.services.ai.azure.com/api/projects/demo",
        "diagnosis_router_deployment": "model-router",
        **changes,
    })


@pytest.mark.parametrize("changes", [
    {"backend": "sqlite"}, {"write_mode": "queue"}, {"azure_client_id": None},
    {"require_key": False}, {"api_key": None}, {"api_key": ""},
    {"allowed_hosts": ["localhost:*"]}, {"allowed_hosts": ["localhost"]},
    {"diagnosis_project_endpoint": None}, {"diagnosis_router_deployment": "gpt-5.4-mini"},
    {"diagnosis_project_endpoint": "https://user:synthetic-secret@example.com/api/projects/demo"},
])
def test_diagnosis_gate_rejects_unsafe_configurations(changes):
    with pytest.raises(ValidationError):
        _diagnosis_settings(**changes)


def test_explicit_diagnosis_flag_is_cloud_http_work_orders_only(monkeypatch, capsys):
    monkeypatch.setenv("MCP_DIAGNOSIS_ENABLED", "1")
    monkeypatch.setenv("DATA_BACKEND", "tables")
    monkeypatch.setenv("WRITE_MODE", "execute")
    monkeypatch.setenv("STORAGE_TABLE_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("AZURE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("MCP_API_KEY", "synthetic-test-key")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "tools.example.com")
    monkeypatch.setenv("AZURE_AI_PROJECT_ENDPOINT",
                       "https://synthetic.services.ai.azure.com/api/projects/demo")
    monkeypatch.setenv("ROUTER_DEPLOYMENT", "model-router")
    _, stdio, settings = parse_settings("work-orders", [])
    assert settings.diagnosis_enabled and not stdio
    for name, args in [("parts", []), ("scheduling", []), ("work-orders", ["--stdio"])]:
        with pytest.raises(SystemExit) as error:
            parse_settings(name, args)
        assert error.value.code == 2
        assert "cloud HTTP" in capsys.readouterr().err
    monkeypatch.setenv("MCP_DIAGNOSIS_ENABLED", "yes")
    with pytest.raises(SystemExit):
        parse_settings("work-orders", [])
    assert "must be 0 or 1" in capsys.readouterr().err
