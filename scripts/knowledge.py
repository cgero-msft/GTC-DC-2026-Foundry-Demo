"""Phase 5 keyless, read-only-by-default knowledge setup and cited retrieval.

Contracts (verified 2026-10-28):
https://learn.microsoft.com/azure/search/agentic-knowledge-source-how-to-blob
https://learn.microsoft.com/rest/api/searchservice/knowledge-sources/get-status?view=rest-searchservice-2026-04-01
https://learn.microsoft.com/rest/api/searchservice/knowledge-retrieval/retrieve?view=rest-searchservice-2026-04-01
https://learn.microsoft.com/azure/foundry/agents/how-to/foundry-iq-connect
https://learn.microsoft.com/rest/api/storageservices/put-blob
https://github.com/Azure/azure-rest-api-specs/blob/main/specification/cognitiveservices/resource-manager/Microsoft.CognitiveServices/CognitiveServices/preview/2025-10-01-preview/cognitiveservices.json

GA retrieval uses semantic intents, not messages or configurable reasoning.
It is always minimal/extractive. The separate Foundry MCP connection uses
2026-08-01-preview. The Foundry IQ guide documents ProjectManagedIdentity and
audience, which the generic ARM template reference currently omits.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import shlex
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from scripts import azure_platform as platform
from scripts import model_deployments as models

ROOT = platform.ROOT
SEARCH_API = "2026-04-01"
MCP_API = "2026-08-01-preview"
CONNECTION_API = "2025-10-01-preview"
ARM = "https://management.azure.com"
SEARCH_SCOPE = "https://search.azure.com/.default"
ARM_SCOPE = ARM + "/.default"
BLOB_SCOPE = "https://storage.azure.com/.default"
SOURCE = "contoso-manuals-ks"
BASE = "contoso-manuals"
CONNECTION = "contoso-manuals-kb"
MAX_BYTES = 1_048_576
MANUAL_HASHES = {
    "P-300.md": "58ca0538526b82b7e6fdf7df61ea32e977df98ecfc1446797987369143bf3afb",
    "T-200.md": "b35bdd4d10e9f362d8086eddf490d7cc22afa1d0a3dc4621c827dd230a622610",
    "YD-12.md": "466dece60bb2b355d53b43d58f5b88eaf085792bef5f372acabef68fb7885199",
}
PINS = {
    "gpt-5.4-mini": ("2026-03-17", "chat"),
    "text-embedding-3-large": ("1", "embedding"),
}


class KnowledgeError(platform.PlatformError):
    """A fixed diagnostic; provider bodies, tokens and arbitrary input stay private."""


class _Budget:
    def __init__(self, seconds: int) -> None:
        if type(seconds) is not int or not 1 <= seconds <= 3600:
            raise KnowledgeError("Knowledge timeout_seconds must be an integer from 1 to 3600")
        self.deadline = time.monotonic() + seconds

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise KnowledgeError(
                "Knowledge operation timed out; inspect existing state before retrying"
            )
        return remaining


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise KnowledgeError("Knowledge metadata must be a complete JSON object")
    return value


def _json(content: bytes | str) -> dict:
    try:
        return _object(json.loads(content, object_pairs_hook=models._unique_pairs))
    except (ValueError, UnicodeError, TypeError):
        raise KnowledgeError("Knowledge metadata is not valid complete JSON") from None


def _cli_json(arguments: list[str], budget: _Budget) -> dict:
    try:
        output = platform.run_cli(
            [*arguments, "--only-show-errors", "--output", "json"],
            timeout=max(1, math.floor(min(60, budget.remaining()))),
        )
    except (platform.PlatformError, OSError, UnicodeError):
        raise KnowledgeError("Azure CLI read failed; provider diagnostics withheld") from None
    budget.remaining()
    return _json(output)


def _origin(value: object, host: str, path: str = "") -> str:
    if not isinstance(value, str):
        raise KnowledgeError("Verified service endpoint is missing")
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme == "https"
            and parsed.hostname == host
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and parsed.path.rstrip("/") == path
        )
    except ValueError:
        valid = False
    if not valid:
        raise KnowledgeError("Endpoint differs from the exact bound Azure service")
    return f"https://{host}"


@dataclass(frozen=True)
class _Binding:
    environment: str
    subscription: str
    principal: str
    group_id: str
    account_id: str
    project_id: str
    storage_id: str
    search_id: str
    foundry: str
    storage: str
    search: str


def _binding(environment: str, budget: _Budget) -> _Binding:
    if not isinstance(environment, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}", environment):
        raise KnowledgeError("Knowledge environment name is invalid")
    # Use the platform CLI/allowlist contract, with this operation's remaining
    # budget rather than load_environment's independent per-command timeouts.
    try:
        output = platform.run_cli(
            ["azd", "env", "get-values", "--environment", environment, "--no-prompt"],
            timeout=max(1, math.floor(min(60, budget.remaining()))),
        )
        values = {}
        for line in output.splitlines():
            key, separator, raw = line.partition("=")
            if separator and key in platform.ENV_KEYS:
                parts = shlex.split(raw, comments=False, posix=True)
                if key in values or len(parts) != 1:
                    raise ValueError
                values[key] = parts[0]
    except (platform.PlatformError, OSError, UnicodeError):
        raise KnowledgeError("Cannot verify selected azd environment and subscription") from None
    except ValueError:
        raise KnowledgeError("Selected azd bindings contain malformed or duplicate values") from None
    budget.remaining()
    required = {
        "AZURE_ENV_NAME", "AZURE_LOCATION", "AZURE_SUBSCRIPTION_ID", "AZURE_PRINCIPAL_ID",
        "AZURE_RESOURCE_GROUP", "AZURE_AI_ACCOUNT_ID", "AZURE_AI_PROJECT_ID",
        "AZURE_AI_PROJECT_ENDPOINT", "SEARCH_SERVICE_ID", "SEARCH_ENDPOINT", "STORAGE_ACCOUNT_ID",
    }
    if any(not isinstance(values.get(key), str) or not values[key] for key in required):
        raise KnowledgeError("Verified Phase 3 knowledge bindings are incomplete")
    if values["AZURE_ENV_NAME"] != environment or values["AZURE_LOCATION"] != "westus3":
        raise KnowledgeError("Knowledge environment must match the verified West US 3 foundation")
    try:
        UUID(values["AZURE_SUBSCRIPTION_ID"])
        UUID(values["AZURE_PRINCIPAL_ID"])
    except ValueError:
        raise KnowledgeError("Subscription and developer principal must be UUIDs") from None
    account_metadata = _cli_json(["az", "account", "show"], budget)
    if (
        account_metadata.get("id") != values["AZURE_SUBSCRIPTION_ID"]
        or account_metadata.get("state") != "Enabled"
    ):
        raise KnowledgeError("Active subscription differs from the selected azd binding")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.()-]{0,89}", values["AZURE_RESOURCE_GROUP"]):
        raise KnowledgeError("Resource group binding is invalid")
    group = (
        f"/subscriptions/{values['AZURE_SUBSCRIPTION_ID']}"
        f"/resourceGroups/{values['AZURE_RESOURCE_GROUP']}"
    )

    def resource_name(key: str, resource_type: str, pattern: str) -> str:
        prefix = group + "/providers/" + resource_type + "/"
        value = values[key]
        if not value.casefold().startswith(prefix.casefold()):
            raise KnowledgeError("Knowledge resource is outside the exact subscription/group/type")
        name = value[len(prefix):]
        if not re.fullmatch(pattern, name):
            raise KnowledgeError("Knowledge resource name is invalid")
        return name

    account = resource_name(
        "AZURE_AI_ACCOUNT_ID", "Microsoft.CognitiveServices/accounts", r"[a-z0-9][a-z0-9-]{1,63}"
    )
    storage = resource_name(
        "STORAGE_ACCOUNT_ID", "Microsoft.Storage/storageAccounts", r"[a-z0-9]{3,24}"
    )
    search = resource_name(
        "SEARCH_SERVICE_ID", "Microsoft.Search/searchServices", r"[a-z0-9][a-z0-9-]{1,59}"
    )
    if values["AZURE_AI_PROJECT_ID"] != values["AZURE_AI_ACCOUNT_ID"] + "/projects/field":
        raise KnowledgeError("Project must be field directly under the bound account")
    foundry = _origin(
        values["AZURE_AI_PROJECT_ENDPOINT"],
        account + ".services.ai.azure.com", "/api/projects/field",
    )
    search_origin = _origin(values["SEARCH_ENDPOINT"], search + ".search.windows.net")
    return _Binding(
        environment, values["AZURE_SUBSCRIPTION_ID"], values["AZURE_PRINCIPAL_ID"], group,
        values["AZURE_AI_ACCOUNT_ID"], values["AZURE_AI_PROJECT_ID"],
        values["STORAGE_ACCOUNT_ID"], values["SEARCH_SERVICE_ID"],
        foundry, f"https://{storage}.blob.core.windows.net", search_origin,
    )


def _access_token(scope: str, binding: _Binding, budget: _Budget) -> str:
    if scope not in {ARM_SCOPE, SEARCH_SCOPE, BLOB_SCOPE}:
        raise KnowledgeError("Authentication audience is not allowlisted")
    result = _cli_json(
        [
            "az", "account", "get-access-token", "--scope", scope,
            "--subscription", binding.subscription,
        ],
        budget,
    )
    token = result.get("accessToken")
    try:
        if not isinstance(token, str) or any(c.isspace() for c in token):
            raise ValueError
        parts = token.split(".")
        if len(parts) != 3:
            raise ValueError
        claims = _json(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        if str(claims.get("oid", "")).casefold() != binding.principal.casefold():
            raise ValueError
    except (ValueError, TypeError):
        raise KnowledgeError(
            "CLI token identity does not match the bound developer; human sign-in required"
        ) from None
    return token


def _http_client():
    try:
        import httpx
    except ImportError:
        raise KnowledgeError("Install the reviewed cloud-data extra before knowledge operations") from None
    return httpx.Client(
        transport=httpx.HTTPTransport(retries=0),
        follow_redirects=False, trust_env=False,
    )


class _Session:
    def __init__(self, binding: _Binding, budget: _Budget) -> None:
        self.binding = binding
        self.budget = budget
        self.tokens: dict[str, str] = {}
        self.client = _http_client()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.tokens.clear()
        self.client.close()

    def request(
        self, method: str, url: str, *, scope: str, content: bytes | None = None,
        headers: dict | None = None, missing: bool = False, limit: int = MAX_BYTES,
    ) -> bytes | None:
        import httpx

        if method not in {"GET", "PUT", "POST"}:
            raise KnowledgeError("Knowledge client does not support destructive or unapproved methods")
        if method != "GET":
            allowed = {
                ("PUT", ARM_SCOPE, _connection_url(self.binding)),
                ("PUT", SEARCH_SCOPE, _search_url(self.binding, "knowledgesources", SOURCE)),
                ("PUT", SEARCH_SCOPE, _search_url(self.binding, "knowledgebases", BASE)),
                ("POST", SEARCH_SCOPE, _search_url(self.binding, "knowledgebases", BASE, "/retrieve")),
                *(("PUT", BLOB_SCOPE, self.binding.storage + "/manuals/" + name)
                  for name in MANUAL_HASHES),
            }
            if (method, scope, url) not in allowed:
                raise KnowledgeError("Knowledge write/retrieve target is not allowlisted")
        prefixes = {
            ARM_SCOPE: ARM + self.binding.group_id + "/",
            SEARCH_SCOPE: self.binding.search + "/",
            BLOB_SCOPE: self.binding.storage + "/manuals",
        }
        if scope not in prefixes or not url.startswith(prefixes[scope]):
            raise KnowledgeError("Request is outside the exact bound knowledge endpoints")
        # URL prefixes are constructed internally; never accept arbitrary redirects or links.
        parsed = urlsplit(url)
        if parsed.username or parsed.password or parsed.fragment or "/../" in parsed.path:
            raise KnowledgeError("Unsafe knowledge request URL")
        if scope == BLOB_SCOPE and parsed.path not in {
            "/manuals", *("/manuals/" + name for name in MANUAL_HASHES),
        }:
            raise KnowledgeError("Blob request is outside the three reviewed manuals")
        if scope not in self.tokens:
            self.tokens[scope] = _access_token(scope, self.binding, self.budget)
        request_headers = {
            "Authorization": "Bearer " + self.tokens[scope],
            "Accept": "application/json",
            **(headers or {}),
        }
        if scope == BLOB_SCOPE:
            request_headers.update({
                "x-ms-version": "2023-08-03",
                "x-ms-date": format_datetime(datetime.now(UTC), usegmt=True),
            })
        request_timeout = 30
        if method == "PUT" and url == _search_url(
            self.binding, "knowledgesources", SOURCE
        ):
            request_timeout = 120
        try:
            with self.client.stream(
                method, url, headers=request_headers, content=content,
                timeout=min(request_timeout, self.budget.remaining() / 2),
                follow_redirects=False,
            ) as response:
                status = response.status_code
                if missing and method == "GET" and status == 404:
                    return None
                if status not in ({"GET": {200}, "PUT": {200, 201}, "POST": {200}}[method]):
                    if status in {401, 403}:
                        permission = {
                            ARM_SCOPE: "ARM resource/connection read or write at the bound project",
                            SEARCH_SCOPE: (
                                "Search Index Data Reader/Contributor for retrieval"
                                if method == "POST" else "Search Service Contributor for configuration"
                            ),
                            BLOB_SCOPE: (
                                "Storage Blob Data Contributor for upload"
                                if method == "PUT" else "Storage Blob Data Reader for manuals"
                            ),
                        }[scope]
                        raise KnowledgeError(
                            "Knowledge access denied; verify " + permission
                            + " and network/firewall access. Do not change roles or networking automatically."
                        )
                    raise KnowledgeError(
                        f"Knowledge request failed (HTTP {status}, {method}); "
                        "inspect existing state before retrying. "
                        "No retry was attempted; provider diagnostics withheld."
                    )
                chunks = bytearray()
                for chunk in response.iter_bytes():
                    self.budget.remaining()
                    if len(chunks) + len(chunk) > limit:
                        raise KnowledgeError("Knowledge response exceeds the safe size limit")
                    chunks.extend(chunk)
                self.budget.remaining()
                return bytes(chunks)
        except KnowledgeError:
            raise
        except (httpx.HTTPError, OSError, ValueError) as error:
            raise KnowledgeError(
                f"Knowledge transport failed or timed out ({type(error).__name__}); "
                "inspect existing state before retrying. "
                "A write might have completed; no retry was attempted."
            ) from None

    def json(self, method: str, url: str, *, scope: str, body: dict | None = None, **kwargs):
        content = None if body is None else json.dumps(body, allow_nan=False).encode("utf-8")
        result = self.request(
            method, url, scope=scope, content=content,
            headers={"Content-Type": "application/json", **kwargs.pop("headers", {})}, **kwargs,
        )
        return None if result is None else _json(result)


def _arm(session: _Session, identifier: str, api: str, *, missing: bool = False):
    return session.json("GET", ARM + identifier + "?api-version=" + api,
                        scope=ARM_SCOPE, missing=missing)


def _verify_resource(resource: object, identifier: str, kind: str, environment: str) -> dict:
    row = _object(resource)
    props = _object(row.get("properties"))
    tags = _object(row.get("tags"))
    if (
        str(row.get("id", "")).casefold() != identifier.casefold()
        or str(row.get("type", "")).casefold() != kind.casefold()
        or not platform._is_westus3(row.get("location"))
        or str(props.get("provisioningState", "")).casefold() != "succeeded"
        or tags.get("demo") != "contoso-field-agent"
        or tags.get("azd-env-name") != environment
    ):
        raise KnowledgeError("Live knowledge resource identity/state/region/tags differ")
    return row


def _verify_foundation(session: _Session) -> None:
    b = session.binding
    group = _cli_json(
        ["az", "group", "show", "--name", b.group_id.split("/")[-1],
         "--subscription", b.subscription], session.budget,
    )
    if (
        str(group.get("id", "")).casefold() != b.group_id.casefold()
        or not platform._is_westus3(group.get("location"))
        or group.get("tags", {}).get("demo") != "contoso-field-agent"
        or group.get("tags", {}).get("azd-env-name") != b.environment
    ):
        raise KnowledgeError("Resource group differs from the verified knowledge environment")
    resources = {}
    for label, identifier, kind, api in [
        ("account", b.account_id, "Microsoft.CognitiveServices/accounts", models.API_VERSION),
        ("project", b.project_id, "Microsoft.CognitiveServices/accounts/projects", models.API_VERSION),
        ("storage", b.storage_id, "Microsoft.Storage/storageAccounts", "2025-06-01"),
        ("search", b.search_id, "Microsoft.Search/searchServices", "2025-05-01"),
    ]:
        resources[label] = _verify_resource(
            _arm(session, identifier, api), identifier, kind, b.environment
        )
    account, project = resources["account"], resources["project"]
    if account.get("kind") != "AIServices" or (
        account["properties"].get("allowProjectManagement") is not True
    ):
        raise KnowledgeError("Knowledge models require the verified project-enabled AIServices account")
    _origin(project["properties"].get("endpoints", {}).get("AI Foundry API"),
            urlsplit(b.foundry).hostname, "/api/projects/field")
    account_endpoint = account["properties"].get("endpoints", {}).get("AI Foundry API")
    if account_endpoint is not None:
        _origin(account_endpoint, urlsplit(b.foundry).hostname)
    storage = resources["storage"]
    if (
        storage.get("sku", {}).get("name") != "Standard_LRS"
        or storage["properties"].get("allowSharedKeyAccess") is not False
        or storage["properties"].get("allowBlobPublicAccess") is not False
        or storage["properties"].get("minimumTlsVersion") != "TLS1_2"
    ):
        raise KnowledgeError("Storage no longer matches the private Entra-only foundation")
    _origin(storage["properties"].get("primaryEndpoints", {}).get("blob"),
            urlsplit(b.storage).hostname)
    container_id = b.storage_id + "/blobServices/default/containers/manuals"
    container = _arm(session, container_id, "2025-06-01")
    if (
        str(container.get("id", "")).casefold() != container_id.casefold()
        or container.get("properties", {}).get("publicAccess") not in {None, "None"}
    ):
        raise KnowledgeError("The existing manuals container is not verified private")
    search = resources["search"]
    if (
        search.get("sku", {}).get("name", "").casefold() != "basic"
        or search["properties"].get("replicaCount") != 1
        or search["properties"].get("partitionCount") != 1
        or search["properties"].get("disableLocalAuth") is not True
        or search["properties"].get("status") != "running"
    ):
        raise KnowledgeError("Search no longer matches the existing keyless Basic one-unit service")
    for label in ("search", "project"):
        identity = resources[label].get("identity", {})
        try:
            UUID(identity["principalId"])
        except (KeyError, ValueError, TypeError):
            raise KnowledgeError("Existing Search/project managed identity is missing") from None
        if "SystemAssigned" not in str(identity.get("type", "")):
            raise KnowledgeError("Knowledge requires the existing system-assigned identities")
    _verify_roles(session, resources)
    _verify_models(session)


def _verify_roles(session: _Session, resources: dict) -> None:
    try:
        roles = _json((ROOT / "infra" / "roles.json").read_bytes())
    except OSError:
        raise KnowledgeError("Cannot read the approved foundation role IDs") from None
    b = session.binding
    required = {
        b.account_id: [
            (b.principal, "foundry_project_manager"),
            (resources["search"]["identity"]["principalId"], "cognitive_services_user"),
        ],
        b.search_id: [
            (b.principal, "search_service_contributor"),
            (b.principal, "search_index_contributor"),
            (resources["project"]["identity"]["principalId"], "search_index_reader"),
        ],
        b.storage_id: [
            (b.principal, "blob_contributor"),
            (resources["search"]["identity"]["principalId"], "blob_reader"),
        ],
    }
    for scope, expected in required.items():
        response = session.json(
            "GET", ARM + scope + "/providers/Microsoft.Authorization/roleAssignments"
            "?api-version=2022-04-01&$filter=atScope()", scope=ARM_SCOPE,
        )
        rows = response.get("value")
        if response.get("nextLink") or not isinstance(rows, list):
            raise KnowledgeError("Scoped role assignment read is incomplete")
        observed = set()
        for row in rows:
            props = _object(_object(row).get("properties"))
            if props.get("condition"):
                continue
            observed.add((
                str(props.get("principalId", "")).casefold(),
                str(props.get("roleDefinitionId", "")).split("/")[-1].casefold(),
                str(props.get("scope", "")).casefold(),
            ))
        for principal, role in expected:
            if (principal.casefold(), str(roles.get(role, "")).casefold(),
                    scope.casefold()) not in observed:
                raise KnowledgeError(
                    "Missing verified existing foundation role: " + role
                    + ". Ask the parent before any permission change."
                )


def _verify_models(session: _Session) -> None:
    manifest = models._manifest()
    for name, (version, kind) in PINS.items():
        desired = [item for item in manifest if item["name"] == name]
        model = {"format": "OpenAI", "name": name, "version": version}
        sku = {"name": "GlobalStandard", "capacity": 10}
        if (
            len(desired) != 1 or desired[0]["model"] != model
            or desired[0]["sku"] != sku or desired[0]["kind"] != kind
        ):
            raise KnowledgeError("Knowledge manifest models differ from the approved exact pins")
        identifier = session.binding.account_id + "/deployments/" + name
        live = _arm(session, identifier, models.API_VERSION)
        props = _object(live.get("properties"))
        if (
            str(live.get("id", "")).casefold() != identifier.casefold()
            or str(live.get("type", "")).casefold()
            != "microsoft.cognitiveservices/accounts/deployments"
            or props.get("provisioningState") != "Succeeded"
            or props.get("model") != model
            or live.get("sku", {}).get("name") != sku["name"]
            or live.get("sku", {}).get("capacity") != 10
        ):
            raise KnowledgeError("Live knowledge deployment differs from the approved model/version/SKU")


def _safe_path(path: Path) -> None:
    root = ROOT.resolve()
    try:
        relative = path.relative_to(ROOT)
    except ValueError:
        raise KnowledgeError("Knowledge paths must stay inside the project") from None
    current = ROOT
    for part in relative.parts:
        current = current / part
        if current.is_symlink() or current.is_junction():
            raise KnowledgeError("Knowledge paths cannot contain symbolic links or junctions")
    if not path.resolve().is_relative_to(root):
        raise KnowledgeError("Knowledge path escapes the project")


def _manuals() -> dict[str, bytes]:
    directory = ROOT / "data" / "manuals"
    _safe_path(directory)
    try:
        paths = list(directory.iterdir())
        if {path.name for path in paths} != set(MANUAL_HASHES):
            raise KnowledgeError("Manual directory must contain exactly the three reviewed manuals")
        result = {}
        for path in paths:
            _safe_path(path)
            if not path.is_file() or path.stat().st_size > 65_536:
                raise KnowledgeError("Manual must be a small regular reviewed file")
            data = path.read_bytes().replace(b"\r\n", b"\n")
            if hashlib.sha256(data).hexdigest() != MANUAL_HASHES[path.name]:
                raise KnowledgeError("Manual content differs from the reviewed synthetic inputs")
            result[path.name] = data
        return result
    except OSError:
        raise KnowledgeError("Cannot safely read the reviewed synthetic manuals") from None


def _model(binding: _Binding, name: str) -> dict:
    if name not in PINS:
        raise KnowledgeError("Unapproved knowledge model")
    return {
        "kind": "azureOpenAI",
        "azureOpenAIParameters": {
            "resourceUri": binding.foundry, "deploymentId": name, "modelName": name,
        },
    }


def _payloads(binding: _Binding) -> tuple[dict, dict, dict]:
    source = {
        "name": SOURCE, "kind": "azureBlob",
        "azureBlobParameters": {
            "connectionString": "ResourceId=" + binding.storage_id,
            "containerName": "manuals", "folderPath": None, "isADLSGen2": False,
            "ingestionParameters": {
                "identity": None, "disableImageVerbalization": True,
                "embeddingModel": _model(binding, "text-embedding-3-large"),
                "contentExtractionMode": "minimal", "ingestionSchedule": None,
            },
        },
    }
    base = {
        "name": BASE, "knowledgeSources": [{"name": SOURCE}], "models": [], "encryptionKey": None,
        "retrievalReasoningEffort": {"kind": "minimal"},
    }
    connection = {
        "properties": {
            "category": "RemoteTool", "authType": "ProjectManagedIdentity",
            "audience": "https://search.azure.com/",
            "target": binding.search + f"/knowledgebases/{BASE}/mcp?api-version={MCP_API}",
            "isSharedToAll": False, "metadata": {"ApiType": "Azure"},
        },
    }
    return source, base, connection


def _same(actual: object, expected: object, *, source: bool = False) -> bool:
    """Fail closed on unknown nonempty settings, credentials or redacted bindings."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        defaults = {
            "description": None, "encryptionKey": None, "apiKey": None, "authIdentity": None,
            "aiServices": None, "assetStore": None, "createdResources": None,
            "chatCompletionModel": None,
            "credentials": None, "error": None, "expiryTime": None,
            "peRequirement": "NotRequired", "peStatus": "NotApplicable", "sharedUserList": [],
            "isDefault": True,
            "useWorkspaceManagedIdentity": False,
            "retrievalInstructions": None, "answerInstructions": None, "outputMode": None,
            "retrieveDefaults": None, "corsOptions": None, "tags": None,
            "enableImageServing": None, "enableFreshness": None,
        }
        for key, value in actual.items():
            if key in expected or key in {"@odata.etag", "@odata.context"}:
                continue
            if key == "createdResources" and source:
                if not isinstance(value, dict) or set(value) != {
                    "datasource", "indexer", "skillset", "index"
                }:
                    return False
                if value != {kind: SOURCE + "-" + kind for kind in value}:
                    return False
            elif key not in defaults or (
                value is not None
                and (type(value) is not type(defaults[key]) or value != defaults[key])
            ):
                return False
        for key, value in expected.items():
            if key == "resourceUri":
                try:
                    if _origin(actual.get(key), urlsplit(value).hostname) != value:
                        return False
                except KnowledgeError:
                    return False
            elif not _same(actual.get(key), value, source=source):
                return False
        return True
    if isinstance(expected, list):
        return (
            isinstance(actual, list) and len(actual) == len(expected)
            and all(_same(a, e, source=source) for a, e in zip(actual, expected, strict=True))
        )
    return type(actual) is type(expected) and actual == expected


