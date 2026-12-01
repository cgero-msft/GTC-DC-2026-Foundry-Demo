"""Verify Entra bearer signatures independently of the ACA EasyAuth boundary."""

from __future__ import annotations

import asyncio
import base64
import re
import time
from collections.abc import Callable

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jwt.algorithms import RSAAlgorithm

from .contract import ContractError, decode_json
from .settings import Settings

_KID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_B64 = re.compile(r"[A-Za-z0-9_-]+")
JWKS_LIMIT = 131072
JWKS_TTL_SECONDS = 3600
JWKS_REFRESH_SECONDS = 30


class AuthenticationError(ContractError):
    def __init__(self, status: int = 401) -> None:
        code, message = {
            401: ("unauthorized", "A valid service bearer token is required."),
            403: ("forbidden", "The caller is not authorized for this operation."),
            503: (
                "authentication_unavailable",
                "Service authentication is temporarily unavailable.",
            ),
        }[status]
        super().__init__(code, message, status)


def _b64(value: object, max_bytes: int) -> bytes:
    if not isinstance(value, str) or not _B64.fullmatch(value) or len(value) > max_bytes * 2:
        raise ValueError("Invalid base64url")
    decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if len(decoded) > max_bytes or base64.urlsafe_b64encode(decoded).rstrip(b"=").decode() != value:
        raise ValueError("Invalid base64url")
    return decoded


class SigningKeys:
    """One fixed tenant endpoint, bounded refresh, and no stale-key fallback."""

    def __init__(
        self,
        settings: Settings,
        http: httpx.AsyncClient,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.http = http
        self.clock = clock
        self._keys: dict[str, RSAPublicKey] = {}
        self._expires = 0.0
        self._attempted = float("-inf")
        self._failed = False
        self._lock = asyncio.Lock()

    def _parse(self, body: bytes) -> dict[str, RSAPublicKey]:
        document = decode_json(body, max_bytes=JWKS_LIMIT)
        if (
            set(document) != {"keys"}
            or not isinstance(document["keys"], list)
            or not (1 <= len(document["keys"]) <= 64)
        ):
            raise ValueError("Invalid keys document")
        keys = {}
        for entry in document["keys"]:
            if not isinstance(entry, dict):
                raise TypeError("Invalid signing key")
            kid = entry.get("kid")
            if (
                not isinstance(kid, str)
                or not _KID.fullmatch(kid)
                or kid in keys
                or entry.get("kty") != "RSA"
                or entry.get("use") != "sig"
                or entry.get("alg", "RS256") != "RS256"
                or entry.get("key_ops", ["verify"]) != ["verify"]
                or entry.get("issuer")
                not in {
                    self.settings.issuer,
                    "https://login.microsoftonline.com/{tenantid}/v2.0",
                }
                or set(entry) & {"d", "p", "q", "dp", "dq", "qi", "jku", "x5u"}
            ):
                raise ValueError("Invalid signing key")
            modulus = int.from_bytes(_b64(entry.get("n"), 512))
            exponent = int.from_bytes(_b64(entry.get("e"), 8))
            if not 2048 <= modulus.bit_length() <= 4096 or exponent != 65537:
                raise ValueError("Invalid RSA parameters")
            key = RSAAlgorithm.from_jwk(entry)
            if not isinstance(key, RSAPublicKey):
                raise TypeError("Invalid signing key")
            keys[kid] = key
        return keys

    async def _refresh(self) -> None:
        async with asyncio.timeout(3):
            async with self.http.stream(
                "GET",
                self.settings.jwks_url,
                headers={"Accept": "application/json", "Accept-Encoding": "identity"},
                follow_redirects=False,
                timeout=httpx.Timeout(2, connect=2),
            ) as response:
                if (
                    response.status_code != 200
                    or str(response.url) != self.settings.jwks_url
                    or response.headers.get("content-encoding", "identity").lower() != "identity"
                ):
                    raise ValueError("Signing keys unavailable")
                body = bytearray()
                async for chunk in response.aiter_raw():
                    if len(body) + len(chunk) > JWKS_LIMIT:
                        raise ValueError("Signing keys too large")
                    body.extend(chunk)
                keys = self._parse(bytes(body))
        self._keys = keys
        self._expires = self.clock() + JWKS_TTL_SECONDS
        self._failed = False

    async def get(self, kid: str) -> RSAPublicKey:
        async with self._lock:
            now = self.clock()
            if now < self._expires and kid in self._keys:
                return self._keys[kid]
            if now - self._attempted >= JWKS_REFRESH_SECONDS:
                self._attempted = now
                try:
                    await self._refresh()
                except (
                    httpx.HTTPError,
                    OSError,
                    TimeoutError,
                    ValueError,
                    TypeError,
                    ContractError,
                ):
                    self._failed = True
                    raise AuthenticationError(503) from None
            if self.clock() >= self._expires or self._failed:
                raise AuthenticationError(503)
            if kid not in self._keys:
                raise AuthenticationError()
            return self._keys[kid]


class TokenVerifier:
    def __init__(self, settings: Settings, keys: SigningKeys) -> None:
        self.settings = settings
        self.keys = keys

    async def authorize(self, headers: list[tuple[bytes, bytes]], role: str) -> None:
        authorization = [value for name, value in headers if name.lower() == b"authorization"]
        if len(authorization) != 1 or len(authorization[0]) > 32768:
            raise AuthenticationError()
        try:
            raw = authorization[0].decode("ascii")
            if not re.fullmatch(r"(?i:Bearer) [A-Za-z0-9_.-]+", raw):
                raise ValueError("Invalid authorization header")
            token = raw.split(" ", 1)[1]
            parts = token.split(".")
            if len(parts) != 3:
                raise ValueError("Invalid token")
            header = decode_json(_b64(parts[0], 4096), max_bytes=4096)
            claims = decode_json(_b64(parts[1], 24576), max_bytes=24576)
            _b64(parts[2], 512)
            if (
                set(header) - {"alg", "typ", "kid", "x5t"}
                or header.get("alg") != "RS256"
                or header.get("typ") != "JWT"
                or not isinstance(header.get("kid"), str)
                or not _KID.fullmatch(header["kid"])
            ):
                raise ValueError("Invalid token header")
            for field in ("exp", "nbf", "iat"):
                if type(claims.get(field)) is not int:
                    raise ValueError("Invalid token time")
        except (ValueError, TypeError, UnicodeError, ContractError):
            raise AuthenticationError() from None
        key = await self.keys.get(header["kid"])
        try:
            verified = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.settings.api_client_id,
                issuer=self.settings.issuer,
                leeway=0,
                options={
                    "require": ["exp", "nbf", "iat", "iss", "aud", "tid", "oid", "azp", "ver"],
                    "strict_aud": True,
                    "enforce_minimum_key_length": True,
                },
            )
            if verified != claims or verified.get("ver") != "2.0":
                raise jwt.InvalidTokenError()
        except (jwt.InvalidTokenError, ValueError, TypeError):
            raise AuthenticationError() from None
        if (
            claims["tid"] != self.settings.tenant_id
            or claims["oid"] != self.settings.allowed_principal_id
            or claims["azp"] != self.settings.allowed_caller_client_id
            or ("appid" in claims and claims["appid"] != self.settings.allowed_caller_client_id)
            or "scp" in claims
            or claims.get("idtyp", "app") != "app"
            or not isinstance(claims.get("roles"), list)
            or not all(isinstance(item, str) for item in claims["roles"])
            or role not in claims["roles"]
        ):
            raise AuthenticationError(403)
