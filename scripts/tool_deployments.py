"""Phase 6 MCP deployment: read-only discovery first, explicit approved apply second.

``deploy_tools()`` prints a sanitized, content-addressed plan. To apply, a human must
approve that exact plan and its costs; pass its ``plan_id`` as ``approved_plan``.
Approval is not inferred from ``apply=True``. GPU inclusion is discovery/plan only.

References:
https://learn.microsoft.com/azure/developer/azure-developer-cli/reference#azd-env-set
https://learn.microsoft.com/azure/developer/azure-developer-cli/manage-environment-variables
https://learn.microsoft.com/azure/storage/common/storage-network-security-limitations
https://learn.microsoft.com/azure/container-apps/gpu-serverless-overview
https://azure.microsoft.com/pricing/details/container-apps/
https://learn.microsoft.com/rest/api/resource-manager/containerapps/container-apps/create-or-update?view=rest-resource-manager-containerapps-2025-01-01

The key is read from the attendee's Key Vault into RAM only. Explicit apply can
create an absent key once. Container Apps receives it in an in-memory HTTPS body.
No foundation, networking, roles, quota, licenses, or GPU resources are changed.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from uuid import UUID

try:
    from .azure_platform import ROOT, PlatformError
except ImportError:
    from azure_platform import ROOT, PlatformError

APP_NAMES = {
    "work-orders": "ca-mcp-work-orders",
    "parts": "ca-mcp-parts",
    "scheduling": "ca-mcp-scheduling",
}
API_VERSION = "2025-01-01"
T4_PROFILE = "Consumption-GPU-NC8as-T4"
CPU = 0.5
MEMORY_GIB = 1
MIN_REPLICAS = 1
MAX_REPLICAS = 2
BUILD_SECONDS = 1800
BUILD_CPUS = 2
RETAIL_URL = "https://prices.azure.com/api/retail/prices"
HUB_TAG_URL = "https://hub.docker.com/v2/repositories/nvidia/cuopt/tags/26.10.0-cu12"
ENV_RESOURCE_TYPES = {
    "AZURE_AI_ACCOUNT_ID": "Microsoft.CognitiveServices/accounts",
    "AZURE_CONTAINER_APPS_ENVIRONMENT_ID": "Microsoft.App/managedEnvironments",
    "AZURE_CONTAINER_REGISTRY_ID": "Microsoft.ContainerRegistry/registries",
    "STORAGE_ACCOUNT_ID": "Microsoft.Storage/storageAccounts",
    "TOOLS_IDENTITY_ID": "Microsoft.ManagedIdentity/userAssignedIdentities",
}
ENV_KEYS = {
    *ENV_RESOURCE_TYPES,
    "AZURE_ENV_NAME",
    "AZURE_SUBSCRIPTION_ID",
    "AZURE_RESOURCE_GROUP",
    "AZURE_LOCATION",
    "AZURE_CONTAINER_REGISTRY_ENDPOINT",
    "STORAGE_TABLE_ENDPOINT",
    "AZURE_AI_PROJECT_ENDPOINT",
}
TOOLS_ENV_KEY = "TOOLS_CONTAINER_APPS_ENVIRONMENT_ID"
CONTEXT_RULES = [
    "**",
    "!pyproject.toml",
    "!src/",
    "!src/**/",
    "!src/**/*.py",
    "!src/diagnosis_cache/demo_config.json",
    "!src/field_agent/instructions.md",
    "!src/field_agent/local_instructions.md",
    "!src/mcp_servers/Dockerfile",
    "!config/",
    "!config/models.json",
    "!data/",
    "!data/seed/",
    "!data/seed/*.csv",
    "**/.*",
    "**/credentials*",
    "**/secrets*",
    "**/outbox/",
    "**/logs/",
    "**/__pycache__/",
]
METERS = {
    "cpu_active": ("Standard vCPU Active Usage", "1 Second"),
    "cpu_idle": ("Standard vCPU Idle Usage", "1 Second"),
    "memory_active": ("Standard Memory Active Usage", "1 GiB Second"),
    "memory_idle": ("Standard Memory Idle Usage", "1 GiB Second"),
    "requests": ("Standard Requests", "1M"),
    "t4": ("Standard NC T4 v3 GPU Usage", "1 Second"),
}


class Deadline:
    def __init__(self, seconds: int):
        if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 1:
            raise PlatformError("timeout_seconds must be a positive integer")
        self.end = time.monotonic() + seconds

    def remaining(self, maximum: float = 60) -> float:
        remaining = self.end - time.monotonic()
        if remaining <= 0:
            raise PlatformError(
                "Tool deployment deadline exceeded; inspect existing operations before retrying"
            )
        return min(maximum, remaining)

    def pause(self) -> None:
        time.sleep(self.remaining(3))


def _command(args: list[str], deadline: Deadline, *, maximum: int = 60) -> str:
    executable = shutil.which(args[0])
    if not executable:
        raise PlatformError(f"Required CLI is missing: {args[0]}")
    environment = os.environ.copy()
    if args[:3] == ["az", "acr", "build"]:
        workspace = ROOT / ".azure" / "acr-work"
        workspace.mkdir(parents=True, exist_ok=True)
        for key in ("TEMP", "TMP", "TMPDIR"):
            environment[key] = str(workspace)
    try:
        result = subprocess.run(
            [executable, *args[1:]],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=deadline.remaining(maximum),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise PlatformError(
            f"{args[0]} operation failed/timed out; state is unknown, inspect before retrying"
        ) from None
    if result.returncode:
        # CLI output may contain environment values or an HTTP request body.
        raise PlatformError(
            f"{args[0]} operation failed (exit {result.returncode}); output withheld"
        )
    if args[:3] == ["az", "acr", "build"] and "--no-wait" in args:
        queued = re.search(
            r"(?:^|\n)(?:WARNING:\s*)?Queued a build with ID:\s*([A-Za-z0-9-]+)\s*(?:\r?\n|$)",
            result.stderr or "",
        )
        if queued:
            return json.dumps({"runId": queued[1]})
    return result.stdout or ""


def _az(args: list[str], deadline: Deadline, subscription: str) -> object:
    output = _command(
        [
            "az",
            *args,
            "--subscription",
            subscription,
            "--output",
            "json",
        ],
        deadline,
    )
    try:
        return json.loads(output)
    except ValueError:
        raise PlatformError("Azure CLI returned invalid JSON; output withheld") from None


def _env_path(environment: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}", environment):
        raise PlatformError("Environment name must be 1-24 lowercase letters, digits or hyphens")
    path = ROOT / ".azure" / environment / ".env"
    if not path.is_file() or any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
        raise PlatformError("An existing non-symlink azd environment is required")
    return path


def _read_values(path: Path, keys: set[str]) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key, separator, raw = line.partition("=")
        if separator and key in keys:
            if key in values:
                raise PlatformError(f"Duplicate azd variable: {key}")
            try:
                parsed = shlex.split(raw, comments=False, posix=True)
            except ValueError:
                raise PlatformError(f"Malformed azd variable: {key}") from None
            if len(parsed) != 1:
                raise PlatformError(f"Expected a single azd value: {key}")
            values[key] = parsed[0]
    return values


def _environment(environment: str, deadline: Deadline) -> dict[str, str]:
    values = _read_values(_env_path(environment), ENV_KEYS | {TOOLS_ENV_KEY})
    missing = ENV_KEYS - values.keys()
    if missing:
        raise PlatformError("Missing azd bindings: " + ", ".join(sorted(missing)))
    if values["AZURE_ENV_NAME"] != environment or values["AZURE_LOCATION"] != "westus3":
        raise PlatformError("Environment/region differs from the West US 3 plan")
    try:
        UUID(values["AZURE_SUBSCRIPTION_ID"])
    except ValueError:
        raise PlatformError("Invalid azd subscription") from None
    group = values["AZURE_RESOURCE_GROUP"]
    if not re.fullmatch(r"[\w.-]{1,90}", group):
        raise PlatformError("Invalid azd resource group")
    if group != "rg-" + environment:
        raise PlatformError("Resource group differs from the selected environment")
    prefix = f"/subscriptions/{values['AZURE_SUBSCRIPTION_ID']}/resourceGroups/{group}/providers/"
    for key, resource_type in ENV_RESOURCE_TYPES.items():
        expected = prefix + resource_type + "/"
        resource_id = values[key]
        if not resource_id.lower().startswith(expected.lower()) or not re.fullmatch(
            r"[a-zA-Z0-9._-]+", resource_id[len(expected) :]
        ):
            raise PlatformError(f"{key} is outside the azd foundation scope/type")
    account_name = values["AZURE_AI_ACCOUNT_ID"].rsplit("/", 1)[-1]
    if values["AZURE_AI_PROJECT_ENDPOINT"].rstrip("/") != (
        f"https://{account_name}.services.ai.azure.com/api/projects/field"
    ):
        raise PlatformError("Diagnosis endpoint differs from the selected field project")
    if TOOLS_ENV_KEY in values:
        expected = prefix + "Microsoft.App/managedEnvironments/"
        selected = values[TOOLS_ENV_KEY]
        if not selected.lower().startswith(expected.lower()) or not re.fullmatch(
            r"[a-zA-Z0-9._-]+", selected[len(expected):]
        ):
            raise PlatformError("Tools environment is outside the exact subscription/group/type")
        # Select locally; the persisted foundation output remains unchanged.
        values["AZURE_CONTAINER_APPS_ENVIRONMENT_ID"] = selected
    try:
        account = json.loads(_command(["az", "account", "show", "--output", "json"], deadline))
    except ValueError:
        raise PlatformError("Active Azure subscription metadata is invalid") from None
    if account.get("id") != values["AZURE_SUBSCRIPTION_ID"] or account.get("state") != "Enabled":
        raise PlatformError("Azure subscription is not the bound enabled subscription")
    return values


def _resource(resource_id: str, values: dict, deadline: Deadline) -> dict:
    result = _az(
        ["resource", "show", "--ids", resource_id], deadline, values["AZURE_SUBSCRIPTION_ID"]
    )
    if not isinstance(result, dict):
        raise PlatformError("Resource metadata is not an object")
    tags = result.get("tags", {})
    if (
        result.get("id", "").lower() != resource_id.lower()
        or "".join(result.get("location", "").split()).lower() != values["AZURE_LOCATION"]
        or tags.get("demo") != "contoso-field-agent"
        or tags.get("azd-env-name") != values["AZURE_ENV_NAME"]
    ):
        raise PlatformError("Resource ID, region or ownership tags conflict with azd bindings")
    if result.get("properties", {}).get("provisioningState", "Succeeded") != "Succeeded":
        raise PlatformError("Foundation resource is not in Succeeded state")
    return result


def _context_files() -> list[Path]:
    paths = [ROOT / "pyproject.toml", ROOT / "src" / "mcp_servers" / "Dockerfile"]
    paths += [
        ROOT / "config" / "models.json",
        ROOT / "src" / "diagnosis_cache" / "demo_config.json",
        ROOT / "src" / "field_agent" / "instructions.md",
        ROOT / "src" / "field_agent" / "local_instructions.md",
    ]
    paths += list((ROOT / "src").rglob("*.py"))
    paths += list((ROOT / "data" / "seed").glob("*.csv"))
    allowed = []
    for path in sorted(set(paths)):
        parts = path.relative_to(ROOT).parts
        if any(
            part.startswith((".", "credentials", "secrets"))
            or part in {"outbox", "logs", "__pycache__"}
            for part in parts
        ):
            continue
        if any(p.is_symlink() for p in (path, *path.parents) if p != ROOT.parent):
            raise PlatformError("Build context must not contain symlinks")
        if not path.is_file():
            raise PlatformError("A required build input is missing")
        allowed.append(path)
    if not (ROOT / "data" / "seed").is_dir():
        raise PlatformError("The deterministic seed fixture is missing")
    return allowed


def _context_inputs() -> dict[Path, bytes]:
    # Upload only these files and a generated ignore policy, never the workspace itself.
    return {
        Path(".dockerignore"): ("\n".join(CONTEXT_RULES) + "\n").encode("utf-8"),
        **{path.relative_to(ROOT): path.read_bytes() for path in _context_files()},
    }


def _context_digest() -> str:
    digest = hashlib.sha256()
    for relative, data in _context_inputs().items():
        digest.update(relative.as_posix().encode())
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def _get_json(url: str, deadline: Deadline, *, params: dict | None = None) -> dict:
    import httpx

    try:
        with httpx.Client(timeout=deadline.remaining(30), follow_redirects=False) as client:
            response = client.get(url, params=params)
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError):
        raise PlatformError(
            "Read-only public metadata discovery failed; no mutations attempted"
        ) from None


def _price_rows(service: str, region: str, deadline: Deadline) -> list[dict]:
    query = f"serviceName eq '{service}' and armRegionName eq '{region}' and type eq 'Consumption'"
    response = _get_json(RETAIL_URL, deadline, params={"$filter": query, "currencyCode": "'USD'"})
    rows = response.get("Items", [])
    for _ in range(5):
        next_page = response.get("NextPageLink")
        if not next_page:
            return rows
        if not next_page.startswith(RETAIL_URL + "?"):
            raise PlatformError("Unexpected retail pricing continuation URL")
        response = _get_json(next_page, deadline)
        rows.extend(response.get("Items", []))
    raise PlatformError("Retail pricing exceeded its bounded page count")


def _prices(region: str, deadline: Deadline, *, include_gpu: bool = False) -> dict:
    rows = _price_rows("Azure Container Apps", region, deadline)
    prices = {}
    for key, (meter, unit) in METERS.items():
        if key == "t4" and not include_gpu:
            continue
        matches = [
            r
            for r in rows
            if r.get("meterName") == meter
            and r.get("skuName") == "Standard"
            and r.get("unitOfMeasure") == unit
            and r.get("currencyCode") == "USD"
            and r.get("isPrimaryMeterRegion") is True
            and r.get("retailPrice", 0) > 0
        ]
        if len(matches) != 1:
            raise PlatformError(f"Retail rate is missing or ambiguous: {meter}")
        row = matches[0]
        prices[key] = {
            "usd": row["retailPrice"],
            "unit": unit,
            "meter_id": row["meterId"],
            "effective_start": row["effectiveStartDate"],
        }
    rows = _price_rows("Container Registry", region, deadline)
    matches = [
        r
        for r in rows
        if r.get("meterName") == "Task vCPU Duration"
        and r.get("skuName") == "Basic"
        and r.get("unitOfMeasure") == "1 Second"
        and r.get("currencyCode") == "USD"
        and r.get("retailPrice", 0) > 0
    ]
    if len(matches) != 1:
        raise PlatformError("Basic ACR task paid rate is missing or ambiguous")
    prices["build_cpu_second"] = {
        "usd": matches[0]["retailPrice"],
        "unit": "1 Second",
        "meter_id": matches[0]["meterId"],
        "effective_start": matches[0]["effectiveStartDate"],
    }
    return prices


def _costs(prices: dict) -> dict:
    rate = {k: v["usd"] for k, v in prices.items()}
    if any(
        not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0 for v in rate.values()
    ):
        raise PlatformError("Invalid retail rate")
    active = len(APP_NAMES) * (CPU * rate["cpu_active"] + MEMORY_GIB * rate["memory_active"])
    idle = len(APP_NAMES) * (CPU * rate["cpu_idle"] + MEMORY_GIB * rate["memory_idle"])
    return {
        "currency": "USD",
        "free_grants_assumed": False,
        "mcp_min_replicas_idle_per_day": round(idle * 86400, 6),
        "mcp_min_replicas_active_per_day": round(active * 86400, 6),
        "mcp_max_replicas_active_per_day": round(active * MAX_REPLICAS * 86400, 6),
        "mcp_min_replicas_active_730_hours": round(active * 730 * 3600, 6),
        "requests_per_million": rate["requests"],
        "one_acr_build_estimated_compute_2_vcpus": round(
            BUILD_CPUS * BUILD_SECONDS * rate["build_cpu_second"], 6
        ),
        "build_cpu_assumption": (
            "2 vCPUs for estimating only; installed az acr build exposes no --cpu flag. "
            "Service-default allocation is not a spending cap."
        ),
        "excluded_variable_costs": [
            "ACR image storage/egress",
            "Container Apps ingress/egress",
            "Log Analytics ingestion/retention",
            "Storage transactions",
            "existing foundation charges",
            "taxes",
        ],
        "note": "Compute estimates, not a total bill or a spending cap; requests are unbounded.",
        "source": RETAIL_URL,
        "gpu_billing_source": "https://azure.microsoft.com/pricing/details/container-apps/",
    }


def _quota(rows: object, name: str) -> dict:
    items = rows.get("value", []) if isinstance(rows, dict) else rows
    matches = [r for r in items if r.get("name", {}).get("value") == name]
    if len(matches) != 1:
        raise PlatformError(f"Missing/ambiguous quota evidence: {name}")
    row = matches[0]
    current = row.get("currentValue", row.get("usage"))
    limit = row.get("limit")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (current, limit)):
        raise PlatformError(f"Invalid quota evidence: {name}")
    return {"used": current, "limit": limit, "available": limit - current}


def _network_gate(storage: dict, environment: dict, values: dict, deadline: Deadline) -> dict:
    props = storage["properties"]
    acls = props.get("networkAcls", {})
    subnet = environment["properties"].get("vnetConfiguration") or {}
    subnet_id = subnet.get("infrastructureSubnetId")
    evidence = {
        "storage_public_network": props.get("publicNetworkAccess"),
        "storage_default_action": acls.get("defaultAction"),
        "aca_vnet_integrated": bool(subnet_id),
        "same_region_ip_rules_are_not_a_solution": True,
        "managed_identity_does_not_bypass_firewall": True,
        "source": "https://learn.microsoft.com/azure/storage/common/storage-network-security-limitations",
    }
    if acls.get("defaultAction") != "Deny":
        return {
            **evidence, "passed": False,
            "reason": "Storage must retain the approved selected-network/default-deny policy.",
            "human_choices": ["Restore the approved restricted policy before deployment."],
        }
    allowed = [
        r.get("id", "").lower()
        for r in acls.get("virtualNetworkRules", [])
        if r.get("action") == "Allow" and r.get("state") == "Succeeded"
    ]
    if props.get("publicNetworkAccess") == "Enabled" and subnet_id and subnet_id.lower() in allowed:
        subnet_props = _az(
            ["resource", "show", "--ids", subnet_id], deadline, values["AZURE_SUBSCRIPTION_ID"]
        ).get("properties", {})
        endpoints = subnet_props.get("serviceEndpoints", [])
        if any(
            e.get("service") in {"Microsoft.Storage", "Microsoft.Storage.Global"}
            and e.get("provisioningState") == "Succeeded"
            for e in endpoints
        ):
            return {**evidence, "passed": True, "path": "existing allowed Storage service endpoint"}
    return {
        **evidence,
        "passed": False,
        "reason": "No verified ACA-to-Table network path. Developer/Search access is not ACA access.",
        "human_choices": [
            (
                "Separately approve and engineer a VNet-integrated ACA environment with an allowed "
                "Storage service-endpoint subnet, then rebind azd and rerun discovery."
            ),
            (
                "Separately approve private Table endpoint routing/DNS plus a runtime reachability "
                "verification design (not supported by this deployer)."
            ),
        ],
    }


def _app_id(values: dict, name: str) -> str:
    return (
        f"/subscriptions/{values['AZURE_SUBSCRIPTION_ID']}/resourceGroups/"
        f"{values['AZURE_RESOURCE_GROUP']}/providers/Microsoft.App/containerApps/{name}"
    )


def _existing_app(app: dict, values: dict, server: str, host: str) -> str:
    name = APP_NAMES[server]
    props = app.get("properties", {})
    configuration = props.get("configuration", {})
    template = props.get("template", {})
    containers = template.get("containers", [])
    identities = app.get("identity", {}).get("userAssignedIdentities", {})
    registry = configuration.get("registries", [])
    ingress = configuration.get("ingress", {})
    scale = template.get("scale", {})
    tags = app.get("tags", {})
    identity = values["TOOLS_IDENTITY_ID"].lower()
    if (
        app.get("id", "").lower() != _app_id(values, name).lower()
        or tags.get("demo") != "contoso-field-agent"
        or tags.get("azd-env-name") != values["AZURE_ENV_NAME"]
        or tags.get("cfa-component") != f"mcp-{server}"
        or (props.get("environmentId") or props.get("managedEnvironmentId", "")).lower()
        != values["AZURE_CONTAINER_APPS_ENVIRONMENT_ID"].lower()
        or props.get("workloadProfileName") != "Consumption"
        or props.get("provisioningState") != "Succeeded"
        or configuration.get("activeRevisionsMode") != "Single"
        or app.get("identity", {}).get("type") != "UserAssigned"
        or {i.lower() for i in identities} != {identity}
        or len(registry) != 1
        or registry[0].get("identity", "").lower() != identity
        or registry[0].get("server") != values["AZURE_CONTAINER_REGISTRY_ENDPOINT"]
        or registry[0].get("passwordSecretRef")
        or ingress.get("external") is not True
        or ingress.get("targetPort") != 8080
        or ingress.get("allowInsecure") is not False
        or ingress.get("fqdn") != host
        or scale.get("minReplicas") != MIN_REPLICAS
        or scale.get("maxReplicas") != MAX_REPLICAS
        or len(containers) != 1
    ):
        raise PlatformError(f"Existing app conflicts with the exact owned plan: {name}")
    container = containers[0]
    env = {e["name"]: e for e in container.get("env", [])}
    secret = env.get("MCP_API_KEY", {})
    if secret.get("secretRef") == "mcp-api-key" and secret.get("value") in (None, ""):
        # Azure CLI updates materialize an unset secret-backed value as "".
        env["MCP_API_KEY"] = {key: value for key, value in secret.items() if key != "value"}
    expected = _runtime_environment(values, server, host)
    repair = server == "work-orders" and env.get("MCP_SERVER") == {
        "name": "MCP_SERVER", "value": "work-orders",
    }
    if repair:
        expected = [
            {"name": "MCP_SERVER", "value": "work-orders"} if e["name"] == "MCP_SERVER" else e
            for e in expected
        ]
    image_prefix = values["AZURE_CONTAINER_REGISTRY_ENDPOINT"] + "/contoso-mcp@sha256:"
    if (
        not re.fullmatch(re.escape(image_prefix) + r"[0-9a-f]{64}", container.get("image", ""))
        or container.get("resources", {}).get("cpu") != CPU
        or container.get("resources", {}).get("memory") != f"{MEMORY_GIB}Gi"
        or env != {e["name"]: e for e in expected}
        or {s.get("name") for s in configuration.get("secrets", [])} != {"mcp-api-key"}
    ):
        raise PlatformError(f"Existing app runtime/image/secret configuration conflicts: {name}")
    return "repair-startup" if repair else "update"


def _discover(values: dict, deadline: Deadline, include_gpu: bool) -> dict:
    resources = {key: _resource(values[key], values, deadline) for key in ENV_RESOURCE_TYPES}
    storage = resources["STORAGE_ACCOUNT_ID"]
    environment = resources["AZURE_CONTAINER_APPS_ENVIRONMENT_ID"]
    identity = resources["TOOLS_IDENTITY_ID"]["properties"]
    registry = resources["AZURE_CONTAINER_REGISTRY_ID"]
    table_endpoint = storage["properties"].get("primaryEndpoints", {}).get("table")
    if (
        table_endpoint != values["STORAGE_TABLE_ENDPOINT"]
        or table_endpoint != f"https://{storage['name']}.table.core.windows.net/"
        or registry["properties"].get("loginServer") != values["AZURE_CONTAINER_REGISTRY_ENDPOINT"]
        or registry["properties"].get("adminUserEnabled") is not False
        or registry["properties"].get("roleAssignmentMode") != "LegacyRegistryPermissions"
        or registry.get("sku", {}).get("name") != "Basic"
        or storage["properties"].get("allowSharedKeyAccess") is not False
    ):
        raise PlatformError("Registry/Table bindings or keyless foundation settings conflict")
    for key in ("clientId", "principalId"):
        try:
            UUID(identity[key])
        except (KeyError, ValueError):
            raise PlatformError("Tools managed identity metadata is incomplete") from None
    subscription = values["AZURE_SUBSCRIPTION_ID"]
    roles = _az(
        [
            "role",
            "assignment",
            "list",
            "--assignee-object-id",
            identity["principalId"],
            "--all",
            "--fill-principal-name",
            "false",
            "--fill-role-definition-name",
            "false",
        ],
        deadline,
        subscription,
    )
    for scope, role in (
        (values["AZURE_CONTAINER_REGISTRY_ID"], "7f951dda-4ed3-4680-a7ca-43fe172d538d"),
        (values["STORAGE_ACCOUNT_ID"], "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3"),
        (values["AZURE_AI_ACCOUNT_ID"] + "/projects/field", "53ca6127-db72-4b80-b1b0-d745d6d5456d"),
    ):
        if not any(
            r.get("scope", "").lower() == scope.lower()
            and r.get("principalId", "").lower() == identity["principalId"].lower()
            and r.get("roleDefinitionId", "").lower().endswith("/" + role)
            and not r.get("condition")
            for r in roles
        ):
            raise PlatformError(
                "Tools UAMI needs exact scoped AcrPull, Table Contributor and project Foundry User roles"
            )
    profiles = _az(
        [
            "containerapp",
            "env",
            "workload-profile",
            "list-supported",
            "--location",
            values["AZURE_LOCATION"],
        ],
        deadline,
        subscription,
    )
    configured = environment["properties"].get("workloadProfiles", [])
    if not any(
        p.get("name") == "Consumption" and p.get("workloadProfileType") == "Consumption"
        for p in configured
    ) or not any(p.get("name") == "Consumption" for p in profiles):
        raise PlatformError("Consumption profile is not configured and region-supported")
    usage = _az(
        [
            "containerapp",
            "env",
            "list-usages",
            "--ids",
            values["AZURE_CONTAINER_APPS_ENVIRONMENT_ID"],
        ],
        deadline,
        subscription,
    )
    regional = _az(
        ["containerapp", "list-usages", "--location", values["AZURE_LOCATION"]],
        deadline,
        subscription,
    )
    domain = environment["properties"].get("defaultDomain", "")
    if not re.fullmatch(r"[a-z0-9-]+\.westus3\.azurecontainerapps\.io", domain):
        raise PlatformError("Unexpected Container Apps environment DNS domain")
    apps = _az(
        ["containerapp", "list", "--resource-group", values["AZURE_RESOURCE_GROUP"]],
        deadline,
        subscription,
    )
    app_plans = []
    for server, name in APP_NAMES.items():
        host = f"{name}.{domain}"
        matches = [app for app in apps if app.get("name", "").lower() == name.lower()]
        if len(matches) > 1:
            raise PlatformError("Ambiguous existing Container App")
        operation = _existing_app(matches[0], values, server, host) if matches else "create"
        app_plans.append(
            {
                "name": name,
                "server": server,
                "host": host,
                "url": f"https://{host}/mcp",
                "operation": operation,
                "cpu": CPU,
                "memory_gib": MEMORY_GIB,
                "min_replicas": MIN_REPLICAS,
                "max_replicas": MAX_REPLICAS,
                "profile": "Consumption",
                "external_https": True,
                "port": 8080,
                "authentication": "x-api-key, required",
                "runtime_environment": _runtime_environment(values, server, host),
            }
        )
    quota = _quota(usage, "ManagedEnvironmentConsumptionCores")
    # Existing app allocation is already reflected in quota usage; require full headroom
    # conservatively rather than silently overcommitting during rolling revisions.
    required_cores = len(APP_NAMES) * MAX_REPLICAS * CPU
    blockers = []
    if quota["available"] < required_cores:
        blockers.append("Insufficient Consumption core quota; no quota request is made")
    network = _network_gate(storage, environment, values, deadline)
    if not network["passed"]:
        blockers.append(network["reason"])
    prices = _prices(values["AZURE_LOCATION"], deadline, include_gpu=include_gpu)
    context_hash = _context_digest()
    plan = {
        "schema": 1,
        "environment": values["AZURE_ENV_NAME"],
        "bindings": values,
        "mode": "read-only plan",
        "apps": app_plans,
        "identity": {"id": values["TOOLS_IDENTITY_ID"], "client_id": identity["clientId"]},
        "network_gate": network,
        "consumption_quota": quota,
        "quota_max_cores_required": required_cores,
        "region_environment_quota": _quota(regional, "ManagedEnvironmentCount"),
        "image": {
            "context_sha256": context_hash,
            "platform": "linux/amd64",
            "tag": "contoso-mcp:cfa-" + context_hash,
            "deployment_reference": "resolved immutable sha256 digest, never a mutable tag",
            "build_cpus_estimation_assumption": BUILD_CPUS,
            "build_timeout_seconds": BUILD_SECONDS,
        },
        "prices": prices,
        "cost_estimate": _costs(prices),
        "blockers": blockers,
        "approval": "Human approves this exact plan ID, resource/replica bounds and cost estimate; "
        "apply=True alone is not approval. Replan after any network or source change.",
        "gpu": {"included": False, "automatic": False},
    }
    if include_gpu:
        supported = [p for p in profiles if p.get("name") == T4_PROFILE]
        t4 = _quota(usage, "ManagedEnvironmentConsumptionT4Gpus")
        tag = _get_json(HUB_TAG_URL, deadline)
        images = [
            i
            for i in tag.get("images", [])
            if i.get("os") == "linux"
            and i.get("architecture") == "amd64"
            and i.get("status") == "active"
        ]
        if len(images) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", images[0]["digest"]):
            raise PlatformError("Public cuOpt 26.10.0-cu12 linux/amd64 image is unverified")
        plan["gpu"] = {
            "included": True,
            "plan_only": True,
            "automatic": False,
            "name": "ca-cuopt",
            "profile": T4_PROFILE,
            "profile_name": "gpu-t4",
            "configured": any(
                p.get("name") == "gpu-t4" and p.get("workloadProfileType") == T4_PROFILE
                for p in configured
            ),
            "region_advertised_profile": supported,
            "quota": t4,
            "capacity_note": "Regional support and quota are not an allocation/capacity guarantee.",
            "cpu": 8,
            "memory_gib": 56,
            "gpus": 1,
            "min_replicas": 0,
            "max_replicas": 1,
            "ingress": "internal",
            "port": 5000,
            "health_path": "/cuopt/health",
            "health_window_seconds": 120,
            "solver_time_limit_seconds": 2,
            "solver_client_window_seconds": 10,
            "source": "docker.io/nvidia/cuopt@" + images[0]["digest"],
            "tag_evidence": HUB_TAG_URL,
            "licenses": {
                "source_license": "Apache-2.0; does not establish all container component terms",
                "source": "https://docs.nvidia.com/cuopt/user-guide/latest/license.html",
                "ngc_subscription_path_not_public_dockerhub_entitlement": "https://docs.nvidia.com/cuopt/user-guide/latest/cuopt-server/quick-start.html",
                "human_review_required": True,
                "terms_accepted": False,
            },
            "h4_choices": [
                "CPU-only MCP now with honest OR-Tools scheduling fallback.",
                (
                    "Separately approve exact T4 image/digest, container/component licenses, "
                    "8 vCPU/56 GiB, min0/max1 and per-hour cost; parent coordinates GPU execution."
                ),
                "Defer GPU; no import, profile allocation, capacity request or license acceptance.",
            ],
        }
    plan["plan_id"] = hashlib.sha256(
        json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return plan


def _key(environment: str, deadline: Deadline, *, allow_create: bool) -> str:
    from scripts.demo_secrets import get_mcp_key

    deadline.remaining()
    key = get_mcp_key(environment, create=allow_create)
    deadline.remaining()
    return key


def _build(plan: dict, values: dict, deadline: Deadline) -> str:
    if _context_digest() != plan["image"]["context_sha256"]:
        raise PlatformError("Build context changed after approval")
    subscription = values["AZURE_SUBSCRIPTION_ID"]
    registry = values["AZURE_CONTAINER_REGISTRY_ID"].rsplit("/", 1)[1]
    tag = plan["image"]["tag"]
    rows = _az(["acr", "repository", "list", "--name", registry], deadline, subscription)
    exists = False
    if "contoso-mcp" in rows:
        tags = _az(
            ["acr", "repository", "show-tags", "--name", registry, "--repository", "contoso-mcp"],
            deadline,
            subscription,
        )
        exists = tag.split(":", 1)[1] in tags
    if not exists:
        stage = _stage_context(plan, values["AZURE_ENV_NAME"])
        output = _command(
            [
                "az",
                "acr",
                "build",
                "--registry",
                registry,
                "--subscription",
                subscription,
                "--platform",
                "linux/amd64",
                "--image",
                tag,
                "--file",
                str(stage / "src" / "mcp_servers" / "Dockerfile"),
                "--timeout",
                str(BUILD_SECONDS),
                "--no-wait",
                "--no-logs",
                "--output",
                "json",
                str(stage),
            ],
            deadline,
        )
        try:
            run = json.loads(output)
            run_id = run["runId"]
            if not re.fullmatch(r"[a-zA-Z0-9-]+", run_id):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise PlatformError(
                "Build submission state unknown; inspect ACR runs before retrying"
            ) from None
        previous_status = None
        while True:
            run = _az(
                ["acr", "task", "show-run", "--registry", registry, "--run-id", run_id],
                deadline,
                subscription,
            )
            status = run.get("status")
            if status != previous_status:
                print(f"ACR build {run_id}: {status}", flush=True)
                previous_status = status
            if status == "Succeeded":
                break
            if status not in {"Queued", "Started", "Running"}:
                raise PlatformError("ACR build did not succeed; inspect its run, do not auto-retry")
            deadline.pause()
    image = _az(
        ["acr", "repository", "show", "--name", registry, "--image", tag], deadline, subscription
    )
    digest = image.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise PlatformError("ACR returned no valid immutable image digest")
    manifest = _az(
        ["acr", "repository", "show", "--name", registry, "--image", "contoso-mcp@" + digest],
        deadline,
        subscription,
    )
    if (
        manifest.get("digest") != digest
    ):
        raise PlatformError("ACR immutable image digest differs from the built tag")
    # Repository metadata omits platform fields in current ACR APIs. A successful
    # build receipt binds the requested platform to this exact published digest.
    runs = _az(
        ["acr", "task", "list-runs", "--registry", registry, "--image", tag],
        deadline,
        subscription,
    )
    if not isinstance(runs, list) or not any(
        isinstance(run, dict)
        and run.get("status") == "Succeeded"
        and isinstance(run.get("platform"), dict)
        and run["platform"].get("os") == "linux"
        and run["platform"].get("architecture") == "amd64"
        and any(
            isinstance(image, dict)
            and image.get("repository") == "contoso-mcp"
            and image.get("tag") == tag.split(":", 1)[1]
            and image.get("digest") == digest
            for image in (run.get("outputImages") or [])
        )
        for run in runs
    ):
        raise PlatformError("ACR image architecture/OS has no matching successful build receipt")
    return values["AZURE_CONTAINER_REGISTRY_ENDPOINT"] + "/contoso-mcp@" + digest


def _stage_context(plan: dict, environment: str) -> Path:
    """ACR's directory-negation matching differs from Docker's; stage an allowlist."""
    stage = _env_path(environment).parent / (
        "build-context-" + plan["image"]["context_sha256"][:16]
    )
    files = _context_inputs()
    expected = set(files)
    if stage.exists():
        actual = {p.relative_to(stage) for p in stage.rglob("*") if p.is_file()}
        if actual != expected:
            raise PlatformError("Existing staged context has unexpected files; refusing upload")
    digest = hashlib.sha256()
    for relative, data in files.items():
        digest.update(relative.as_posix().encode())
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
        destination = stage / relative
        if any(p.is_symlink() for p in (destination, *destination.parents)):
            raise PlatformError("Staged build context must not contain symlinks")
        if destination.exists():
            if destination.read_bytes() != data:
                raise PlatformError("Existing staged build input differs; refusing overwrite")
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as file:
                file.write(data)
    if digest.hexdigest() != plan["image"]["context_sha256"]:
        raise PlatformError("Source changed during staging; no context uploaded")
    return stage


def _runtime_environment(values: dict, server: str, host: str) -> list[dict]:
    settings = {
        "MCP_SERVER": server.replace("-", "_"),
        "HOST": "0.0.0.0",
        "PORT": "8080",
        "DATA_BACKEND": "tables",
        "WRITE_MODE": "execute",
        "MCP_REQUIRE_KEY": "1",
        "MCP_ALLOWED_HOSTS": host,
        "STORAGE_TABLE_ENDPOINT": values["STORAGE_TABLE_ENDPOINT"],
        "AZURE_CLIENT_ID": values["TOOLS_IDENTITY_CLIENT_ID"],
        "SCHEDULER": "ortools",
    }
    if server == "work-orders":
        settings.update({
            "MCP_DIAGNOSIS_ENABLED": "1",
            "AZURE_AI_PROJECT_ENDPOINT": values["AZURE_AI_PROJECT_ENDPOINT"],
            "ROUTER_DEPLOYMENT": "model-router",
        })
    return [
        *({"name": k, "value": v} for k, v in settings.items()),
        {"name": "MCP_API_KEY", "secretRef": "mcp-api-key"},
    ]


def _body(values: dict, app: dict, image: str, key: str) -> dict:
    return {
        "location": values["AZURE_LOCATION"],
        "tags": {
            "demo": "contoso-field-agent",
            "azd-env-name": values["AZURE_ENV_NAME"],
            "cfa-component": "mcp-" + app["server"],
        },
        "identity": {
            "type": "UserAssigned",
            "userAssignedIdentities": {values["TOOLS_IDENTITY_ID"]: {}},
        },
        "properties": {
            "environmentId": values["AZURE_CONTAINER_APPS_ENVIRONMENT_ID"],
            "workloadProfileName": "Consumption",
            "configuration": {
                "activeRevisionsMode": "Single",
                "ingress": {
                    "external": True,
                    "targetPort": 8080,
                    "transport": "auto",
                    "allowInsecure": False,
                },
                "registries": [
                    {
                        "server": values["AZURE_CONTAINER_REGISTRY_ENDPOINT"],
                        "identity": values["TOOLS_IDENTITY_ID"],
                    }
                ],
                "secrets": [{"name": "mcp-api-key", "value": key}],
            },
            "template": {
                "containers": [
                    {
                        "name": "mcp",
                        "image": image,
                        "resources": {"cpu": CPU, "memory": f"{MEMORY_GIB}Gi"},
                        "env": _runtime_environment(values, app["server"], app["host"]),
                        "probes": [
                            {
                                "type": "Startup",
                                "tcpSocket": {"port": 8080},
                                "periodSeconds": 5,
                                "timeoutSeconds": 2,
                                "failureThreshold": 24,
                            },
                            {
                                "type": "Readiness",
                                "tcpSocket": {"port": 8080},
                                "periodSeconds": 5,
                                "timeoutSeconds": 2,
                                "failureThreshold": 3,
                            },
                            {
                                "type": "Liveness",
                                "tcpSocket": {"port": 8080},
                                "periodSeconds": 10,
                                "timeoutSeconds": 2,
                                "failureThreshold": 3,
                            },
                        ],
                    }
                ],
                "scale": {
                    "minReplicas": MIN_REPLICAS,
                    "maxReplicas": MAX_REPLICAS,
                    "rules": [
                        {
                            "name": "http",
                            "http": {
                                "metadata": {"concurrentRequests": "10"},
                            },
                        }
                    ],
                },
            },
        },
    }


def _put_app(resource_id: str, body: dict, values: dict, deadline: Deadline) -> None:
    import httpx
    from azure.core.exceptions import ClientAuthenticationError
    from azure.identity import AzureCliCredential

    credential = AzureCliCredential(
        subscription=values["AZURE_SUBSCRIPTION_ID"],
        process_timeout=max(1, math.ceil(deadline.remaining(30))),
    )
    try:
        token = credential.get_token("https://management.azure.com/.default").token
        with httpx.Client(timeout=deadline.remaining(60), follow_redirects=False) as client:
            response = client.put(
                "https://management.azure.com" + resource_id,
                params={"api-version": API_VERSION},
                json=body,
                headers={"Authorization": "Bearer " + token},
            )
            if response.status_code not in {200, 201, 202}:
                raise PlatformError(
                    f"Container App apply returned HTTP {response.status_code}; output withheld"
                )
    except httpx.HTTPError:
        raise PlatformError(
            "Container App apply state unknown; inspect Azure before retrying"
        ) from None
    except PlatformError:
        raise
    except ClientAuthenticationError:
        raise PlatformError("Azure CLI credential failed; no sign-in attempted") from None
    finally:
        credential.close()


def _wait_app(resource_id: str, values: dict, deadline: Deadline) -> dict:
    previous_state = None
    while True:
        app = _az(
            ["resource", "show", "--ids", resource_id, "--api-version", API_VERSION],
            deadline,
            values["AZURE_SUBSCRIPTION_ID"],
        )
        props = app.get("properties", {})
        state = props.get("provisioningState")
        if state != previous_state:
            print(f"Container App {resource_id.rsplit('/', 1)[1]}: {state}", flush=True)
            previous_state = state
        if state in {"Failed", "Canceled", "Cancelled", "Deleting"}:
            raise PlatformError("Container App deployment failed; no mutation retried")
        if (
            state == "Succeeded"
            and props.get("runningStatus") == "Running"
            and props.get("latestRevisionName")
            and props.get("latestReadyRevisionName") == props["latestRevisionName"]
        ):
            revisions = _az(
                [
                    "containerapp", "revision", "list",
                    "--name", resource_id.rsplit("/", 1)[1],
                    "--resource-group", values["AZURE_RESOURCE_GROUP"],
                ],
                deadline,
                values["AZURE_SUBSCRIPTION_ID"],
            )
            if not isinstance(revisions, list):
                raise PlatformError("Container App revision health metadata is incomplete")
            latest = [r for r in revisions if r.get("name") == props["latestRevisionName"]]
            if len(latest) > 1:
                raise PlatformError("Container App latest revision is ambiguous")
            if latest and latest[0].get("properties", {}).get("healthState") == "Healthy":
                return app
        deadline.pause()


def _verify_auth(url: str, key: str, deadline: Deadline) -> None:
    import httpx
    from mcp.client.session import LATEST_HANDSHAKE_VERSION

    protocol = LATEST_HANDSHAKE_VERSION
    try:
        with httpx.Client(timeout=deadline.remaining(20), follow_redirects=False) as client:
            if client.get(url, timeout=deadline.remaining(20)).status_code != 401:
                raise PlatformError("MCP unauthenticated request did not return HTTP 401")
            headers = {"x-api-key": key, "Accept": "application/json, text/event-stream"}
            response = client.post(
                url,
                headers=headers,
                timeout=deadline.remaining(20),
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": protocol,
                        "capabilities": {},
                        "clientInfo": {"name": "cfa-deploy-verifier", "version": "1"},
                    },
                },
            )
            if response.status_code != 200:
                raise PlatformError("MCP key/initialization verification failed; response withheld")
            initialization = response.json()
            negotiated = initialization.get("result", {}).get("protocolVersion")
            if negotiated != protocol:
                raise PlatformError("MCP server did not negotiate the verified SDK protocol")
            session = response.headers.get("mcp-session-id")
            if session:
                headers["mcp-session-id"] = session
            headers["MCP-Protocol-Version"] = protocol
            initialized = client.post(
                url,
                headers=headers,
                timeout=deadline.remaining(20),
                json={
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                },
            )
            if initialized.status_code not in {200, 202, 204}:
                raise PlatformError("MCP initialization notification failed")
            response = client.post(
                url,
                headers=headers,
                timeout=deadline.remaining(20),
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/list",
                },
            )
            if response.status_code != 200:
                raise PlatformError("Authenticated MCP tools/list failed; response withheld")
            if "text/event-stream" in response.headers.get("content-type", ""):
                messages = [
                    json.loads(line[5:].strip())
                    for line in response.text.splitlines()
                    if line.startswith("data:")
                ]
                result = next((message for message in messages if message.get("id") == 2), {})
            else:
                result = response.json()
            if not result.get("result", {}).get("tools"):
                raise PlatformError("Authenticated MCP tools/list returned no tools")
    except (httpx.HTTPError, ValueError):
        raise PlatformError("MCP verification failed; response and key withheld") from None


def deploy_tools(
    environment: str = "cfa-dev",
    *,
    apply: bool = False,
    timeout_seconds: int = 1800,
    approved_plan: str | None = None,
    include_gpu: bool = False,
) -> int:
    """Print a plan; apply only its explicitly human-approved CPU deployment."""
    deadline = Deadline(timeout_seconds)
    if not isinstance(apply, bool) or not isinstance(include_gpu, bool):
        raise PlatformError("apply and include_gpu must be booleans")
    if apply and include_gpu:
        raise PlatformError("GPU is plan-only here; H-4-specific execution belongs to the parent")
    values = _environment(environment, deadline)
    # This additional binding is discovered, never copied into public configuration.
    identity = _resource(values["TOOLS_IDENTITY_ID"], values, deadline)
    values["TOOLS_IDENTITY_CLIENT_ID"] = identity["properties"]["clientId"]
    plan = _discover(values, deadline, include_gpu)
    print(json.dumps(plan, indent=2, sort_keys=True), flush=True)
    if not apply:
        return 0
    if approved_plan != plan["plan_id"]:
        raise PlatformError("Human approval must reference this exact current plan_id and costs")
    if plan["blockers"]:
        raise PlatformError("Apply blocked: " + "; ".join(plan["blockers"]))
    existing = [app for app in plan["apps"] if app["operation"] != "create"]
    if existing:
        key = _key(environment, deadline, allow_create=False)
        for app in existing:
            if app["operation"] == "repair-startup":
                # Preserve the live secret while repairing only the known invalid selector.
                _command(
                    [
                        "az", "containerapp", "update", "--name", app["name"],
                        "--resource-group", values["AZURE_RESOURCE_GROUP"],
                        "--subscription", values["AZURE_SUBSCRIPTION_ID"],
                        "--set-env-vars", "MCP_SERVER=work_orders",
                        "--no-wait", "--only-show-errors",
                    ],
                    deadline,
                )
                deployed = _wait_app(_app_id(values, app["name"]), values, deadline)
                if _existing_app(deployed, values, app["server"], app["host"]) != "update":
                    raise PlatformError("Container App startup selector repair did not take effect")
            _verify_auth(app["url"], key, deadline)
    image = _build(plan, values, deadline)
    key = _key(environment, deadline, allow_create=not existing)
    for app in plan["apps"]:
        resource_id = _app_id(values, app["name"])
        _put_app(resource_id, _body(values, app, image, key), values, deadline)
        deployed = _wait_app(resource_id, values, deadline)
        _existing_app(deployed, values, app["server"], app["host"])
        if deployed["properties"]["template"]["containers"][0]["image"] != image:
            raise PlatformError("Container App image does not match the approved build digest")
        _verify_auth(app["url"], key, deadline)
        print(f"Verified authenticated MCP endpoint: {app['url']}", flush=True)
    return 0