def _search_url(binding: _Binding, kind: str, name: str, suffix: str = "") -> str:
    # The preview MCP reader needs an explicit model-free default; GA retrieval stays unchanged.
    api = MCP_API if kind == "knowledgebases" and not suffix else SEARCH_API
    return binding.search + f"/{kind}('{name}'){suffix}?api-version={api}"


def _connection_url(binding: _Binding) -> str:
    return ARM + binding.project_id + f"/connections/{CONNECTION}?api-version={CONNECTION_API}"


def _verified_source(session: _Session, actual: object, expected: dict) -> bool:
    if _same(actual, expected, source=True):
        return True
    if not isinstance(actual, dict):
        return False
    parameters = actual.get("azureBlobParameters")
    if (
        not isinstance(parameters, dict)
        or parameters.get("connectionString") != "<redacted>"
        or parameters.get("createdResources") != {
            kind: SOURCE + "-" + kind for kind in ("datasource", "indexer", "skillset", "index")
        }
    ):
        return False
    visible = {
        **actual, "azureBlobParameters": {
            **parameters,
            "connectionString": expected["azureBlobParameters"]["connectionString"],
        },
    }
    if not _same(visible, expected, source=True) or not _synchronized(_status(session)):
        return False
    binding = session.binding
    datasource = session.json(
        "GET", _search_url(binding, "datasources", SOURCE + "-datasource"),
        scope=SEARCH_SCOPE,
    )
    indexer = session.json(
        "GET", _search_url(binding, "indexers", SOURCE + "-indexer"),
        scope=SEARCH_SCOPE,
    )
    credentials = datasource.get("credentials")
    if (
        datasource.get("type") != "azureblob"
        or datasource.get("container") != {"name": "manuals", "query": None}
        or datasource.get("identity") is not None
        or not isinstance(credentials, dict)
        or set(credentials) != {"connectionString"}
        or credentials["connectionString"] not in (None, "<redacted>")
        or indexer.get("dataSourceName") != SOURCE + "-datasource"
        or indexer.get("targetIndexName") != SOURCE + "-index"
        or indexer.get("skillsetName") != SOURCE + "-skillset"
    ):
        return False
    return _indexed_manuals(session)


