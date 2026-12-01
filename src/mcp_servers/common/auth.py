"""API-key authentication before the Streamable HTTP protocol handler."""

import hmac

from starlette.types import ASGIApp, Receive, Scope, Send


class APIKeyAuth:
    def __init__(self, app: ASGIApp, key: str) -> None:
        if not key:
            raise ValueError("MCP_REQUIRE_KEY=1 requires MCP_API_KEY for HTTP serving")
        self.app = app
        self._key = key.encode("utf-8")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            keys = [
                value for name, value in scope.get("headers", []) if name.lower() == b"x-api-key"
            ]
            if len(keys) != 1 or not hmac.compare_digest(keys[0], self._key):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [(b"content-type", b"application/json")],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": b'{"error":{"code":"unauthorized","message":"Valid x-api-key required"}}',
                    }
                )
                return
        await self.app(scope, receive, send)
