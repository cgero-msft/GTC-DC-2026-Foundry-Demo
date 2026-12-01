"""A narrow authenticated REST service: point reads and insert-only commits."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

import httpx
from azure.core.exceptions import AzureError, ResourceNotFoundError
from azure.core.pipeline.policies import AsyncRedirectPolicy
from azure.data.tables.aio import TableClient
from azure.identity.aio import ManagedIdentityCredential
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from .auth import SigningKeys, TokenVerifier
from .contract import (
    PARTITION,
    ROUTES,
    WIRE_LIMIT,
    ContractError,
    build_entity,
    canonical_json,
    decode_json,
    validate_entity,
    validate_key,
    validate_request,
    validate_result,
)
from .settings import Settings

OPERATION_SECONDS = 15
MAX_OPERATIONS = 16


class Table(Protocol):
    async def get_entity(self, partition_key: str, row_key: str, **kwargs) -> object: ...

    async def create_entity(self, entity: dict[str, str], **kwargs) -> object: ...


def _unavailable() -> ContractError:
    return ContractError("ledger_unavailable", "The diagnosis ledger is unavailable.", 503)


def _unconfirmed() -> ContractError:
    return ContractError(
        "commit_unconfirmed", "The diagnosis commit was not confirmed; retry the same key.", 503
    )


def _conflict() -> ContractError:
    return ContractError(
        "idempotency_conflict", "This key was used with different diagnosis inputs.", 409
    )


class Ledger:
    def __init__(
        self,
        table: Table,
        *,
        router_deployment: str = "",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.table = table
        self.router_deployment = router_deployment
        self.clock = clock

    async def _read(self, key: str, deadline: float) -> dict | None:
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise _unavailable()
        try:
            async with asyncio.timeout(min(7, remaining)):
                entity = await self.table.get_entity(
                    partition_key=PARTITION,
                    row_key=key,
                    timeout=max(1, min(5, int(remaining))),
                )
        except ResourceNotFoundError as error:
            if getattr(error, "error_code", None) == "ResourceNotFound":
                return None
            raise _unavailable() from None
        except (AzureError, OSError, TimeoutError):
            raise _unavailable() from None
        except Exception:  # noqa: BLE001 - malformed SDK responses are not authoritative misses.
            raise _unavailable() from None
        return validate_entity(entity, key, router_deployment=self.router_deployment)

    @staticmethod
    def _compare(entity: dict, request: dict | None) -> None:
        if request is not None and canonical_json(entity["request"]) != canonical_json(request):
            raise _conflict()

    async def lookup(self, key: str, request: dict | None) -> tuple[int, dict]:
        deadline = self.clock() + OPERATION_SECONDS
        async with asyncio.timeout(OPERATION_SECONDS):
            entity = await self._read(key, deadline)
            if entity is None:
                raise ContractError("cache_miss", "No diagnosis is committed for this key.", 404)
            self._compare(entity, request)
            return 200, {"outcome": "cached", "entity": entity}

    async def commit(self, key: str, request: dict, result: dict) -> tuple[int, dict]:
        deadline = self.clock() + OPERATION_SECONDS
        try:
            async with asyncio.timeout(OPERATION_SECONDS):
                existing = await self._read(key, deadline)
                if existing is not None:
                    self._compare(existing, request)
                    return 200, {"outcome": "replayed", "entity": existing}
                candidate = build_entity(
                    key,
                    request,
                    result,
                    created_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    router_deployment=self.router_deployment,
                )
                confirmed_insert = False
                remaining = deadline - self.clock()
                if remaining <= 0:
                    raise _unconfirmed()
                try:
                    # Reserve time for primary read-back, even if a response is lost.
                    async with asyncio.timeout(min(7, max(0.01, remaining - 1))):
                        await self.table.create_entity(
                            entity=candidate, timeout=max(1, min(5, int(remaining)))
                        )
                    confirmed_insert = True
                except Exception:  # noqa: BLE001 - any failed reply requires primary reconciliation.
                    confirmed_insert = False
                try:
                    winner = await self._read(key, deadline)
                except ContractError as error:
                    if error.code == "invalid_commit":
                        raise
                    raise _unconfirmed() from None
                if winner is None:
                    raise _unconfirmed()
                self._compare(winner, request)
                if confirmed_insert and winner != validate_entity(
                    candidate, key, router_deployment=self.router_deployment
                ):
                    # A purported successful insert with different immutable data
                    # is not evidence that this candidate was durably committed.
                    return 200, {"outcome": "replayed", "entity": winner}
                return (
                    (201 if confirmed_insert else 200),
                    {"outcome": "created" if confirmed_insert else "replayed", "entity": winner},
                )
        except TimeoutError:
            raise _unconfirmed() from None


def error_response(error: ContractError) -> JSONResponse:
    body = {
        "error": {
            "code": error.code,
            "message": str(error),
            "retryable": error.status in {429, 503},
        }
    }
    if error.code == "commit_unconfirmed":
        body["outcome"] = "unknown"
    headers = {"Cache-Control": "no-store"}
    if error.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    if error.status in {429, 503}:
        headers["Retry-After"] = "1"
    return JSONResponse(body, status_code=error.status, headers=headers)


async def _body(request: Request) -> dict:
    headers = request.scope["headers"]

    def values(name: bytes) -> list[bytes]:
        return [value for key, value in headers if key.lower() == name]

    media = values(b"content-type")
    encoding = values(b"content-encoding")
    lengths = values(b"content-length")
    if (
        len(media) != 1
        or media[0].lower().replace(b" ", b"")
        not in {
            b"application/json",
            b"application/json;charset=utf-8",
        }
        or encoding
    ):
        raise ContractError("unsupported_media_type", "Uncompressed UTF-8 JSON is required.", 415)
    if len(lengths) > 1 or (lengths and (not lengths[0].isdigit() or len(lengths[0]) > 10)):
        raise ContractError("invalid_request", "The diagnosis request is invalid.")
    if lengths and int(lengths[0]) > WIRE_LIMIT:
        raise ContractError(
            "payload_too_large", "The diagnosis request exceeds its size limit.", 413
        )
    body = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(body) + len(chunk) > WIRE_LIMIT:
                    raise ContractError(
                        "payload_too_large", "The diagnosis request exceeds its size limit.", 413
                    )
                body.extend(chunk)
    except (TimeoutError, ClientDisconnect):
        raise ContractError("invalid_request", "The diagnosis request could not be read.") from None
    if lengths and int(lengths[0]) != len(body):
        raise ContractError("invalid_request", "The diagnosis request is invalid.")
    return decode_json(bytes(body))


class Service:
    def __init__(
        self,
        settings: Settings,
        ledger: Ledger,
        verifier: TokenVerifier,
        *,
        resources: tuple = (),
    ) -> None:
        self.settings = settings
        self.ledger = ledger
        self.verifier = verifier
        self.resources = resources
        self._active = 0

    async def _http(self, scope: Scope, receive: Receive, send: Send) -> None:
        admitted = False
        try:
            path = scope["path"]
            role = ROUTES.get(path, "DiagnosisCache.Read")
            await self.verifier.authorize(scope["headers"], role)
            if path not in ROUTES or scope["method"] != "POST":
                raise ContractError("forbidden", "This operation is not permitted.", 403)
            if scope.get("query_string"):
                raise ContractError("invalid_request", "The diagnosis request is invalid.")
            if self._active >= MAX_OPERATIONS:
                raise ContractError("service_busy", "The service is temporarily busy.", 429)
            self._active += 1
            admitted = True
            body = await _body(Request(scope, receive))
            expected = {"idempotency_key"}
            if path.endswith(("/lookup", "/commit")):
                expected.add("request")
            if path.endswith("/commit"):
                expected.add("result")
            if set(body) != expected:
                raise ContractError("invalid_request", "The diagnosis request is invalid.")
            key = validate_key(body["idempotency_key"])
            payload = validate_request(body["request"]) if "request" in body else None
            if path.endswith("/commit"):
                result = validate_result(
                    body["result"], router_deployment=self.settings.router_deployment
                )
                status, response = await self.ledger.commit(key, payload, result)
            else:
                status, response = await self.ledger.lookup(key, payload)
            await JSONResponse(response, status_code=status, headers={"Cache-Control": "no-store"})(
                scope, receive, send
            )
        except ContractError as error:
            await error_response(error)(scope, receive, send)
        except Exception:  # noqa: BLE001 - never disclose SDK, claims, or request evidence.
            await error_response(_unavailable())(scope, receive, send)
        finally:
            if admitted:
                self._active -= 1

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            await self._http(scope, receive, send)
        elif scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    for resource in self.resources:
                        await resource.close()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})


def create_app(
    settings: Settings | None = None,
    *,
    table: Table | None = None,
    jwks_http: httpx.AsyncClient | None = None,
) -> Service:
    """Dependency injection changes transports, never authentication requirements."""
    settings = settings or Settings.from_environment()
    resources = []
    if table is None:
        credential = ManagedIdentityCredential(client_id=settings.service_uami_client_id)
        table = TableClient(
            endpoint=settings.table_endpoint.rstrip("/"),
            table_name=settings.table_name,
            credential=credential,
            connection_timeout=2,
            read_timeout=5,
            retry_total=1,
            retry_connect=1,
            retry_read=1,
            retry_status=1,
            retry_backoff_factor=0.1,
            retry_backoff_max=0.5,
            retry_to_secondary=False,
            logging_enable=False,
            redirect_policy=AsyncRedirectPolicy(permit_redirects=False),
        )
        resources.extend((table, credential))
    if jwks_http is None:
        jwks_http = httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            transport=httpx.AsyncHTTPTransport(retries=0, trust_env=False),
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
        )
        resources.append(_HttpResource(jwks_http))
    return Service(
        settings,
        Ledger(table, router_deployment=settings.router_deployment),
        TokenVerifier(settings, SigningKeys(settings, jwks_http)),
        resources=tuple(resources),
    )


class _HttpResource:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    async def close(self) -> None:
        await self.http.aclose()


def main() -> None:
    import uvicorn

    for name in ("azure", "httpx", "httpcore", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.WARNING)
    app = create_app()
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8080,
        access_log=False,
        log_level="warning",
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