def _indexed_manuals(session: _Session) -> bool:
    binding = session.binding
    documents = _object(session.json(
        "GET", _search_url(binding, "indexes", SOURCE + "-index", "/docs")
        + "&search=*&$select=blob_url&$top=1000&$count=true",
        scope=SEARCH_SCOPE,
    ))
    rows = documents.get("value")
    urls = {binding.storage + "/manuals/" + name for name in MANUAL_HASHES}
    return (
        isinstance(rows, list) and bool(rows)
        and type(documents.get("@odata.count")) is int
        and documents["@odata.count"] == len(rows)
        and not documents.get("@odata.nextLink")
        and not documents.get("@search.nextPageParameters")
        and all(isinstance(row, dict) and row.get("blob_url") in urls for row in rows)
        and {row["blob_url"] for row in rows} == urls
    )


def _existing(session: _Session, payloads: tuple[dict, dict, dict]) -> tuple[bool, bool, bool]:
    b = session.binding
    result = []
    for url, scope, expected, is_source in [
        (_search_url(b, "knowledgesources", SOURCE), SEARCH_SCOPE, payloads[0], True),
        (_search_url(b, "knowledgebases", BASE), SEARCH_SCOPE, payloads[1], False),
        (_connection_url(b), ARM_SCOPE, payloads[2], False),
    ]:
        actual = session.json("GET", url, scope=scope, missing=True)
        if actual is not None:
            if scope == ARM_SCOPE:
                identifier = b.project_id + "/connections/" + CONNECTION
                if str(actual.get("id", "")).casefold() != identifier.casefold():
                    raise KnowledgeError("Existing project connection ID differs")
                properties = _object(actual.get("properties")).copy()
                # Read-only fields in the preview ARM ConnectionPropertiesV2 schema.
                for key in ("group", "createdByWorkspaceArmId"):
                    properties.pop(key, None)
                actual = {"properties": properties}
            matches = (
                _verified_source(session, actual, expected)
                if is_source else _same(actual, expected)
            )
            if not matches:
                raise KnowledgeError(
                    "Existing knowledge object conflicts or is unverifiable; no objects will be overwritten"
                )
        result.append(actual is not None)
    return tuple(result)


