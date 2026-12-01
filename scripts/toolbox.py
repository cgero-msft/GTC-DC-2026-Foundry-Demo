"""Phase 6 toolbox planning, create-only setup, and explicitly opted-in smoke.

Verified contracts (2026-10-30):
https://learn.microsoft.com/azure/foundry/agents/how-to/tools/toolbox
https://learn.microsoft.com/azure/templates/microsoft.cognitiveservices/2025-10-01-preview/accounts/projects/connections
https://github.com/Azure/azure-sdk-for-python/blob/main/sdk/ai/azure-ai-projects/azure/ai/projects/operations/_operations.py

The current v1 SDK does not add a Toolboxes preview header. MCP source names
use label___tool, not SPEC's illustrative dotted names. Approval is client UX;
API-key authentication and the tools' business rules remain independent.

Plans make only reads, not MCP requests. Apply performs connection/toolbox
writes and tools/list authentication proof, never tools/call. Only smoke --run
calls check_stock; it never invokes knowledge retrieval, ordering or scheduling.
ARM offers create-or-update, not documented atomic create-only connections:
recheck absence, send If-None-Match, never knowingly overwrite or retry a write.
On an ambiguous outcome, inspect existing state before another invocation.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import shlex
import shutil
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

from scripts import azure_platform as platform
from scripts import knowledge

ROOT = platform.ROOT
ARM = knowledge.ARM
ARM_SCOPE = knowledge.ARM_SCOPE
AI_SCOPE = "https://ai.azure.com/.default"
TOOLBOX = "contoso-field-tools"
DESCRIPTION = "Contoso field-service tools and equipment manuals"
APP_NAMES = {
    "work-orders": "ca-mcp-work-orders",
    "parts": "ca-mcp-parts",
    "scheduling": "ca-mcp-scheduling",
}
DIRECT_TOOLS = {
    "work-orders": {"get_asset", "get_work_orders", "get_vibration_trend"},
    "parts": {"find_part", "check_stock", "order_parts"},
    "scheduling": {"get_crew_schedule", "schedule_crew"},
}
BOX_TOOLS = {
    *(label + "___" + name for label, names in DIRECT_TOOLS.items() for name in names),
    "knowledge___knowledge_base_retrieve",
}
MAX_BYTES = 1_048_576


def _direct_tool_names(include_diagnosis: bool = False) -> dict[str, set[str]]:
    tools = {label: set(names) for label, names in DIRECT_TOOLS.items()}
    if include_diagnosis:
        tools["work-orders"].add("deep_diagnosis")
    return tools


def _box_tool_names(include_diagnosis: bool = False) -> set[str]:
    return {
        *(label + "___" + name for label, names in _direct_tool_names(include_diagnosis).items()
          for name in names),
        "knowledge___knowledge_base_retrieve",
    }


class ToolboxError(platform.PlatformError):
    """Fixed diagnostics only: no provider bodies, keys, tokens or exception repr."""


class _Budget:
    def __init__(self, seconds: int) -> None:
        if type(seconds) is not int or not 1 <= seconds <= 3600:
            raise ToolboxError("Toolbox timeout_seconds must be an integer from 1 to 3600")
        self.deadline = time.monotonic() + seconds

    def remaining(self) -> float:
        value = self.deadline - time.monotonic()
        if value <= 0:
            raise ToolboxError("Toolbox operation timed out; inspect state before retrying")
        return value


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise ToolboxError("Toolbox metadata is not a complete JSON object")
    return value


def _json(value: bytes | str) -> dict:
    try:
        return _object(json.loads(value, object_pairs_hook=knowledge.models._unique_pairs))
    except (ValueError, TypeError, UnicodeError):
        raise ToolboxError("Toolbox metadata is not valid complete JSON") from None


def _azd(arguments: list[str], budget: _Budget) -> str:
    executable = shutil.which("azd")
    if executable is None:
        raise ToolboxError("azd is required; no installation or sign-in was attempted")
    environment = os.environ.copy()
    try:
        result = subprocess.run(
            [executable, *arguments], cwd=ROOT, env=environment,
            capture_output=True, text=True, encoding="utf-8", check=False,
            timeout=min(60, budget.remaining()),
        )
        if result.returncode:
            raise ToolboxError("Selected azd value is unavailable; diagnostics withheld")
        budget.remaining()
        return result.stdout.strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise ToolboxError("azd read failed or timed out; diagnostics withheld") from None


def _cli_json(arguments: list[str], budget: _Budget) -> dict:
    try:
        output = platform.run_cli(
            [*arguments, "--only-show-errors", "--output", "json"],
            timeout=max(1, math.floor(min(45, budget.remaining()))),
        )
        budget.remaining()
        return _json(output)
    except (platform.PlatformError, OSError, UnicodeError):
        raise ToolboxError("Azure metadata read failed; diagnostics withheld") from None


@dataclass(frozen=True)
class _Binding(knowledge._Binding):
    environment_id: str
    tools_identity_id: str
    table: str


def _binding(environment: str, budget: _Budget) -> _Binding:
    if not isinstance(environment, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}", environment):
        raise ToolboxError("Toolbox environment name is invalid")
    required = {
        "AZURE_ENV_NAME", "AZURE_LOCATION", "AZURE_SUBSCRIPTION_ID", "AZURE_PRINCIPAL_ID",
        "AZURE_RESOURCE_GROUP", "AZURE_AI_ACCOUNT_ID", "AZURE_AI_PROJECT_ID",
        "AZURE_AI_PROJECT_ENDPOINT", "STORAGE_ACCOUNT_ID", "SEARCH_SERVICE_ID", "SEARCH_ENDPOINT",
        "AZURE_CONTAINER_APPS_ENVIRONMENT_ID", "TOOLS_IDENTITY_ID", "STORAGE_TABLE_ENDPOINT",
    }
    optional_environment = "TOOLS_CONTAINER_APPS_ENVIRONMENT_ID"
    values = {}
    output = _azd(["env", "get-values", "--environment", environment, "--no-prompt"], budget)
    try:
        for line in output.splitlines():
            name, separator, raw = line.partition("=")
            if separator and name in required | {optional_environment}:
                parts = shlex.split(raw, comments=False, posix=True)
                if name in values or len(parts) != 1 or not parts[0]:
                    raise ValueError
                values[name] = parts[0]
        if not required.issubset(values):
            raise ValueError
        UUID(values["AZURE_SUBSCRIPTION_ID"])
        UUID(values["AZURE_PRINCIPAL_ID"])
    except (ValueError, TypeError):
        raise ToolboxError("Selected azd foundation bindings are incomplete or malformed") from None
    if values["AZURE_ENV_NAME"] != environment or values["AZURE_LOCATION"] != "westus3":
        raise ToolboxError("Toolbox must use the selected verified West US 3 environment")
    account = _cli_json(["az", "account", "show"], budget)
    if account.get("id") != values["AZURE_SUBSCRIPTION_ID"] or account.get("state") != "Enabled":
        raise ToolboxError("Active subscription differs from the selected azd environment")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.()-]{0,89}", values["AZURE_RESOURCE_GROUP"]):
        raise ToolboxError("Bound resource group is invalid")
    group = (
        f"/subscriptions/{values['AZURE_SUBSCRIPTION_ID']}"
        f"/resourceGroups/{values['AZURE_RESOURCE_GROUP']}"
    )

    def resource(key: str, kind: str, pattern: str) -> str:
        prefix = group + "/providers/" + kind + "/"
        value = values[key]
        if not value.casefold().startswith(prefix.casefold()):
            raise ToolboxError("Resource binding is outside the exact subscription/group/type")
        name = value[len(prefix):]
        if not re.fullmatch(pattern, name):
            raise ToolboxError("Bound resource name is invalid")
        return name

    ai = resource("AZURE_AI_ACCOUNT_ID", "Microsoft.CognitiveServices/accounts", r"[a-z0-9-]{2,64}")
    st = resource("STORAGE_ACCOUNT_ID", "Microsoft.Storage/storageAccounts", r"[a-z0-9]{3,24}")
    search = resource("SEARCH_SERVICE_ID", "Microsoft.Search/searchServices", r"[a-z0-9-]{2,60}")
    resource("AZURE_CONTAINER_APPS_ENVIRONMENT_ID", "Microsoft.App/managedEnvironments",
             r"[a-z0-9-]{2,60}")
    if optional_environment in values:
        resource(optional_environment, "Microsoft.App/managedEnvironments", r"[a-z0-9-]{2,60}")
    resource("TOOLS_IDENTITY_ID", "Microsoft.ManagedIdentity/userAssignedIdentities", r"id-cfa-tools")
    if values["AZURE_AI_PROJECT_ID"] != values["AZURE_AI_ACCOUNT_ID"] + "/projects/field":
        raise ToolboxError("Toolbox project must be field directly under the bound account")
    try:
        foundry = knowledge._origin(
            values["AZURE_AI_PROJECT_ENDPOINT"], ai + ".services.ai.azure.com", "/api/projects/field"
        )
        search_origin = knowledge._origin(values["SEARCH_ENDPOINT"], search + ".search.windows.net")
        table = knowledge._origin(values["STORAGE_TABLE_ENDPOINT"], st + ".table.core.windows.net")
    except knowledge.KnowledgeError:
        raise ToolboxError("Service endpoint differs from the exact bound Azure resource") from None
    return _Binding(
        environment, values["AZURE_SUBSCRIPTION_ID"], values["AZURE_PRINCIPAL_ID"], group,
        values["AZURE_AI_ACCOUNT_ID"], values["AZURE_AI_PROJECT_ID"], values["STORAGE_ACCOUNT_ID"],
        values["SEARCH_SERVICE_ID"], foundry, f"https://{st}.blob.core.windows.net", search_origin,
        values.get(optional_environment, values["AZURE_CONTAINER_APPS_ENVIRONMENT_ID"]),
        values["TOOLS_IDENTITY_ID"], table,
    )


def _api_key(binding: _Binding, budget: _Budget) -> str:
    from scripts.demo_secrets import get_mcp_key

    budget.remaining()
    value = get_mcp_key(binding.environment)
    budget.remaining()
    return value


def _token(scope: str, binding: _Binding, budget: _Budget) -> str:
    if scope not in {ARM_SCOPE, AI_SCOPE, knowledge.SEARCH_SCOPE}:
        raise ToolboxError("Toolbox authentication audience is not allowlisted")
    row = _cli_json(
        ["az", "account", "get-access-token", "--scope", scope,
         "--subscription", binding.subscription], budget,
    )
    token = row.get("accessToken")
    try:
        if not isinstance(token, str) or any(c.isspace() for c in token):
            raise ValueError
        parts = token.split(".")
        if len(parts) != 3:
            raise ValueError
        claims = _json(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        if (
            str(claims.get("oid", "")).casefold() != binding.principal.casefold()
            or str(claims.get("aud", "")).rstrip("/") != scope.removesuffix("/.default")
            or type(claims.get("exp")) is not int or claims["exp"] <= time.time() + 30
        ):
            raise ValueError
    except (ValueError, TypeError):
        raise ToolboxError(
            "Token principal/audience/expiry differs from the selected binding; human sign-in required"
        ) from None
    return token


def _box_url(binding: _Binding, suffix: str = "") -> str:
    return binding.foundry + f"/api/projects/field/toolboxes/{TOOLBOX}{suffix}?api-version=v1"


def _connection_url(binding: _Binding, label: str) -> str:
    if label not in APP_NAMES:
        raise ToolboxError("Connection name is not allowlisted")
    return (
        ARM + binding.project_id + f"/connections/mcp-{label}"
        f"?api-version={knowledge.CONNECTION_API}"
    )


class _Session:
    def __init__(self, binding: _Binding, budget: _Budget, *, apply: bool = False) -> None:
        self.binding, self.budget, self.apply = binding, budget, apply
        self.tokens: dict[str, str] = {}
        self.client = knowledge._http_client()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.tokens.clear()
        self.client.close()

    def json(self, method: str, url: str, *, scope: str, body=None, missing=False, headers=None):
        import httpx

        binding = self.binding
        prefixes = {
            ARM_SCOPE: ARM + binding.group_id + "/",
            knowledge.SEARCH_SCOPE: binding.search + "/",
            AI_SCOPE: _box_url(binding).split("?")[0],
        }
        if scope not in prefixes or not url.startswith(prefixes[scope]):
            raise ToolboxError("Request is outside the exact bound toolbox resources")
        if method != "GET" and not (
            self.apply and (
                method == "PUT" and scope == ARM_SCOPE
                and url in {_connection_url(binding, label) for label in APP_NAMES}
                or method == "POST" and scope == AI_SCOPE and url == _box_url(binding, "/versions")
            )
        ):
            raise ToolboxError("Toolbox write is not explicitly approved and allowlisted")
        parsed = urlsplit(url)
        if parsed.username or parsed.password or parsed.fragment or "/../" in parsed.path:
            raise ToolboxError("Unsafe toolbox URL")
        if scope not in self.tokens:
            self.tokens[scope] = _token(scope, binding, self.budget)
        try:
            with self.client.stream(
                method, url,
                headers={"Authorization": "Bearer " + self.tokens[scope],
                         "Accept": "application/json", "Content-Type": "application/json",
                         **(headers or {})},
                content=None if body is None else json.dumps(body, allow_nan=False).encode(),
                timeout=min(30, self.budget.remaining()), follow_redirects=False,
            ) as response:
                status = response.status_code
                if missing and method == "GET" and status == 404:
                    return None
                if status not in {"GET": {200}, "PUT": {200, 201}, "POST": {200, 201}}[method]:
                    if status in {401, 403}:
                        raise ToolboxError(
                            "Toolbox access denied; verify existing project Foundry User/Project "
                            "Manager permissions and network access. No roles, identity, network "
                            "or audience fallback was changed."
                        )
                    raise ToolboxError(
                        f"Toolbox request failed (HTTP {status}, {method}); no retry. "
                        "Inspect state before continuing; provider diagnostics withheld."
                    )
                content = bytearray()
                for chunk in response.iter_bytes():
                    self.budget.remaining()
                    if len(content) + len(chunk) > MAX_BYTES:
                        raise ToolboxError("Toolbox response exceeds the safe size limit")
                    content.extend(chunk)
                self.budget.remaining()
                return _json(bytes(content))
        except ToolboxError:
            raise
        except (httpx.HTTPError, OSError, ValueError):
            raise ToolboxError(
                "Toolbox transport failed; a write may have completed. "
                "No retry was attempted; inspect state before continuing."
            ) from None


def _resource(row: object, identifier: str, binding: _Binding) -> dict:
    row = _object(row)
    tags = _object(row.get("tags"))
    if (
        str(row.get("id", "")).casefold() != identifier.casefold()
        or not platform._is_westus3(row.get("location"))
        or tags.get("demo") != "contoso-field-agent"
        or tags.get("azd-env-name") != binding.environment
    ):
        raise ToolboxError("Live tool resource identity/region/tags differ from the selected binding")
    return row


def _verify_prerequisites(
    session: _Session, *, include_diagnosis: bool = False,
) -> dict[str, str]:
    binding, budget = session.binding, session.budget
    knowledge._verify_foundation(session)
    if knowledge._existing(session, knowledge._payloads(binding)) != (True, True, True):
        raise ToolboxError("Existing Phase 5 knowledge objects are required; none will be recreated")
    if not knowledge._ready(session):
        raise ToolboxError("Existing Phase 5 knowledge synchronization or indexed manuals are incomplete")
    env = _resource(_cli_json(
        ["az", "containerapp", "env", "show", "--ids", binding.environment_id], budget
    ), binding.environment_id, binding)
    domain = env.get("properties", {}).get("defaultDomain")
    if (
        env.get("properties", {}).get("provisioningState") != "Succeeded"
        or not isinstance(domain, str)
        or not re.fullmatch(r"[a-z0-9-]+\.westus3\.azurecontainerapps\.io", domain)
    ):
        raise ToolboxError("Existing Container Apps environment/domain is not verified")
    identity = _resource(_cli_json(
        ["az", "identity", "show", "--ids", binding.tools_identity_id], budget
    ), binding.tools_identity_id, binding)
    try:
        UUID(identity["clientId"])
        UUID(identity["principalId"])
    except (KeyError, ValueError, TypeError):
        raise ToolboxError("Existing tools managed identity is incomplete") from None
    roles = _json((ROOT / "infra" / "roles.json").read_bytes())
    assignments = session.json(
        "GET", ARM + binding.storage_id + "/providers/Microsoft.Authorization/roleAssignments"
        "?api-version=2022-04-01&$filter=atScope()", scope=ARM_SCOPE,
    )
    if assignments.get("nextLink") or not isinstance(assignments.get("value"), list):
        raise ToolboxError("Tools role assignment read is incomplete")
    if not any(
        isinstance(row, dict) and isinstance(row.get("properties"), dict)
        and not row["properties"].get("condition")
        and str(row["properties"].get("scope", "")).casefold() == binding.storage_id.casefold()
        and str(row["properties"].get("principalId", "")).casefold()
        == identity["principalId"].casefold()
        and str(row["properties"].get("roleDefinitionId", "")).split("/")[-1]
        == roles["table_contributor"]
        for row in assignments["value"]
    ):
        raise ToolboxError("Tools identity lacks the existing storage Table Contributor assignment")
    endpoints = {}
    for label, name in APP_NAMES.items():
        identifier = binding.group_id + "/providers/Microsoft.App/containerApps/" + name
        try:
            row = _cli_json(["az", "containerapp", "show", "--ids", identifier], budget)
        except ToolboxError:
            raise ToolboxError(
                f"Required Container App {name} is unavailable; verify the approved deploy-tools "
                "result and read access. No app, credential or identity repair was attempted."
            ) from None
        app = _resource(row, identifier, binding)
        endpoints[label] = _verify_app(app, binding, label, domain, identity["clientId"])
        if include_diagnosis and label == "work-orders":
            variables = app["properties"]["template"]["containers"][0]["env"]
            if {"name": "MCP_DIAGNOSIS_ENABLED", "value": "1"} not in variables:
                raise ToolboxError("Revised cloud diagnosis is not explicitly enabled on work-orders")
    return endpoints


def _verify_app(app: dict, binding: _Binding, label: str, domain: str, client_id: str) -> str:
    props = _object(app.get("properties"))
    configuration = _object(props.get("configuration"))
    ingress = _object(configuration.get("ingress"))
    template = _object(props.get("template"))
    fqdn = ingress.get("fqdn")
    if fqdn != APP_NAMES[label] + "." + domain:
        raise ToolboxError("Container App FQDN differs from its live bound environment; no key sent")
    assigned = _object(_object(app.get("identity")).get("userAssignedIdentities"))
    if (
        props.get("provisioningState") != "Succeeded"
        or props.get("runningStatus") != "Running"
        or str(props.get("environmentId", props.get("managedEnvironmentId", ""))).casefold()
        != binding.environment_id.casefold()
        or props.get("workloadProfileName") != "Consumption"
        or {key.casefold() for key in assigned} != {binding.tools_identity_id.casefold()}
        or ingress.get("external") is not True or ingress.get("targetPort") != 8080
        or ingress.get("allowInsecure") is not False
        or not isinstance(ingress.get("transport"), str)
        or ingress["transport"].casefold() not in {"auto", "http", "http2"}
        or template.get("scale", {}).get("minReplicas") != 1
    ):
        raise ToolboxError("Container App state/identity/ingress/scaling differs from Phase 6")
    containers = template.get("containers")
    if not isinstance(containers, list) or len(containers) != 1:
        raise ToolboxError("Tool app must have exactly the reviewed tool container")
    variables = {}
    for row in _object(containers[0]).get("env", []):
        row = _object(row)
        name = row.get("name")
        if not isinstance(name, str) or name in variables:
            raise ToolboxError("Tool app environment contains malformed or duplicate names")
        variables[name] = row
    expected = {
        "MCP_SERVER": label.replace("-", "_"), "DATA_BACKEND": "tables", "WRITE_MODE": "execute",
        "MCP_REQUIRE_KEY": "1", "AZURE_CLIENT_ID": client_id,
    }
    if any(variables.get(name) != {"name": name, "value": value}
           for name, value in expected.items()):
        raise ToolboxError("Tool app runtime/key requirement/managed identity settings differ")
    table = variables.get("STORAGE_TABLE_ENDPOINT", {}).get("value")
    if not isinstance(table, str) or table.rstrip("/") != binding.table:
        raise ToolboxError("Tool app storage endpoint differs from the bound account")
    hosts = variables.get("MCP_ALLOWED_HOSTS", {}).get("value")
    if not isinstance(hosts, str) or hosts.split(",") != [fqdn]:
        raise ToolboxError("Tool app must allow only its exact live MCP host")
    secret = variables.get("MCP_API_KEY", {})
    reference = secret.get("secretRef")
    secrets = configuration.get("secrets", [])
    if (
        not isinstance(reference, str) or not reference or secret.get("value") not in (None, "")
        or not any(isinstance(row, dict) and row.get("name") == reference for row in secrets)
    ):
        raise ToolboxError("Tool app API key must be an existing Container Apps secret reference")
    return "https://" + fqdn + "/mcp"


def _payloads(binding: _Binding, endpoints: dict[str, str]) -> dict:
    return {
        "description": DESCRIPTION,
        "tools": [
            {"type": "mcp", "server_label": label, "server_url": endpoints[label],
             "project_connection_id": "mcp-" + label, "require_approval": "never"}
            for label in APP_NAMES
        ] + [{
            "type": "mcp", "server_label": "knowledge",
            "server_url": knowledge._payloads(binding)[2]["properties"]["target"],
            "project_connection_id": knowledge.CONNECTION, "require_approval": "never",
        }],
    }


def _connection_body(endpoint: str, key: str | None = None) -> dict:
    props = {
        "category": "RemoteTool", "authType": "CustomKeys", "target": endpoint,
        "isSharedToAll": False, "metadata": {"ApiType": "Azure"},
    }
    if key is not None:
        props["credentials"] = {"keys": {"x-api-key": key}}
    return {"properties": props}


def _connection_state(session: _Session, label: str, endpoint: str, key=None) -> str:
    row = session.json("GET", _connection_url(session.binding, label),
                       scope=ARM_SCOPE, missing=True)
    if row is None:
        return "create"
    if str(row.get("id", "")).casefold() != (
        session.binding.project_id + "/connections/mcp-" + label
    ).casefold():
        raise ToolboxError("Existing project connection is outside the exact project")
    props = _object(row.get("properties"))
    credentials = props.get("credentials")
    visible = {
        name: value for name, value in props.items()
        if name not in {"credentials", "group", "createdByWorkspaceArmId"}
    }
    if visible.get("isDefault") is False:
        # Explicit project connection IDs do not depend on default selection.
        visible.pop("isDefault")
    if not knowledge._same(visible, _connection_body(endpoint)["properties"]):
        raise ToolboxError("Existing MCP connection conflicts; no overwrite was attempted")
    if credentials is None:
        return "auth-proof-gated"
    keys = _object(_object(credentials).get("keys"))
    if set(keys) != {"x-api-key"} or not isinstance(keys["x-api-key"], str):
        raise ToolboxError("Existing CustomKeys header contract conflicts; no overwrite attempted")
    value = keys["x-api-key"]
    if value in {"", "<redacted>", "REDACTED"} or re.fullmatch(r"\*+", value):
        return "auth-proof-gated"
    if key is None:
        return "auth-proof-gated"
    if not hmac.compare_digest(value, key):
        raise ToolboxError("Existing MCP connection credentials conflict; no overwrite attempted")
    return "keep"


def _version_matches(row: object, payload: dict, version: str) -> bool:
    row = _object(row)
    if (
        row.get("name") != TOOLBOX or row.get("version") != version
        or not isinstance(row.get("id"), str) or not row["id"]
        or row.get("description") != payload["description"]
        or row.get("skills") not in (None, []) or row.get("policies") is not None
    ):
        return False
    tools = row.get("tools")
    if not isinstance(tools, list) or len(tools) != 4:
        return False
    observed = {}
    for tool in tools:
        tool = _object(tool)
        label = tool.get("server_label")
        if not isinstance(label, str) or label in observed:
            return False
        observed[label] = tool
    for expected in payload["tools"]:
        actual = observed.pop(expected["server_label"], None)
        if not isinstance(actual, dict):
            return False
        if any(value is not None for name, value in actual.items() if name not in expected):
            return False
        if {name: value for name, value in actual.items() if name in expected} != expected:
            return False
    return not observed


def _toolbox_state(session: _Session, payload: dict) -> str | None:
    row = session.json("GET", _box_url(session.binding), scope=AI_SCOPE, missing=True)
    if row is None:
        return None
    version = row.get("default_version")
    if (
        row.get("name") != TOOLBOX or not isinstance(row.get("id"), str) or not row["id"]
        or not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", version)
    ):
        raise ToolboxError("Existing toolbox/default version is unverifiable; no overwrite attempted")
    actual = session.json(
        "GET", _box_url(session.binding, "/versions/" + version), scope=AI_SCOPE,
    )
    if not _version_matches(actual, payload, version):
        raise ToolboxError("Existing toolbox version conflicts; no overwrite or promotion attempted")
    return version


@contextmanager
def _quiet_protocol():
    # SDK diagnostics can include arbitrary remote JSON-RPC error bodies.
    saved = []
    for name in ("mcp", "httpx", "httpx2", "httpcore", "httpcore2"):
        logger = logging.getLogger(name)
        saved.append((logger, logger.handlers[:], logger.propagate))
        logger.handlers, logger.propagate = [logging.NullHandler()], False
    try:
        yield
    finally:
        for logger, handlers, propagate in saved:
            logger.handlers, logger.propagate = handlers, propagate


def _mcp_transport(url: str):
    import httpx2

    class LimitedStream(httpx2.AsyncByteStream):
        def __init__(self, stream):
            self.stream = stream

        async def __aiter__(self):
            total = 0
            async for chunk in self.stream:
                total += len(chunk)
                if total > MAX_BYTES:
                    raise ToolboxError("MCP response exceeds the safe size limit")
                yield chunk

        async def aclose(self):
            await self.stream.aclose()

    class ExactTransport(httpx2.AsyncBaseTransport):
        def __init__(self):
            self.inner = httpx2.AsyncHTTPTransport(retries=0, trust_env=False)
            self.sent = set()

        async def handle_async_request(self, request):
            if str(request.url) != url:
                raise ToolboxError("MCP request left the exact bound endpoint; no credential sent")
            if request.method == "GET":
                # This smoke needs no optional server-initiated stream. The SDK
                # may reconnect that stream, so never open it on the network.
                return httpx2.Response(405, request=request)
            if request.method != "POST":
                raise ToolboxError("MCP session cleanup/mutation method is not allowed")
            digest = hashlib.sha256(request.content).digest()
            if digest in self.sent:
                raise ToolboxError("MCP request retry refused")
            self.sent.add(digest)
            response = await self.inner.handle_async_request(request)
            if not 200 <= response.status_code < 300:
                status = response.status_code
                await response.aclose()
                raise ToolboxError(f"MCP request failed (HTTP {status}); no redirect or retry")
            response.stream = LimitedStream(response.stream)
            return response

        async def aclose(self):
            await self.inner.aclose()

    return ExactTransport()


def _wire(result) -> dict:
    try:
        return _object(result.model_dump(by_alias=True, mode="json"))
    except (AttributeError, TypeError, ValueError):
        raise ToolboxError("MCP result cannot be serialized with the verified wire aliases") from None


def _tool_list(result, expected: set[str]) -> None:
    row = _wire(result)
    meta = _object(row.get("_meta") or {})
    if (
        row.get("error") or row.get("errors") or meta.get("errors") or row.get("isError")
        or row.get("nextCursor") or row.get("resultType", "complete") != "complete"
    ):
        raise ToolboxError("MCP source failed or returned an incomplete tool list; no partial success")
    tools = row.get("tools")
    if not isinstance(tools, list):
        raise ToolboxError("MCP tool list is missing")
    names = []
    for tool in tools:
        tool = _object(tool)
        schema = _object(tool.get("inputSchema"))
        if schema.get("type") != "object" or not isinstance(schema.get("properties"), dict):
            raise ToolboxError("MCP inputSchema wire contract is invalid")
        names.append(tool.get("name"))
    if any(not isinstance(name, str) for name in names) or (
        len(names) != len(expected) or set(names) != expected
    ):
        raise ToolboxError(
            "MCP tool names/count differ from the verified contract "
            "(toolbox names use label___tool); no tool called"
        )


def _stock(result) -> None:
    row = _wire(result)
    if row.get("isError") or row.get("error") or row.get("resultType", "complete") != "complete":
        raise ToolboxError("check_stock returned a tool error; no acceptance")
    value = row.get("structuredContent")
    texts = [
        _json(part["text"]) for part in row.get("content", [])
        if isinstance(part, dict) and part.get("type") == "text"
        and isinstance(part.get("text"), str)
    ]
    if value is None and len(texts) == 1:
        value = texts[0]
    value = _object(value)
    if texts and any(text != value for text in texts):
        raise ToolboxError("check_stock structured and text results disagree")
    stock = value.get("stock")
    if not isinstance(stock, list) or len(stock) != 4:
        raise ToolboxError("check_stock must return all four fixture locations")
    locations = {}
    for item in stock:
        item = _object(item)
        location, qty = item.get("location"), item.get("qty")
        if not isinstance(location, str) or location in locations or type(qty) is not int:
            raise ToolboxError("check_stock returned duplicate or malformed stock facts")
        locations[location] = qty
    try:
        timestamp = datetime.fromisoformat(value["as_of"])
        valid_time = timestamp.utcoffset() == timedelta(0)
    except (ValueError, TypeError, KeyError):
        valid_time = False
    if (
        value.get("part_number") != "SK-P300-02"
        or value.get("description") != "Mechanical seal kit, P-300"
        or type(value.get("unit_price")) not in (int, float) or value["unit_price"] != 412
        or locations != {"TRUCK-12": 0, "TRUCK-15": 1, "DEPOT-A": 0, "DEPOT-B": 4}
        or not valid_time
    ):
        raise ToolboxError("check_stock facts differ from the reviewed SK-P300-02 fixture")


def _negative_auth(session: _Session, endpoint: str, key: str) -> None:
    import httpx
    from mcp.client.session import LATEST_HANDSHAKE_VERSION
    from mcp.types import JSONRPCRequest

    body = JSONRPCRequest(
        jsonrpc="2.0", id=1, method="initialize",
        params={"protocolVersion": LATEST_HANDSHAKE_VERSION, "capabilities": {},
                "clientInfo": {"name": "contoso-toolbox-smoke", "version": "0.1.0"}},
    ).model_dump(by_alias=True, mode="json")
    wrong = "invalid-" + "0" * 43
    if hmac.compare_digest(wrong, key):
        raise ToolboxError("Cannot construct a distinct negative authentication probe")
    for headers in ({}, {"x-api-key": wrong}):
        try:
            with session.client.stream(
                "POST", endpoint, json=body,
                headers={"Accept": "application/json, text/event-stream", **headers},
                timeout=min(10, session.budget.remaining()), follow_redirects=False,
            ) as response:
                if response.status_code != 401:
                    raise ToolboxError(
                        "Direct MCP anonymous/wrong-key probe must return HTTP 401; "
                        "proxy 403, redirects and other responses are not authentication proof"
                    )
            session.budget.remaining()
        except ToolboxError:
            raise
        except (httpx.HTTPError, OSError, ValueError):
            raise ToolboxError("Negative authentication probe failed; diagnostics withheld") from None


async def _mcp_source(
    endpoint: str, headers: dict[str, str], expected: set[str], budget: _Budget, *, stock=False
) -> None:
    try:
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        timeout = min(30, budget.remaining())
        async with (
            asyncio.timeout(budget.remaining()),
            httpx2.AsyncClient(
                headers=headers, timeout=httpx2.Timeout(timeout, read=timeout),
                transport=_mcp_transport(endpoint), trust_env=False, follow_redirects=False,
            ) as client,
            streamable_http_client(
                endpoint, http_client=client, terminate_on_close=False,
                max_sse_event_size=MAX_BYTES,
            ) as (read, write),
            ClientSession(
                read, write, read_timeout_seconds=min(30, budget.remaining())
            ) as mcp,
        ):
            await mcp.initialize()
            _tool_list(await mcp.list_tools(), expected)
            if stock:
                _stock(await mcp.call_tool(
                    "parts___check_stock", {"part_number": "SK-P300-02"},
                    read_timeout_seconds=min(30, budget.remaining()),
                ))
        budget.remaining()
    except ImportError:
        raise ToolboxError("The reviewed MCP 2.3 extra is required; no installation attempted") from None
    except Exception:  # noqa: BLE001 - third-party exception bodies may contain credentials.
        raise ToolboxError(
            "MCP source verification failed or timed out; no partial success, redirect, "
            "network retry or audience fallback. Provider diagnostics withheld."
        ) from None


def _prove_auth(
    session: _Session, endpoints: dict[str, str], key: str, *,
    stock: bool, include_diagnosis: bool = False,
) -> None:
    direct_tools = _direct_tool_names(include_diagnosis)
    box_tools = _box_tool_names(include_diagnosis)
    async def prove():
        for label in APP_NAMES:
            print(f"Verifying direct MCP source: {label}.", flush=True)
            _negative_auth(session, endpoints[label], key)
            await _mcp_source(
                endpoints[label], {"x-api-key": key}, direct_tools[label], session.budget,
            )
            print(f"Direct {label}: exact tools verified; anonymous and wrong key rejected (401).")
        token = _token(AI_SCOPE, session.binding, session.budget)
        print("Verifying all four sources through the Foundry toolbox.", flush=True)
        await _mcp_source(
            _box_url(session.binding, "/mcp"), {"Authorization": "Bearer " + token},
            box_tools, session.budget, stock=stock,
        )

    with _quiet_protocol():
        try:
            asyncio.run(prove())
        except ToolboxError:
            raise
        except Exception:  # noqa: BLE001 - never expose an SDK exception's arbitrary remote body.
            raise ToolboxError("MCP authentication proof failed; provider diagnostics withheld") from None
    print("Toolbox tools/list: " + ", ".join(sorted(box_tools)))
    print("All four sources authenticated; redacted connection credentials proven by live discovery.")


def _plan(session: _Session, *, include_diagnosis: bool = False):
    endpoints = (
        _verify_prerequisites(session, include_diagnosis=True)
        if include_diagnosis else _verify_prerequisites(session)
    )
    payload = _payloads(session.binding, endpoints)
    states = {label: _connection_state(session, label, endpoints[label]) for label in APP_NAMES}
    version = _toolbox_state(session, payload)
    print("Toolbox plan: " + ", ".join(f"mcp-{label}={state}" for label, state in states.items())
          + f"; {TOOLBOX}={'create' if version is None else 'keep-default-' + version}.")
    if "auth-proof-gated" in states.values():
        print("Credentials are not assumed to match: apply/run requires authenticated discovery proof.")
    return endpoints, payload, states, version


def setup_toolbox(
    environment: str = "cfa-dev", *, apply: bool = False, timeout_seconds: int = 600,
    include_diagnosis: bool = False,
) -> int:
    """Plan with reads only; apply creates absent resources, then proves auth with tools/list."""
    if type(apply) is not bool or type(include_diagnosis) is not bool:
        raise ToolboxError("Toolbox apply and diagnosis selection must be booleans")
    budget = _Budget(timeout_seconds)
    binding = _binding(environment, budget)
    try:
        with _Session(binding, budget, apply=apply) as session:
            endpoints, payload, states, version = (
                _plan(session, include_diagnosis=True) if include_diagnosis else _plan(session)
            )
            if not apply:
                print("Plan only: no writes, key reads, MCP requests or tool calls; no live acceptance.")
                return 0
            key = _api_key(binding, budget)
            for label in APP_NAMES:
                current = _connection_state(session, label, endpoints[label], key)
                if current != states[label] and not (
                    states[label] == "auth-proof-gated" and current == "keep"
                ):
                    raise ToolboxError("Connection changed during planning; inspect before retrying")
            for label in APP_NAMES:
                if states[label] != "create":
                    continue
                if _connection_state(session, label, endpoints[label], key) != "create":
                    raise ToolboxError("Connection appeared before creation; inspect before retrying")
                session.json(
                    "PUT", _connection_url(binding, label), scope=ARM_SCOPE,
                    body=_connection_body(endpoints[label], key), headers={"If-None-Match": "*"},
                )
                if _connection_state(session, label, endpoints[label], key) == "create":
                    raise ToolboxError("Created connection was not confirmed; inspect before retrying")
            if version is None:
                if _toolbox_state(session, payload) is not None:
                    raise ToolboxError("Toolbox appeared before creation; inspect before retrying")
                created = session.json(
                    "POST", _box_url(binding, "/versions"), scope=AI_SCOPE, body=payload,
                )
                candidate = created.get("version")
                if not isinstance(candidate, str) or not _version_matches(created, payload, candidate):
                    raise ToolboxError("Created toolbox version is unverifiable; inspect before retrying")
                version = _toolbox_state(session, payload)
                if version != candidate:
                    raise ToolboxError("Created toolbox is not the default; no promotion attempted")
            _prove_auth(
                session, endpoints, key, stock=False,
                **({"include_diagnosis": True} if include_diagnosis else {}),
            )
    except knowledge.KnowledgeError:
        raise ToolboxError("Phase 5 foundation/knowledge verification failed; no recovery write attempted") \
            from None
    print("Toolbox setup and authentication confirmed; stock/cuOpt/J-501 acceptance not claimed.")
    print("Consumer endpoint: " + _box_url(binding, "/mcp"))
    return 0


def smoke_toolbox(
    environment: str = "cfa-dev", *, run: bool = False, timeout_seconds: int = 120,
    include_diagnosis: bool = False,
) -> int:
    """Read-only plan by default; run lists sources and calls only toolbox check_stock."""
    if type(run) is not bool or type(include_diagnosis) is not bool:
        raise ToolboxError("Toolbox run and diagnosis selection must be booleans")
    budget = _Budget(timeout_seconds)
    binding = _binding(environment, budget)
    try:
        with _Session(binding, budget) as session:
            endpoints, _, states, version = (
                _plan(session, include_diagnosis=True) if include_diagnosis else _plan(session)
            )
            if version is None or "create" in states.values():
                raise ToolboxError("Toolbox setup is incomplete; smoke cannot create or repair resources")
            if not run:
                print("Smoke plan only: no key reads, MCP requests or tool calls; use --run explicitly.")
                return 0
            key = _api_key(binding, budget)
            for label in APP_NAMES:
                if _connection_state(session, label, endpoints[label], key) == "create":
                    raise ToolboxError("Connection disappeared before smoke; no repair attempted")
            _prove_auth(
                session, endpoints, key, stock=True,
                **({"include_diagnosis": True} if include_diagnosis else {}),
            )
    except knowledge.KnowledgeError:
        raise ToolboxError("Phase 5 foundation/knowledge verification failed; no recovery write attempted") \
            from None
    print(f"Toolbox smoke PASS: {'ten' if include_diagnosis else 'nine'} tools; "
          "SK-P300-02=$412; stock 0/1/0/4 (truck12/truck15/A/B).")
    print("No paid knowledge, ordering or scheduling call; full AC-6/cuOpt/J-501 remains separate.")
    return 0
