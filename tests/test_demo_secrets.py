"""All Key Vault HTTP and credential calls are injected; no secret persistence."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from scripts import azure_platform as platform
from scripts import demo_secrets as secrets

KEY = "test-only-key-" + "x" * 32
SUBSCRIPTION = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def vault(monkeypatch):
    values = {"AZURE_SUBSCRIPTION_ID": SUBSCRIPTION, "AZURE_RESOURCE_GROUP": "rg-attendee",
              "AZURE_KEY_VAULT_ID": f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg-attendee/providers/Microsoft.KeyVault/vaults/kv-attendee",
              "AZURE_KEY_VAULT_ENDPOINT": "https://kv-attendee.vault.azure.net/"}
    monkeypatch.setattr(platform, "load_environment", lambda name: values)
    monkeypatch.setattr(platform, "run_cli", lambda *a, **k: pytest.fail("Secret must never enter CLI arguments"))
    monkeypatch.setattr(Path, "write_text", lambda *a, **k: pytest.fail("Secret file write"))
    monkeypatch.setattr(Path, "write_bytes", lambda *a, **k: pytest.fail("Secret file write"))
    state = {"gets": [], "puts": [], "scopes": [], "closed": False, "status": 200}

    class Credential:
        def __init__(self, **kwargs):
            assert kwargs["subscription"] == SUBSCRIPTION

        def get_token(self, scope):
            state["scopes"].append(scope)
            return type("Token", (), {"token": "test-credential-not-for-output"})()

        def close(self):
            state["closed"] = True

    class Client:
        def __init__(self, **kwargs):
            assert kwargs == {"timeout": 30, "follow_redirects": False}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, **kwargs):
            state["gets"].append((url, kwargs))
            return httpx.Response(state["status"], json={"value": KEY})

        def put(self, url, **kwargs):
            state["puts"].append((url, kwargs))
            if state.get("timeout"):
                raise httpx.ReadTimeout("sensitive-provider-body " + KEY)
            return httpx.Response(200, json={"value": kwargs["json"]["value"]})

    import azure.identity

    monkeypatch.setattr(azure.identity, "AzureCliCredential", Credential)
    monkeypatch.setattr(httpx, "Client", Client)
    return values, state


def test_existing_key_stays_in_ram_and_is_never_rotated(vault, capsys):
    _, state = vault
    assert secrets.get_mcp_key("attendee", create=True) == KEY
    assert state["puts"] == []
    assert state["scopes"] == ["https://vault.azure.net/.default"]
    assert state["closed"] is True
    assert capsys.readouterr().out == ""


def test_missing_key_requires_explicit_creation(vault):
    _, state = vault
    state["status"] = 404
    with pytest.raises(platform.PlatformError, match="only tools --apply"):
        secrets.get_mcp_key("attendee")
    assert state["puts"] == []


def test_explicit_creation_uses_only_https_body_never_argv_or_files(vault, monkeypatch, capsys):
    _, state = vault
    state["status"] = 404
    monkeypatch.setattr(secrets.secrets, "token_urlsafe", lambda size: KEY)
    assert secrets.get_mcp_key("attendee", create=True) == KEY
    [(url, request)] = state["puts"]
    assert url == "https://kv-attendee.vault.azure.net/secrets/mcp-api-key"
    assert KEY not in url and KEY not in repr(request["params"]) and KEY not in repr(request["headers"])
    assert request["json"]["value"] == KEY
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("endpoint", ["http://kv-attendee.vault.azure.net/", "https://other.vault.azure.net/",
    "https://kv-attendee.vault.azure.net.evil.example/", "https://kv-attendee.vault.azure.net/?x=y",
    "https://user@kv-attendee.vault.azure.net/", "https://kv-attendee.vault.azure.net/secrets/"])
def test_key_rejects_endpoint_changes_before_auth(vault, endpoint):
    values, state = vault
    values["AZURE_KEY_VAULT_ENDPOINT"] = endpoint
    with pytest.raises(platform.PlatformError, match="endpoint"):
        secrets.get_mcp_key("attendee", create=True)
    assert state["scopes"] == []


def test_key_rejects_cross_group_vault(vault):
    values, state = vault
    values["AZURE_KEY_VAULT_ID"] = values["AZURE_KEY_VAULT_ID"].replace("rg-attendee", "rg-other")
    with pytest.raises(platform.PlatformError, match="outside"):
        secrets.get_mcp_key("attendee", create=True)
    assert state["scopes"] == []


def test_uncertain_secret_put_is_not_retried_or_logged(vault, capsys):
    _, state = vault
    state.update(status=404, timeout=True)
    with pytest.raises(platform.PlatformError) as error:
        secrets.get_mcp_key("attendee", create=True)
    assert KEY not in str(error.value)
    assert "sensitive-provider-body" not in str(error.value)
    assert len(state["puts"]) == 1
    assert state["closed"] is True
    assert capsys.readouterr().out == ""