def _blob_plan(session: _Session, manuals: dict[str, bytes]) -> list[str]:
    container = session.binding.storage + "/manuals"
    content = session.request(
        "GET", container + "?restype=container&comp=list&maxresults=4", scope=BLOB_SCOPE,
    )
    try:
        if b"<!DOCTYPE" in content.upper() or b"<!ENTITY" in content.upper():
            raise ValueError
        tree = ET.fromstring(content)
        names = [item.text for item in tree.findall("./Blobs/Blob/Name")]
        if (
            tree.tag != "EnumerationResults" or tree.find("Blobs") is None
            or tree.findtext("NextMarker") or len(names) != len(set(names))
            or set(names) - manuals.keys()
        ):
            raise ValueError
    except (ET.ParseError, ValueError, TypeError):
        raise KnowledgeError(
            "Manuals container contains foreign content or its listing is incomplete"
        ) from None
    for name in names:
        content = session.request("GET", container + "/" + name, scope=BLOB_SCOPE, limit=65_536)
        if content != manuals[name]:
            raise KnowledgeError("Existing manual blob conflicts; no blobs will be overwritten")
    return sorted(manuals.keys() - set(names))


def _synchronized(value: object) -> bool:
    row = _object(value)
    if row.get("kind") != "azureBlob" or row.get("synchronizationStatus") not in {
        "creating", "active"
    }:
        raise KnowledgeError("Knowledge source has an unsupported ingestion state")
    current = row.get("currentSynchronizationState")
    last = row.get("lastSynchronizationState")
    for state in (current, last):
        if state is not None:
            state = _object(state)
            failed = state.get("itemsUpdatesFailed")
            if type(failed) is not int or failed < 0:
                raise KnowledgeError("Knowledge ingestion failure counters are missing")
            if failed or state.get("errors"):
                raise KnowledgeError("Knowledge ingestion reports failures; diagnostics withheld")
    if current is not None or last is None or row["synchronizationStatus"] != "active":
        return False
    processed = last.get("itemsUpdatesProcessed")
    if (
        type(processed) is not int or processed < 0
        or not last.get("startTime") or not last.get("endTime")
    ):
        raise KnowledgeError("Completed synchronization counters or timestamps are missing or invalid")
    # The how-to exposes status, but the GA REST reference does not require it.
    if last.get("status", "success") != "success":
        raise KnowledgeError("Knowledge ingestion did not complete successfully")
    try:
        start = datetime.fromisoformat(last["startTime"])
        end = datetime.fromisoformat(last["endTime"])
        if start.tzinfo is None or end.tzinfo is None or end < start:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise KnowledgeError("Knowledge ingestion timestamps are invalid") from None
    return True


