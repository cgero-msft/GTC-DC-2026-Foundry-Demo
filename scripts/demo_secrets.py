"""One attendee-owned MCP key in Key Vault; never in files, logs, or CLI arguments.

Run only one initial creator per environment. Key Vault Set Secret is not an
atomic create-if-absent API: an uncertain PUT must be inspected, never retried.
https://learn.microsoft.com/rest/api/keyvault/secrets/set-secret/set-secret
"""

from __future__ import annotations

import re
import secrets

from scripts import azure_platform as platform

API_VERSION = "7.4"
SECRET_NAME = "mcp-api-key"


def _vault(values: dict[str, str]) -> str:
    group = (
        f"/subscriptions/{values['AZURE_SUBSCRIPTION_ID']}"
        f"/resourceGroups/{values.get('AZURE_RESOURCE_GROUP', '')}"
    )
    identifier = values.get("AZURE_KEY_VAULT_ID", "")
    prefix = group + "/providers/Microsoft.KeyVault/vaults/"
    if not identifier.casefold().startswith(prefix.casefold()):
        raise platform.PlatformError("Key Vault is outside the selected subscription/resource group")
    name = identifier[len(prefix):]
    endpoint = values.get("AZURE_KEY_VAULT_ENDPOINT", "")
    if (
        not re.fullmatch(r"[a-z][a-z0-9-]{1,22}[a-z0-9]", name)
        or "--" in name
        or endpoint not in {f"https://{name}.vault.azure.net", f"https://{name}.vault.azure.net/"}
    ):
        raise platform.PlatformError("Key Vault endpoint does not match the exact bound vault")
    return endpoint.rstrip("/")


def _value(response) -> str:
    try:
        body = response.json()
        value = body.get("value") if isinstance(body, dict) else None
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", value):
            raise ValueError
    except (ValueError, TypeError):
        raise platform.PlatformError("Key Vault returned an invalid MCP key; response withheld") from None
    return value


def get_mcp_key(environment: str, create: bool = False) -> str:
    """Read the existing key; create once only from an explicitly applied operation."""
    import httpx
    from azure.core.exceptions import ClientAuthenticationError
    from azure.identity import AzureCliCredential

    if type(create) is not bool:
        raise platform.PlatformError("Secret creation must be an explicit boolean")
    values = platform.load_environment(environment)
    url = _vault(values) + f"/secrets/{SECRET_NAME}"
    credential = AzureCliCredential(
        subscription=values["AZURE_SUBSCRIPTION_ID"], process_timeout=30,
    )
    try:
        token = credential.get_token("https://vault.azure.net/.default").token
        headers = {"Authorization": "Bearer " + token}
        with httpx.Client(timeout=30, follow_redirects=False) as client:
            response = client.get(url, params={"api-version": API_VERSION}, headers=headers)
            if response.status_code == 200:
                return _value(response)
            if response.status_code != 404:
                raise platform.PlatformError(
                    f"Key Vault read failed (HTTP {response.status_code}); response withheld"
                )
            if not create:
                raise platform.PlatformError("MCP key is absent; only tools --apply may create it")
            value = secrets.token_urlsafe(32)
            response = client.put(
                url, params={"api-version": API_VERSION}, headers=headers,
                json={"value": value, "contentType": "application/x-contoso-mcp-key"},
            )
            if response.status_code != 200:
                raise platform.PlatformError(
                    "Key Vault creation is unconfirmed; inspect it before any retry; response withheld"
                )
            if _value(response) != value:
                raise platform.PlatformError("Key Vault creation returned a different key; no retry")
            return value
    except ClientAuthenticationError:
        raise platform.PlatformError("Azure CLI credential failed; sign in manually") from None
    except httpx.HTTPError:
        raise platform.PlatformError(
            "Key Vault request failed; inspect existing secret before retrying; diagnostics withheld"
        ) from None
    finally:
        credential.close()
