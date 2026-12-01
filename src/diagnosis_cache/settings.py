"""Nonsecret, fail-closed service configuration; no credential fallbacks."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

SETTING_NAMES = frozenset(
    {
        "DIAGNOSIS_CACHE_TENANT_ID",
        "DIAGNOSIS_CACHE_API_CLIENT_ID",
        "DIAGNOSIS_CACHE_ALLOWED_PRINCIPAL_ID",
        "DIAGNOSIS_CACHE_ALLOWED_CALLER_CLIENT_ID",
        "SERVICEUAMI_CLIENT_ID",
        "STORAGE_TABLE_ENDPOINT",
        "STORAGE_TABLE_NAME",
        "ROUTER_DEPLOYMENT",
    }
)
_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class ConfigurationError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Diagnosis persistence configuration is unresolved or invalid.")


@dataclass(frozen=True)
class Settings:
    tenant_id: str
    api_client_id: str
    allowed_principal_id: str
    allowed_caller_client_id: str
    service_uami_client_id: str
    table_endpoint: str
    table_name: str
    router_deployment: str = ""

    def __post_init__(self) -> None:
        for value in (
            self.tenant_id,
            self.api_client_id,
            self.allowed_principal_id,
            self.allowed_caller_client_id,
            self.service_uami_client_id,
        ):
            if (
                not isinstance(value, str)
                or not _GUID.fullmatch(value)
                or int(value.replace("-", ""), 16) == 0
            ):
                raise ConfigurationError()
        if (
            not isinstance(self.table_endpoint, str)
            or re.fullmatch(
                r"https://[a-z0-9]{3,24}\.table\.core\.windows\.net/?", self.table_endpoint
            )
            is None
            or self.table_name != "idempotency"
            or len({self.api_client_id, self.allowed_caller_client_id, self.service_uami_client_id})
            != 3
            or not isinstance(self.router_deployment, str)
            or len(self.router_deployment) > 256
            or any(ord(c) < 32 for c in self.router_deployment)
        ):
            raise ConfigurationError()

    @property
    def issuer(self) -> str:
        return f"https://login.microsoftonline.com/{self.tenant_id}/v2.0"

    @property
    def jwks_url(self) -> str:
        return f"https://login.microsoftonline.com/{self.tenant_id}/discovery/v2.0/keys"

    @classmethod
    def from_mapping(cls, values: Mapping[str, str]) -> Settings:
        if set(values) - SETTING_NAMES:
            raise ConfigurationError()
        try:
            return cls(
                tenant_id=values["DIAGNOSIS_CACHE_TENANT_ID"],
                api_client_id=values["DIAGNOSIS_CACHE_API_CLIENT_ID"],
                allowed_principal_id=values["DIAGNOSIS_CACHE_ALLOWED_PRINCIPAL_ID"],
                allowed_caller_client_id=values["DIAGNOSIS_CACHE_ALLOWED_CALLER_CLIENT_ID"],
                service_uami_client_id=values["SERVICEUAMI_CLIENT_ID"],
                table_endpoint=values["STORAGE_TABLE_ENDPOINT"],
                table_name=values["STORAGE_TABLE_NAME"],
                router_deployment=values.get("ROUTER_DEPLOYMENT", ""),
            )
        except (KeyError, TypeError):
            raise ConfigurationError() from None

    @classmethod
    def from_environment(cls) -> Settings:
        for key in os.environ:
            if key.startswith(("DIAGNOSIS_CACHE_", "SERVICEUAMI_", "STORAGE_TABLE_")) and (
                key not in SETTING_NAMES
            ):
                raise ConfigurationError()
        return cls.from_mapping(
            {key: os.environ[key] for key in SETTING_NAMES if key in os.environ}
        )