def _ingested(value: object) -> bool:
    row = _object(value)
    if not _synchronized(row):
        return False
    if row["lastSynchronizationState"]["itemsUpdatesProcessed"] < len(MANUAL_HASHES):
        raise KnowledgeError("Completed ingestion does not confirm all three manuals")
    return True


def _ready(session: _Session) -> bool:
    # A no-op incremental sync says nothing about total corpus completeness.
    return _synchronized(_status(session)) and _indexed_manuals(session)


def _status(session: _Session) -> dict:
    return session.json(
        "GET", _search_url(session.binding, "knowledgesources", SOURCE, "/status"),
        scope=SEARCH_SCOPE,
    )


def _poll(session: _Session) -> None:
    while True:
        if _ingested(_status(session)):
            print("Knowledge ingestion: active; completed synchronization confirmed.")
            return
        print("Knowledge ingestion: waiting for completed synchronization.", flush=True)
        time.sleep(min(5, session.budget.remaining()))


def _retain_connection(binding: _Binding, body: dict) -> Path:
    directory = ROOT / ".azure" / binding.environment / "knowledge"
    _safe_path(directory)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M")
        for version in range(1, 1000):
            path = directory / f"knowledge_connection_v{version}_{timestamp}.json"
            _safe_path(path)
            try:
                with path.open("x", encoding="utf-8") as file:
                    json.dump(body, file, indent=2, allow_nan=False)
                    file.write("\n")
                return path
            except FileExistsError:
                continue
    except (OSError, ValueError):
        raise KnowledgeError("Cannot retain the nonsecret connection request safely") from None
    raise KnowledgeError("Nonsecret connection request version limit reached")


