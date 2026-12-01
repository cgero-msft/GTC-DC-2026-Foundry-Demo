"""MCP 2.3 callbacks shared by the three field-service tool servers."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import os
import re
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit
from uuid import UUID

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations
from pydantic import (
    BaseModel,
    ConfigDict,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .auth import APIKeyAuth
from .models import ToolError
from .store import SqliteStore, Store, TableStore, TableStoreError

if TYPE_CHECKING:
    from diagnosis_cache.contract import DiagnosisOperationReceipt

    from .cloud_writes import AzureWriteStore
    from .idempotency import WriteStore

LOGGER = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[3]
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _cloud_errors() -> tuple[type[Exception], ...]:
    try:
        from azure.core.exceptions import AzureError
    except ImportError:
        return (TableStoreError,)
    return (TableStoreError, AzureError)


class ServerSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backend: Literal["sqlite", "tables"] = "sqlite"
    write_mode: Literal["execute", "queue"] = "queue"
    data: Path = PROJECT_ROOT / "data" / "cache"
    outbox: Path = PROJECT_ROOT / "data" / "cache" / "outbox"
    demo_date: date = date(2026, 11, 18)
    scheduler: Literal["ortools", "cuopt"] = "ortools"
    require_key: bool = True
    api_key: SecretStr | None = None
    storage_table_endpoint: str | None = None
    azure_client_id: str | None = None
    diagnosis_enabled: bool = False
    diagnosis_project_endpoint: str | None = None
    diagnosis_router_deployment: str | None = None
    host: str = "127.0.0.1"
    port: int = 8080
    allowed_hosts: list[str] = [
        "127.0.0.1",
        "127.0.0.1:*",
        "localhost",
        "localhost:*",
        "[::1]",
        "[::1]:*",
    ]

    @field_validator("storage_table_endpoint")
    @classmethod
    def validate_table_endpoint(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(
            r"https://[a-z0-9]{3,24}\.table\.core\.windows\.net/?", value
        ):
            raise ValueError("STORAGE_TABLE_ENDPOINT must be a keyless HTTPS Azure Table endpoint")
        return value.rstrip("/") if value is not None else None

    @field_validator("azure_client_id")
    @classmethod
    def validate_client_id(cls, value: str | None) -> str | None:
        if value is not None:
            return str(UUID(value))
        return None

    @field_validator("allowed_hosts")
    @classmethod
    def validate_allowed_hosts(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("MCP_ALLOWED_HOSTS must not be empty")
        for value in values:
            if value in {"127.0.0.1:*", "localhost:*", "[::1]:*"}:
                continue
            parsed = urlsplit("//" + value)
            if (
                not value
                or any(char.isspace() for char in value)
                or any(char in value for char in "*\\/?#@")
                or not parsed.hostname
                or parsed.path
                or (parsed.port is not None and not 1 <= parsed.port <= 65535)
                or (
                    parsed.hostname != "::1"
                    and not re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*", parsed.hostname)
                )
            ):
                raise ValueError(
                    "MCP_ALLOWED_HOSTS requires exact hosts (only loopback ports may vary)"
                )
        return values

    @model_validator(mode="after")
    def validate_cloud_backend(self):
        if self.backend == "tables":
            if self.write_mode != "execute":
                raise ValueError("Cloud queue mode is unsupported; use WRITE_MODE=execute")
            if self.storage_table_endpoint is None:
                raise ValueError("DATA_BACKEND=tables requires STORAGE_TABLE_ENDPOINT")
        if self.diagnosis_enabled:
            if self.backend != "tables" or self.write_mode != "execute":
                raise ValueError("MCP_DIAGNOSIS_ENABLED requires tables/execute")
            if not self.require_key or self.api_key is None or not self.api_key.get_secret_value().strip():
                raise ValueError("MCP_DIAGNOSIS_ENABLED requires MCP_REQUIRE_KEY=1 and MCP_API_KEY")
            if self.azure_client_id is None:
                raise ValueError("MCP_DIAGNOSIS_ENABLED requires explicit service AZURE_CLIENT_ID")
            if any("*" in host or urlsplit("//" + host).hostname in LOOPBACK
                   for host in self.allowed_hosts):
                raise ValueError("MCP_DIAGNOSIS_ENABLED requires exact external MCP_ALLOWED_HOSTS")
            endpoint = self.diagnosis_project_endpoint or ""
            parsed = urlsplit(endpoint)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or not re.fullmatch(r"[a-z0-9-]+\.services\.ai\.azure\.com", parsed.hostname)
                or not re.fullmatch(r"/api/projects/[a-zA-Z0-9_-]+/?", parsed.path)
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.port not in {None, 443}
            ):
                raise ValueError("MCP_DIAGNOSIS_ENABLED requires a keyless Foundry project endpoint")
            if self.diagnosis_router_deployment != "model-router":
                raise ValueError("MCP_DIAGNOSIS_ENABLED requires the existing model-router")
        return self

    @property
    def database_path(self) -> Path:
        return self.data if self.data.suffix == ".db" else self.data / "field.db"


@dataclass(frozen=True)
class ServerContext:
    store: Store
    writes: WriteStore | AzureWriteStore
    settings: ServerSettings


@dataclass(frozen=True)
class ToolSpec[Args: BaseModel]:
    name: str
    description: str
    model: type[Args]
    handler: Callable[[Args], dict[str, object] | Awaitable[dict[str, object]]]
    write: bool = False
    idempotent: bool = True
    open_world: bool = False


def _result(
    value: dict[str, object], *, error: bool = False,
    diagnosis_operation: DiagnosisOperationReceipt | None = None,
) -> CallToolResult:
    receipt = (
        diagnosis_operation if diagnosis_operation is not None
        else getattr(value, "diagnosis_operation", None)
    )
    metadata = None
    if receipt is not None:
        from diagnosis_cache.contract import (
            DIAGNOSIS_OPERATION_META,
            ContractError,
            DiagnosisOperationReceipt,
            operation_record,
        )

        if type(receipt) is DiagnosisOperationReceipt:
            try:
                metadata = {DIAGNOSIS_OPERATION_META: operation_record(receipt)}
            except (AttributeError, ContractError, TypeError, ValueError):
                pass
    return CallToolResult(
        content=[TextContent(text=json.dumps(value, ensure_ascii=False, allow_nan=False))],
        structuredContent=value,
        isError=error,
        _meta=metadata,
    )


def build_server(
    name: str, tools: Sequence[ToolSpec], *, offload_sync: bool = False,
    local_diagnostics: bool = False,
) -> Server:
    registry = {tool.name: tool for tool in tools}
    if len(registry) != len(tools):
        raise ValueError("Duplicate MCP tool definitions")

    def failure(code, message, *, stage, cause_type, reason=None, diagnosis_operation=None):
        value = {"error": {"code": code, "message": message}}
        if local_diagnostics:
            value["error"]["diagnostic"] = {
                "stage": stage,
                "cause_type": cause_type,
                "reason": "unknown_job" if reason == "unknown_job" else "unavailable",
            }
        return _result(value, error=True, diagnosis_operation=diagnosis_operation)

    async def list_tools(_context, _params):
        return ListToolsResult(
            tools=[
                Tool(
                    name=spec.name,
                    description=spec.description,
                    inputSchema=spec.model.model_json_schema(),
                    annotations=ToolAnnotations(
                        readOnlyHint=not spec.write,
                        destructiveHint=False,
                        idempotentHint=spec.idempotent,
                        openWorldHint=spec.open_world,
                    ),
                )
                for spec in registry.values()
            ]
        )

    async def call_tool(_context, params):
        spec = registry.get(params.name)
        if spec is None:
            return failure(
                "unknown_tool", "No such tool on this server",
                stage="tool_lookup", cause_type="unavailable",
            )
        try:
            arguments = spec.model.model_validate(params.arguments or {})
            if offload_sync and not inspect.iscoroutinefunction(spec.handler):
                value = await asyncio.to_thread(spec.handler, arguments)
            else:
                value = spec.handler(arguments)
            if inspect.isawaitable(value):
                value = await value
        except ValidationError as error:
            fields = ", ".join(
                ".".join(str(item) for item in detail["loc"])
                for detail in error.errors(include_input=False)
            )
            return failure(
                "invalid_arguments", f"Invalid fields: {fields}",
                stage="argument_validation", cause_type="ValidationError",
            )
        except ToolError as error:
            return failure(
                error.code, error.message, stage="tool_handler", cause_type="ToolError",
                reason=error.reason,
                diagnosis_operation=getattr(error, "diagnosis_operation", None),
            )
        except (sqlite3.Error, OSError) as error:
            LOGGER.error("Tool %s storage failure: %s", spec.name, type(error).__name__)
            return failure(
                "storage_error", "Local storage operation failed",
                stage="storage", cause_type="storage_error",
            )
        except _cloud_errors() as error:
            LOGGER.error("Tool %s cloud storage failure: %s", spec.name, type(error).__name__)
            return failure(
                "storage_error", "Cloud storage operation failed",
                stage="storage", cause_type="storage_error",
            )
        return _result(value)

    return Server(name, version="0.1.0", on_list_tools=list_tools, on_call_tool=call_tool)


def build_http_app(
    server: Server,
    settings: ServerSettings,
    *,
    service_lifespan: Callable[[ServerSettings], AbstractAsyncContextManager] | None = None,
    service_diagnostics: Callable[[ServerSettings], Awaitable[dict[str, object]]] | None = None,
) -> ASGIApp:
    manager = StreamableHTTPSessionManager(
        server,
        json_response=True,
        stateless=True,
        security_settings=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=settings.allowed_hosts,
            allowed_origins=[
                "http://127.0.0.1",
                "http://127.0.0.1:*",
                "http://localhost",
                "http://localhost:*",
                "http://[::1]",
                "http://[::1]:*",
            ],
        ),
    )

    class Endpoint:
        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if not settings.diagnosis_enabled:
                await manager.handle_request(scope, receive, send)
                return
            from opentelemetry import trace
            from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

            # Only the authenticated, exact-host HTTP boundary trusts W3C IDs.
            # Never extract baggage, identity, authorization or forwarded headers.
            hosts = [v.decode("ascii", errors="replace") for k, v in scope["headers"] if k == b"host"]
            carrier = {}
            if len(hosts) == 1 and hosts[0] in settings.allowed_hosts:
                parents = [v for k, v in scope["headers"] if k == b"traceparent"]
                if len(parents) == 1 and re.fullmatch(
                    rb"00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}", parents[0]
                ):
                    carrier["traceparent"] = parents[0].decode("ascii")
                    # Vendor tracestate is deliberately not trusted across this boundary.
            with trace.get_tracer(__name__).start_as_current_span(
                "mcp.request",
                context=TraceContextTextMapPropagator().extract(carrier),
                kind=trace.SpanKind.SERVER,
                attributes={
                    "service.name": "contoso-work-orders",
                    "identity.type": "service-managed-identity",
                    "azure.client_id": settings.azure_client_id,
                },
                record_exception=False,
                set_status_on_exception=False,
            ):
                await manager.handle_request(scope, receive, send)

    @asynccontextmanager
    async def lifespan(_app):
        async with AsyncExitStack() as stack:
            if service_lifespan is not None:
                await stack.enter_async_context(service_lifespan(settings))
            async with manager.run():
                yield

    routes = [Route("/mcp", Endpoint(), methods=["GET", "POST", "DELETE"])]
    if (
        service_diagnostics is not None
        and settings.diagnosis_enabled
        and server.name == "work-orders"
    ):
        security = TransportSecurityMiddleware(TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=settings.allowed_hosts,
            allowed_origins=[],
        ))

        async def diagnostics(request):
            hosts = request.headers.getlist("host")
            if len(hosts) != 1 or hosts[0] not in settings.allowed_hosts:
                return Response("Invalid Host header", status_code=421)
            rejected = await security.validate_request(request)
            if rejected is not None:
                return rejected
            envelope = await service_diagnostics(settings)
            return JSONResponse(
                envelope, status_code=200 if envelope["status"] == "available" else 503,
                headers={"Cache-Control": "no-store"},
            )

        routes.append(Route("/diagnostics", diagnostics, methods=["GET"]))
    app = Starlette(routes=routes, lifespan=lifespan)
    if settings.require_key:
        key = settings.api_key.get_secret_value() if settings.api_key is not None else ""
        return APIKeyAuth(app, key)
    if settings.host not in LOOPBACK:
        raise ValueError("Unauthenticated HTTP serving is restricted to loopback")
    return app


def parse_settings(name: str, argv: Sequence[str] | None = None):
    parser = argparse.ArgumentParser(description=f"Contoso {name} MCP server", allow_abbrev=False)
    parser.add_argument(
        "--stdio", action="store_true", help="Serve only over standard input/output"
    )
    parser.add_argument(
        "--backend", choices=["sqlite", "tables"], default=os.getenv("DATA_BACKEND", "sqlite")
    )
    parser.add_argument(
        "--write-mode", choices=["execute", "queue"], default=os.getenv("WRITE_MODE", "queue")
    )
    parser.add_argument(
        "--data",
        type=Path,
        default=os.getenv("LOCAL_DATA_DIR", str(PROJECT_ROOT / "data" / "cache")),
    )
    parser.add_argument(
        "--outbox",
        type=Path,
        default=os.getenv("OUTBOX_DIR", str(PROJECT_ROOT / "data" / "cache" / "outbox")),
    )
    parser.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=os.getenv("PORT", "8080"))
    args = parser.parse_args(argv)
    required = os.getenv("MCP_REQUIRE_KEY", "1")
    if required not in {"0", "1"}:
        parser.error("MCP_REQUIRE_KEY must be 0 or 1")
    diagnosis = os.getenv("MCP_DIAGNOSIS_ENABLED", "0")
    if diagnosis not in {"0", "1"}:
        parser.error("MCP_DIAGNOSIS_ENABLED must be 0 or 1")
    if diagnosis == "1" and (name != "work-orders" or args.stdio):
        parser.error("MCP diagnosis is supported only by the work-orders cloud HTTP service")
    if args.backend == "tables" and args.write_mode == "queue":
        parser.error("Cloud queue mode is unsupported; use WRITE_MODE=execute")
    if args.backend == "tables" and not os.getenv("STORAGE_TABLE_ENDPOINT"):
        parser.error("DATA_BACKEND=tables requires STORAGE_TABLE_ENDPOINT")
    try:
        settings = ServerSettings(
            backend=args.backend,
            write_mode=args.write_mode,
            data=args.data,
            outbox=args.outbox,
            host=args.host,
            port=args.port,
            demo_date=os.getenv("DEMO_DATE", "2026-11-18"),
            scheduler=os.getenv("SCHEDULER", "ortools"),
            require_key=required == "1",
            api_key=os.getenv("MCP_API_KEY"),
            storage_table_endpoint=(
                os.getenv("STORAGE_TABLE_ENDPOINT") if args.backend == "tables" else None
            ),
            azure_client_id=os.getenv("AZURE_CLIENT_ID") if args.backend == "tables" else None,
            diagnosis_enabled=diagnosis == "1",
            diagnosis_project_endpoint=(
                os.getenv("AZURE_AI_PROJECT_ENDPOINT") if diagnosis == "1" else None
            ),
            diagnosis_router_deployment=(
                os.getenv("ROUTER_DEPLOYMENT") if diagnosis == "1" else None
            ),
            allowed_hosts=os.getenv(
                "MCP_ALLOWED_HOSTS", "127.0.0.1,127.0.0.1:*,localhost,localhost:*,[::1],[::1]:*"
            ).split(","),
        )
    except ValidationError:
        parser.error(
            "Invalid server configuration; check paths, date, scheduler, backend, "
            "STORAGE_TABLE_ENDPOINT, AZURE_CLIENT_ID, and MCP_ALLOWED_HOSTS"
            "; MCP_DIAGNOSIS_ENABLED additionally requires tables/execute, an API key, "
            "an exact external host, service identity, AZURE_AI_PROJECT_ENDPOINT and model-router"
        )
    if not 1 <= settings.port <= 65535:
        parser.error("PORT must be between 1 and 65535")
    return parser, args.stdio, settings


def _credential(settings: ServerSettings, *, stdio: bool):
    try:
        from azure.identity import DefaultAzureCredential, ManagedIdentityCredential
    except ImportError:
        raise TableStoreError("Azure identity dependencies are unavailable") from None
    if settings.azure_client_id is not None:
        return ManagedIdentityCredential(client_id=settings.azure_client_id)
    if not stdio and settings.host not in LOOPBACK:
        raise ValueError("External cloud serving requires AZURE_CLIENT_ID")
    # Development uses only the current user's existing Azure CLI session.
    # No environment, managed-identity, other account cache, or interactive fallback.
    return DefaultAzureCredential(
        exclude_environment_credential=True,
        exclude_workload_identity_credential=True,
        exclude_managed_identity_credential=True,
        exclude_shared_token_cache_credential=True,
        exclude_visual_studio_code_credential=True,
        exclude_interactive_browser_credential=True,
        exclude_broker_credential=True,
        exclude_powershell_credential=True,
        exclude_developer_cli_credential=True,
        exclude_cli_credential=False,
        process_timeout=5,
    )


def run_server(
    name: str,
    create_tools: Callable[[ServerContext], Sequence[ToolSpec]],
    argv: Sequence[str] | None = None,
    *,
    service_lifespan: Callable[[ServerSettings], AbstractAsyncContextManager] | None = None,
    service_diagnostics: Callable[[ServerSettings], Awaitable[dict[str, object]]] | None = None,
) -> int:
    from .idempotency import WriteStore

    parser, stdio, settings = parse_settings(name, argv)
    logging.basicConfig(level=logging.INFO)
    cloud_errors = _cloud_errors() if settings.backend == "tables" else (TableStoreError,)
    try:
        with ExitStack() as stack:
            if settings.backend == "tables":
                from .cloud_writes import AzureWriteStore

                credential = _credential(settings, stdio=stdio)
                stack.callback(credential.close)
                store = stack.enter_context(
                    TableStore(
                        settings.storage_table_endpoint,
                        credential=credential,
                        timeout_seconds=10,
                    )
                )
                writes = stack.enter_context(
                    AzureWriteStore(settings.storage_table_endpoint, credential=credential)
                )
            else:
                store = stack.enter_context(SqliteStore(settings.database_path))
                writes = WriteStore(settings.outbox / "outbox.db")
            context = ServerContext(store, writes, settings)
            server = build_server(
                name, create_tools(context), offload_sync=settings.backend == "tables",
                local_diagnostics=(
                    stdio and settings.backend == "sqlite" and settings.write_mode == "queue"
                ),
            )
            if stdio:

                async def serve():
                    async with stdio_server() as (read, write):
                        await server.run(read, write, server.create_initialization_options())

                asyncio.run(serve())
            else:
                import uvicorn

                options = {}
                if service_lifespan is not None:
                    options["service_lifespan"] = service_lifespan
                if service_diagnostics is not None:
                    options["service_diagnostics"] = service_diagnostics
                app = build_http_app(server, settings, **options)
                uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")
    except cloud_errors as error:
        LOGGER.error("Cloud server startup or storage operation failed: %s", type(error).__name__)
        parser.exit(2, f"{name}: cloud startup or storage failure\n")
    except (OSError, sqlite3.Error, ValueError, ToolError) as error:
        LOGGER.error("Server startup or storage operation failed: %s", type(error).__name__)
        if settings.backend == "tables":
            parser.exit(2, f"{name}: cloud startup or storage failure\n")
        parser.exit(2, f"{name}: startup or storage failure: {error}\n")
    return 0