def _prepare(environment: str, budget: _Budget):
    manuals = _manuals()
    binding = _binding(environment, budget)
    return manuals, binding, _payloads(binding)


def setup_knowledge(
    environment: str = "cfa-dev", *, apply: bool = False, timeout_seconds: int = 900
) -> int:
    """Plan without writes by default; apply only the exact reviewed knowledge setup."""
    if type(apply) is not bool:
        raise KnowledgeError("Knowledge apply must be a boolean")
    budget = _Budget(timeout_seconds)
    manuals, binding, payloads = _prepare(environment, budget)
    with _Session(binding, budget) as session:
        _verify_foundation(session)
        exists = _existing(session, payloads)
        missing = _blob_plan(session, manuals)
        if exists[0] and missing:
            raise KnowledgeError(
                "Existing source has missing manuals; stop for explicit ingestion recovery review"
            )
        if exists[0] and not _ready(session):
            raise KnowledgeError("Existing knowledge synchronization or indexed manuals are incomplete")
        print(
            f"Knowledge plan: manuals upload={len(missing)}, keep={len(manuals) - len(missing)}; "
            f"source={'keep' if exists[0] else 'create'}; "
            f"base={'keep' if exists[1] else 'create'}; "
            f"connection={'keep' if exists[2] else 'create'}."
        )
        if not apply:
            print("Plan only: no uploads, ingestion, connection writes or retrieval performed.")
            return 0
        # Retain and parse the ARM body before the first Azure write.
        connection_bytes = None
        if not exists[2]:
            path = _retain_connection(binding, payloads[2])
            try:
                _safe_path(path)
                connection_bytes = path.read_bytes()
            except OSError:
                raise KnowledgeError("Cannot read the retained nonsecret connection request") from None
            if _json(connection_bytes) != payloads[2]:
                raise KnowledgeError("Retained connection request changed; no writes performed")
        for name in missing:
            session.request(
                "PUT", binding.storage + "/manuals/" + name, scope=BLOB_SCOPE,
                content=manuals[name],
                headers={"If-None-Match": "*", "x-ms-blob-type": "BlockBlob",
                         "Content-Type": "text/markdown; charset=utf-8"},
            )
        # Verify exact bytes and complete scope again before triggering any ingestion.
        if missing and _blob_plan(session, manuals):
            raise KnowledgeError("Uploaded manuals are not confirmed; inspect before retrying")
        for index, (kind, name) in enumerate((("knowledgesources", SOURCE), ("knowledgebases", BASE))):
            if index == 1 and not exists[0]:
                _poll(session)
            if not exists[index]:
                actual = session.json(
                    "PUT", _search_url(binding, kind, name), scope=SEARCH_SCOPE,
                    body=payloads[index],
                    headers={"If-None-Match": "*", "Prefer": "return=representation"},
                )
                if not _same(actual, payloads[index], source=index == 0):
                    raise KnowledgeError("Created Search object is unverifiable; inspect before retrying")
        if not exists[2]:
            # ARM connections do not document conditional creation. Re-read immediately,
            # refuse conflicts, and never retry a PUT with an unknown outcome.
            if session.json("GET", _connection_url(binding), scope=ARM_SCOPE, missing=True) is not None:
                raise KnowledgeError("Project connection appeared during setup; inspect before retrying")
            session.request(
                "PUT", _connection_url(binding), scope=ARM_SCOPE, content=connection_bytes,
                headers={"Content-Type": "application/json", "If-None-Match": "*"},
            )
        if _existing(session, payloads) != (True, True, True):
            raise KnowledgeError("Knowledge setup was not confirmed complete; inspect before retrying")
    print("Knowledge setup confirmed. Paid retrieval acceptance has not been run.")
    return 0


def _retrieve_body(timeout_seconds: int) -> dict:
    return {
        "intents": [{"type": "semantic", "search": "fault E42 procedure P-300"}],
        "knowledgeSourceParams": [{
            "kind": "azureBlob", "knowledgeSourceName": SOURCE,
            "includeReferences": True, "includeReferenceSourceData": True,
        }],
        "includeActivity": True,
        "maxRuntimeInSeconds": max(1, min(60, timeout_seconds)),
        "maxOutputSizeInTokens": 6000,
    }


def _passage(result: object, binding: _Binding, manual: bytes) -> tuple[str, str, str]:
    row = _object(result)
    activity, references, response = (row.get(key) for key in ("activity", "references", "response"))
    if not all(isinstance(value, list) and value for value in (activity, references, response)):
        raise KnowledgeError("Retrieval must include passages, source references and activity")
    if row.get("error") or any(_object(item).get("error") for item in activity):
        raise KnowledgeError("Knowledge retrieval reported an error; no partial acceptance")
    sources = {
        item.get("id") for item in activity if isinstance(item, dict)
        and type(item.get("id")) is int
        and item.get("type") == "azureBlob" and item.get("knowledgeSourceName") == SOURCE
        and not item.get("error") and type(item.get("count")) is int and item["count"] > 0
    }
    actual_url = binding.storage + "/manuals/P-300.md"
    attributable = {}
    for reference in references:
        if (
            isinstance(reference, dict) and reference.get("type") == "azureBlob"
            and type(reference.get("activitySource")) is int
            and reference.get("activitySource") in sources
            and reference.get("blobUrl") == actual_url
            and isinstance(reference.get("id"), str) and reference["id"]
        ):
            attributable[reference["id"]] = reference
    local = " ".join(manual.decode("utf-8").split())
    for message in response:
        for part in _object(message).get("content", []):
            part = _object(part)
            if part.get("type") != "text" or not isinstance(part.get("text"), str):
                continue
            try:
                chunks = json.loads(part["text"], object_pairs_hook=models._unique_pairs)
            except (ValueError, TypeError):
                continue
            if not isinstance(chunks, list):
                continue
            for chunk in chunks:
                if not isinstance(chunk, dict):
                    continue
                reference = chunk.get("ref_id")
                if type(reference) is int and reference >= 0:
                    reference = str(reference)
                if (
                    not isinstance(reference, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", reference)
                    or reference not in attributable
                ):
                    continue
                content = chunk.get("content")
                if not isinstance(content, str):
                    continue
                normalized = " ".join(content.split())
                start = normalized.find("7.4 Fault E42")
                kit = normalized.find("SK-P300-02", start)
                if start < 0 or kit < 0:
                    continue
                end = normalized.find(".", kit)
                excerpt = normalized[start:end + 1] if end >= 0 else normalized[start:]
                if (
                    len(excerpt) > 1024 or excerpt not in local
                ):
                    continue
                return excerpt, actual_url, reference
    raise KnowledgeError(
        "AC-5 failed: no actual P-300 passage containing section 7.4 and SK-P300-02 "
        "with an attributable Search reference. No local or answer-only fallback."
    )


def smoke_knowledge(
    environment: str = "cfa-dev", *, run: bool = False, timeout_seconds: int = 120
) -> int:
    """Validate prerequisites by default; run at most one paid Search retrieve request."""
    if type(run) is not bool:
        raise KnowledgeError("Knowledge run must be a boolean")
    budget = _Budget(timeout_seconds)
    manuals, binding, payloads = _prepare(environment, budget)
    with _Session(binding, budget) as session:
        _verify_foundation(session)
        if _existing(session, payloads) != (True, True, True):
            raise KnowledgeError("Knowledge setup is incomplete; run reviewed setup separately")
        if _blob_plan(session, manuals) or not _ready(session):
            raise KnowledgeError("Knowledge manuals/ingestion are incomplete; smoke never reingests")
        if not run:
            print("Knowledge prerequisites confirmed. No paid retrieval performed; AC-5 remains untested.")
            return 0
        body = _retrieve_body(math.floor(budget.remaining()))
        result = session.json(
            "POST", _search_url(binding, "knowledgebases", BASE, "/retrieve"),
            scope=SEARCH_SCOPE, body=body,
        )
        passage, url, reference = _passage(result, binding, manuals["P-300.md"])
    print("AC-5 PASS: actual Search knowledge passage (synthetic demonstration only).")
    print(passage)
    print(f"Source: {url} [reference {reference}]")
    return 0
