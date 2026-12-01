"""Bounded foundation verification with opt-in service model-caller metadata checks."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
ENV_KEYS = {
    "AZURE_ENV_NAME",
    "AZURE_LOCATION",
    "AZURE_SUBSCRIPTION_ID",
    "AZURE_PRINCIPAL_ID",
    "AZURE_RESOURCE_GROUP",
    "AZURE_AI_ACCOUNT_ID",
    "AZURE_AI_PROJECT_ID",
    "AZURE_AI_PROJECT_PRINCIPAL_ID",
    "AZURE_AI_PROJECT_ENDPOINT",
    "AZURE_LOG_ANALYTICS_WORKSPACE_RESOURCE_ID",
    "APPLICATIONINSIGHTS_RESOURCE_ID",
    "STORAGE_ACCOUNT_ID",
    "STORAGE_TABLE_ENDPOINT",
    "SEARCH_SERVICE_ID",
    "SEARCH_ENDPOINT",
    "AZURE_CONTAINER_REGISTRY_ID",
    "AZURE_CONTAINER_REGISTRY_ENDPOINT",
    "AZURE_CONTAINER_APPS_ENVIRONMENT_ID",
    "TOOLS_IDENTITY_ID",
    "TOOLS_IDENTITY_CLIENT_ID",
    "TOOLS_IDENTITY_PRINCIPAL_ID",
    "AZURE_KEY_VAULT_ID",
    "AZURE_KEY_VAULT_ENDPOINT",
    "AZURE_CLIENT_IP",
    "TOOLS_CONTAINER_APPS_SUBNET_ID",
    "TOOLBOX_ENDPOINT",
}
RESOURCE_KEYS = {
    "Foundry account": "AZURE_AI_ACCOUNT_ID",
    "Foundry project": "AZURE_AI_PROJECT_ID",
    "Log Analytics": "AZURE_LOG_ANALYTICS_WORKSPACE_RESOURCE_ID",
    "Application Insights": "APPLICATIONINSIGHTS_RESOURCE_ID",
    "Storage": "STORAGE_ACCOUNT_ID",
    "Search": "SEARCH_SERVICE_ID",
    "Registry": "AZURE_CONTAINER_REGISTRY_ID",
    "Container Apps environment": "AZURE_CONTAINER_APPS_ENVIRONMENT_ID",
    "Tools identity": "TOOLS_IDENTITY_ID",
    "Key Vault": "AZURE_KEY_VAULT_ID",
}
TABLES = {
    "assets",
    "workorders",
    "parts",
    "stock",
    "crew",
    "jobs",
    "travel",
    "vibration",
    "orders",
    "schedule",
    "idempotency",
}
PROJECT_INFERENCE_ACTIONS = (
    "Microsoft.CognitiveServices/accounts/AIServices/responses/write",
    "Microsoft.CognitiveServices/accounts/AIServices/agents/storage/read",
    "Microsoft.CognitiveServices/accounts/AIServices/agents/storage/write",
)


class PlatformError(Exception):
    """An explicit prerequisite, CLI, or verification failure."""


def _is_westus3(value: object) -> bool:
    return isinstance(value, str) and "".join(value.split()).casefold() == "westus3"


def run_cli(arguments: list[str], *, timeout: int = 60, stream: bool = False) -> str:
    executable = shutil.which(arguments[0])
    if executable is None:
        raise PlatformError(f"Required CLI is missing: {arguments[0]}")
    environment = os.environ.copy()
    try:
        result = subprocess.run(
            [executable, *arguments[1:]],
            cwd=ROOT,
            env=environment,
            capture_output=not stream,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        detail = "inspect partial deployment state"
        if arguments[:2] == ["azd", "provision"]:
            detail = (
                "Azure may continue after this client timeout. "
                "Inspect the existing operation before retrying. "
                "Run azd env refresh only after confirming the operation Succeeded."
            )
        raise PlatformError(
            f"{arguments[0]} {arguments[1]} exceeded {timeout}s; {detail}"
        ) from error
    except OSError as error:
        raise PlatformError(f"Unable to start {arguments[0]}") from error
    if result.returncode:
        detail = ""
        if not stream:
            lines = (result.stderr or "").splitlines()
            safe = [
                line
                for line in lines
                if not re.search(
                    r"token|secret|password|credential|connection.?string|instrumentation.?key|api.?key",
                    line,
                    re.IGNORECASE,
                )
            ]
            detail = "; " + " ".join(safe[-4:])[:800] if safe else ""
        raise PlatformError(
            f"{arguments[0]} {arguments[1]} failed (exit {result.returncode}){detail}"
        )
    return result.stdout or ""


def json_cli(arguments: list[str]) -> object:
    output = run_cli([*arguments, "--output", "json"])
    try:
        return json.loads(output)
    except json.JSONDecodeError as error:
        raise PlatformError(f"{arguments[0]} returned invalid JSON") from error


def load_environment(name: str) -> dict[str, str]:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}", name):
        raise PlatformError("Environment name must be 1-24 lowercase letters, digits, or hyphens")
    output = run_cli(["azd", "env", "get-values", "--environment", name, "--no-prompt"])
    values = {}
    for line in output.splitlines():
        key, separator, raw = line.partition("=")
        if not separator or key not in ENV_KEYS:
            continue
        try:
            parsed = shlex.split(raw, comments=False, posix=True)
        except ValueError as error:
            raise PlatformError(f"Invalid azd environment value for {key}") from error
        if len(parsed) != 1:
            raise PlatformError(f"Expected a single azd environment value for {key}")
        values[key] = parsed[0]
    required = {"AZURE_ENV_NAME", "AZURE_LOCATION", "AZURE_SUBSCRIPTION_ID", "AZURE_PRINCIPAL_ID"}
    missing = required - values.keys()
    if missing:
        raise PlatformError("Missing local azd values: " + ", ".join(sorted(missing)))
    if values["AZURE_ENV_NAME"] != name or values["AZURE_LOCATION"] != "westus3":
        raise PlatformError("Environment/region differs from the selected West US 3 plan")
    if values.get("AZURE_RESOURCE_GROUP", f"rg-{name}") != f"rg-{name}":
        raise PlatformError("Resource group differs from the selected environment's rg-<environment>")
    try:
        UUID(values["AZURE_SUBSCRIPTION_ID"])
        UUID(values["AZURE_PRINCIPAL_ID"])
    except ValueError as error:
        raise PlatformError("Subscription and developer principal must be UUIDs") from error
    account = json_cli(["az", "account", "show"])
    if not isinstance(account, dict):
        raise PlatformError("Azure account metadata is not an object")
    if account.get("id") != values["AZURE_SUBSCRIPTION_ID"] or account.get("state") != "Enabled":
        raise PlatformError("Active Azure subscription differs from the confirmed azd environment")
    return values


def provision_platform(
    environment: str = "cfa-dev", *, apply: bool = False, timeout_seconds: int = 1800
) -> int:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or timeout_seconds < 1
    ):
        raise PlatformError("Provisioning timeout_seconds must be a positive integer")
    values = load_environment(environment)
    from scripts.demo_cloud import validate_client_ip

    validate_client_ip(values.get("AZURE_CLIENT_IP", ""))
    command = ["azd", "provision", "--environment", environment, "--no-prompt"]
    if not apply:
        print("Plan only: Foundry field project, monitoring, keyless Storage (11 tables), Search Basic,")
        print("ACR Basic, CPU-only VNet-integrated Container Apps environment, identity and Key Vault.")
        print("Storage denies by default; only the tools subnet, attendee IPv4 and trusted Search access.")
        print("No resources or ARM deployment records created. Use --apply to provision billed resources.")
        return 0
    print(
        "Applying the attendee foundation; billed resources may be created."
        if apply
        else "Preview only; no target resources will be created.",
        flush=True,
    )
    run_cli(command, timeout=timeout_seconds, stream=True)
    return 0


def _model_metadata(arguments: list[str], label: str) -> dict:
    try:
        result = json_cli(arguments)
    except PlatformError:
        raise PlatformError(f"{label} read failed; permission/access is unverified") from None
    if not isinstance(result, dict):
        raise PlatformError(f"{label} metadata is incomplete")
    return result


def _model_guid(value: object) -> str:
    if not isinstance(value, str):
        raise PlatformError("Model-caller identity/role identifier is incomplete")
    try:
        if str(UUID(value)) != value.casefold():
            raise ValueError
    except ValueError:
        raise PlatformError("Model-caller identity/role identifier is malformed") from None
    return value.casefold()


def _model_caller_binding(values: dict[str, str], resources: dict) -> tuple[str, str]:
    from scripts import model_deployments as models

    account_id, project_id = values["AZURE_AI_ACCOUNT_ID"], values["AZURE_AI_PROJECT_ID"]
    identity_id = values["TOOLS_IDENTITY_ID"]
    group_id = (
        f"/subscriptions/{values['AZURE_SUBSCRIPTION_ID']}"
        f"/resourceGroups/{values['AZURE_RESOURCE_GROUP']}"
    )
    if not re.fullmatch(
        re.escape(group_id + "/providers/Microsoft.CognitiveServices/accounts/")
        + r"[A-Za-z0-9][A-Za-z0-9_.-]{1,63}", account_id, re.IGNORECASE,
    ) or project_id.casefold() != (account_id + "/projects/field").casefold():
        raise PlatformError("Model-caller project/account resource binding differs")
    if identity_id.casefold() != (
        group_id + "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-cfa-tools"
    ).casefold():
        raise PlatformError("Model-caller tools UAMI resource binding differs")
    for label, identifier in (
        ("Foundry account", account_id), ("Foundry project", project_id),
        ("Tools identity", identity_id),
    ):
        if resources.get(label, {}).get("id", "").casefold() != identifier.casefold():
            raise PlatformError("Model-caller resource identity is unverified")
    identity = resources["Tools identity"]["properties"]
    client = _model_guid(identity.get("clientId"))
    principal = _model_guid(identity.get("principalId"))
    project_identity = resources["Foundry project"].get("identity", {})
    project_principal = _model_guid(project_identity.get("principalId"))
    developer = _model_guid(values["AZURE_PRINCIPAL_ID"])
    if (
        client != _model_guid(values.get("TOOLS_IDENTITY_CLIENT_ID"))
        or principal != _model_guid(values.get("TOOLS_IDENTITY_PRINCIPAL_ID"))
        or principal in {developer, project_principal} or project_principal == developer
        or project_identity.get("type") != "SystemAssigned"
    ):
        raise PlatformError("Model-caller tools UAMI differs from explicit service bindings")
    endpoint = values.get("AZURE_AI_PROJECT_ENDPOINT", "")
    endpoints = resources["Foundry project"].get("properties", {}).get("endpoints")
    if (
        not re.fullmatch(
            r"https://[a-z0-9-]+\.services\.ai\.azure\.com/api/projects/field/?", endpoint
        )
        or not isinstance(endpoints, dict)
        or endpoint.rstrip("/") not in {
            value.rstrip("/") for value in endpoints.values() if isinstance(value, str)
        }
    ):
        raise PlatformError("Model-caller project endpoint binding is unverified")
    app_id = group_id + "/providers/Microsoft.App/containerApps/ca-mcp-work-orders"
    app = _model_metadata(
        ["az", "resource", "show", "--ids", app_id, "--api-version", "2025-01-01"],
        "Work-orders service",
    )
    assigned = app.get("identity", {})
    uamis = assigned.get("userAssignedIdentities")
    props = app.get("properties", {})
    if (
        app.get("id", "").casefold() != app_id.casefold()
        or assigned.get("type") != "UserAssigned" or not isinstance(uamis, dict)
        or [key.casefold() for key in uamis] != [identity_id.casefold()]
    ):
        raise PlatformError("Work-orders service is not bound to the exact tools UAMI")
    detail = next(iter(uamis.values()))
    if not isinstance(detail, dict) or any(
        detail.get(key) is not None and _model_guid(detail[key]) != expected
        for key, expected in (("clientId", client), ("principalId", principal))
    ):
        raise PlatformError("Work-orders service UAMI metadata disagrees with the tools identity")
    if (
        props.get("provisioningState") != "Succeeded"
        or props.get("runningStatus") != "Running"
        or props.get("configuration", {}).get("activeRevisionsMode") != "Single"
        or not props.get("latestRevisionName")
        or props.get("latestRevisionName") != props.get("latestReadyRevisionName")
    ):
        raise PlatformError("Work-orders active service template is unverified")
    containers = props.get("template", {}).get("containers")
    if not isinstance(containers, list) or len(containers) != 1:
        raise PlatformError("Work-orders model-caller container binding is ambiguous")
    container = containers[0]
    if container.get("command") or container.get("args"):
        raise PlatformError("Work-orders entrypoint overrides make model-caller bindings unverified")
    rows = container.get("env")
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("name"), str) for row in rows
    ):
        raise PlatformError("Work-orders model-caller environment is incomplete")
    env = {row["name"]: row for row in rows}
    if len(env) != len(rows):
        raise PlatformError("Work-orders model-caller environment contains duplicate bindings")
    client_env = env.get("AZURE_CLIENT_ID", {})
    if client_env.get("secretRef") or _model_guid(client_env.get("value")) != client:
        raise PlatformError("Work-orders explicit managed-identity credential differs")
    required = {
        "MCP_SERVER": "work_orders", "MCP_DIAGNOSIS_ENABLED": "1",
        "DATA_BACKEND": "tables", "WRITE_MODE": "execute",
        "AZURE_AI_PROJECT_ENDPOINT": endpoint,
        "ROUTER_DEPLOYMENT": "model-router",
        "STORAGE_TABLE_ENDPOINT": values.get("STORAGE_TABLE_ENDPOINT"),
    }
    if any(
        not isinstance(expected, str) or not expected
        or env.get(name, {}).get("value") != expected or env[name].get("secretRef")
        for name, expected in required.items()
    ):
        raise PlatformError("Work-orders service identity/project/router/runtime binding differs")
    routers = [row for row in models._manifest(ROOT / "config" / "models.json")
               if row["name"] == "model-router"]
    deployment_id = account_id + "/deployments/model-router"
    router = _model_metadata(
        ["az", "resource", "show", "--ids", deployment_id,
         "--api-version", models.API_VERSION], "Service router",
    )
    if (
        len(routers) != 1 or router.get("id", "").casefold() != deployment_id.casefold()
        or not models._matches(router, routers[0])
    ):
        raise PlatformError("Service router differs from the reviewed quality-mode pins/SKU")
    return principal, project_principal


def _model_permissions(
    subscription: str, scope: str, principal: str, operations: tuple[str, ...],
    *, required_role: str | None = None,
) -> None:
    inventory = _model_metadata(
        ["az", "rest", "--method", "get", "--url", _role_url(scope, principal)],
        "Scoped model-caller role assignments",
    )
    rows = inventory.get("value")
    if (
        not isinstance(rows, list) or not rows or len(rows) > 64
        or inventory.get("nextLink") not in (None, "")
    ):
        raise PlatformError("Model-caller role inventory is missing/incomplete; access is unverified")
    covered, seen, role_seen = set(), set(), False
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("properties"), dict):
            raise PlatformError("Model-caller assignment metadata is incomplete")
        props = row["properties"]
        name = _model_guid(row.get("name"))
        if name in seen or str(row.get("id", "")).casefold() != (
            scope + "/providers/Microsoft.Authorization/roleAssignments/" + name
        ).casefold():
            raise PlatformError("Model-caller assignment ID/scope is conflicting")
        seen.add(name)
        if (
            str(props.get("scope", "")).casefold() != scope.casefold()
            or _model_guid(props.get("principalId")) != principal
            or props.get("principalType") != "ServicePrincipal"
        ):
            raise PlatformError("Model-caller assignment has the wrong principal/type/exact scope")
        if any(props.get(key) not in (None, "") for key in (
            "condition", "conditionVersion", "delegatedManagedIdentityResourceId",
        )):
            raise PlatformError("Model-caller conditional/delegated permissions are unverifiable")
        role_id = props.get("roleDefinitionId")
        if not isinstance(role_id, str) or not re.fullmatch(
            r"(?:" + re.escape("/subscriptions/" + subscription) + r")?"
            r"/providers/Microsoft.Authorization/roleDefinitions/[0-9a-fA-F-]{36}",
            role_id, re.IGNORECASE,
        ):
            raise PlatformError("Model-caller role definition changes subscription/provider")
        role_guid = _model_guid(role_id.rsplit("/", 1)[-1])
        definition = _model_metadata(
            ["az", "rest", "--method", "get", "--url",
             role_id + "?api-version=2022-04-01"], "Model-caller role definition",
        )
        role = definition.get("properties")
        if (
            str(definition.get("id", "")).casefold() != role_id.casefold()
            or _model_guid(definition.get("name")) != role_guid
            or not isinstance(role, dict) or role.get("type") not in {"BuiltInRole", "CustomRole"}
        ):
            raise PlatformError("Model-caller role definition is incomplete/conflicting")
        assignable = role.get("assignableScopes")
        if (
            not isinstance(assignable, list) or not assignable
            or any(not isinstance(item, str) or not item for item in assignable)
            or not any(item == "/" or scope.casefold() == item.casefold()
                       or scope.casefold().startswith(item.casefold().rstrip("/") + "/")
                       for item in assignable)
        ):
            raise PlatformError("Model-caller role assignability is unverified")
        permissions = role.get("permissions")
        if not isinstance(permissions, list) or not permissions:
            raise PlatformError("Model-caller permission metadata is incomplete")
        for permission in [role, *permissions]:
            if not isinstance(permission, dict):
                raise PlatformError("Model-caller permission metadata is malformed")
            if any(permission.get(key) not in (None, "") for key in (
                "condition", "conditionVersion",
            )):
                raise PlatformError("Model-caller conditional permissions are unverifiable")
        for permission in permissions:
            for key in ("actions", "notActions", "dataActions", "notDataActions"):
                patterns = permission.get(key)
                if not isinstance(patterns, list) or any(
                    not isinstance(pattern, str)
                    or not re.fullmatch(r"[A-Za-z0-9_./*-]{1,1024}", pattern)
                    for pattern in patterns
                ):
                    raise PlatformError("Model-caller action/exclusion metadata is incomplete/malformed")
        covered.update(operation for operation in operations if _covers(role, operation, data=True))
        if role_guid == required_role and role["type"] == "BuiltInRole":
            role_seen = True
    if covered != set(operations):
        raise PlatformError("Model-caller is missing required project/account DataActions")
    if required_role is not None and not role_seen:
        raise PlatformError("Project managed identity account Foundry User assignment is missing")


def _role_url(scope: str, principal: str) -> str:
    return (
        "https://management.azure.com" + scope + "/providers/Microsoft.Authorization/roleAssignments"
        f"?api-version=2022-04-01&$filter=atScope() and assignedTo('{principal}')"
    )


def _covers(role: dict, operation: str, *, data: bool) -> bool:
    key, exclusions = ("dataActions", "notDataActions") if data else ("actions", "notActions")
    return any(
        not permission.get("condition")
        and any(fnmatchcase(operation.casefold(), pattern.casefold())
                for pattern in permission.get(key, []))
        and not any(fnmatchcase(operation.casefold(), pattern.casefold())
                    for pattern in permission.get(exclusions, []))
        for permission in role.get("permissions", [])
    )


def verify_infra(environment: str = "cfa-dev", *, include_diagnosis: bool = False) -> int:
    """Verify metadata only; diagnosis opt-in does not invoke models or prove effective access."""
    values = load_environment(environment)
    missing = set(RESOURCE_KEYS.values()) - values.keys()
    if missing or "AZURE_RESOURCE_GROUP" not in values:
        raise PlatformError("Foundation outputs are missing; complete approved provisioning first")
    subscription = values["AZURE_SUBSCRIPTION_ID"]
    group = values["AZURE_RESOURCE_GROUP"]
    prefix = f"/subscriptions/{subscription}/resourceGroups/{group}/".lower()
    for key in RESOURCE_KEYS.values():
        if not values[key].lower().startswith(prefix):
            raise PlatformError(f"{key} is outside the confirmed foundation resource group")
    resources = {}
    checks: list[tuple[str, bool, str]] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        checks.append((label, ok, detail))

    def tagged(label: str, resource: dict) -> None:
        tags = resource.get("tags", {})
        check(
            label + " tags",
            tags.get("demo") == "contoso-field-agent" and tags.get("azd-env-name") == environment,
        )

    try:
        rg = json_cli(["az", "group", "show", "--name", group, "--subscription", subscription])
        if not isinstance(rg, dict):
            raise PlatformError("Resource group metadata is not an object")
        tagged("Resource group", rg)
        check("Resource group location", _is_westus3(rg.get("location")))
    except PlatformError as error:
        check("Resource group", False, str(error))
    for label, key in RESOURCE_KEYS.items():
        try:
            resource = json_cli(["az", "resource", "show", "--ids", values[key]])
            if not isinstance(resource, dict):
                raise PlatformError("Resource metadata is not an object")
            resources[label] = resource
            check(label + " exists", True, resource.get("name", ""))
            tagged(label, resource)
            check(label + " location", _is_westus3(resource.get("location")))
        except PlatformError as error:
            check(label, False, str(error))

    account = resources.get("Foundry account", {})
    project = resources.get("Foundry project", {})
    storage = resources.get("Storage", {})
    search = resources.get("Search", {})
    registry = resources.get("Registry", {})
    workspace = resources.get("Log Analytics", {})
    insights = resources.get("Application Insights", {})
    env = resources.get("Container Apps environment", {})
    identity = resources.get("Tools identity", {})
    check(
        "Foundry AIServices/project management",
        account.get("kind") == "AIServices"
        and account.get("properties", {}).get("allowProjectManagement") is True,
    )
    check("Foundry account identity", bool(account.get("identity", {}).get("principalId")))
    check("Project identity", bool(project.get("identity", {}).get("principalId")))
    check("Project name", project.get("name", "").split("/")[-1] == "field")
    props = storage.get("properties", {})
    check("Storage SKU", storage.get("sku", {}).get("name") == "Standard_LRS")
    check(
        "Storage Entra-only",
        props.get("allowSharedKeyAccess") is False
        and props.get("defaultToOAuthAuthentication") is True,
    )
    check("Storage anonymous access disabled", props.get("allowBlobPublicAccess") is False)
    check("Storage TLS", props.get("minimumTlsVersion") in {"TLS1_2", "TLS1_3"})
    acls = props.get("networkAcls", {})
    subnet = env.get("properties", {}).get("vnetConfiguration", {}).get("infrastructureSubnetId")
    check("Storage deny-by-default tools subnet", acls.get("defaultAction") == "Deny"
          and isinstance(subnet, str)
          and any(row.get("id", "").casefold() == subnet.casefold()
                  and row.get("action") == "Allow" for row in acls.get("virtualNetworkRules", [])))
    check("Storage trusted Search bypass", "AzureServices" in acls.get("bypass", "").split(","))
    check("Storage attendee IPv4 rule", any(
        row.get("value") in {values.get("AZURE_CLIENT_IP"), values.get("AZURE_CLIENT_IP", "") + "/32"}
        and row.get("action") == "Allow" for row in acls.get("ipRules", [])
    ))
    vault = resources.get("Key Vault", {})
    vault_props = vault.get("properties", {})
    check("Key Vault Standard/RBAC/soft delete", vault_props.get("sku", {}).get("name") == "standard"
          and vault_props.get("enableRbacAuthorization") is True
          and vault_props.get("enableSoftDelete") is True)
    props = search.get("properties", {})
    check(
        "Search Basic/one unit",
        search.get("sku", {}).get("name", "").lower() == "basic"
        and props.get("replicaCount") == 1
        and props.get("partitionCount") == 1,
    )
    check(
        "Search identity/keyless",
        bool(search.get("identity", {}).get("principalId"))
        and props.get("disableLocalAuth") is True,
    )
    check("Semantic ranker", props.get("semanticSearch") in {"free", "standard"})
    props = registry.get("properties", {})
    check("Registry Basic", registry.get("sku", {}).get("name") == "Basic")
    check("Registry admin disabled", props.get("adminUserEnabled") is False)
    check(
        "Registry classic permissions",
        props.get("roleAssignmentMode") == "LegacyRegistryPermissions",
    )
    check(
        "Registry ARM authentication",
        props.get("policies", {}).get("azureADAuthenticationAsArmPolicy", {}).get("status")
        == "enabled",
    )
    check(
        "App Insights workspace link",
        insights.get("properties", {}).get("WorkspaceResourceId", "").lower()
        == values["AZURE_LOG_ANALYTICS_WORKSPACE_RESOURCE_ID"].lower(),
    )
    profiles = {
        profile.get("name"): profile.get("workloadProfileType")
        for profile in env.get("properties", {}).get("workloadProfiles", [])
    }
    check(
        "Consumption-only profile definitions",
        profiles == {"Consumption": "Consumption"},
    )
    check("Tools identity principal", bool(identity.get("properties", {}).get("principalId")))

    try:
        base = values["STORAGE_ACCOUNT_ID"]
        response = json_cli(
            [
                "az",
                "rest",
                "--method",
                "get",
                "--url",
                base + "/tableServices/default/tables?api-version=2025-06-01",
            ]
        )
        names = {row["name"].split("/")[-1] for row in response["value"]}
        check("Eleven required tables", TABLES.issubset(names))
        container = json_cli(
            ["az", "resource", "show", "--ids", base + "/blobServices/default/containers/manuals"]
        )
        check(
            "Manuals private container",
            container.get("properties", {}).get("publicAccess") in {None, "None"},
        )
    except (PlatformError, KeyError, TypeError) as error:
        check("Storage children", False, str(error))

    try:
        response = json_cli(
            [
                "az",
                "rest",
                "--method",
                "get",
                "--url",
                values["AZURE_AI_PROJECT_ID"] + "/connections?api-version=2026-09-01",
            ]
        )
        connections = [
            row
            for row in response["value"]
            if row.get("properties", {}).get("category") == "AppInsights"
        ]
        check("One project App Insights connection", len(connections) == 1)
    except (PlatformError, KeyError, TypeError) as error:
        check("Project App Insights connection", False, str(error))

    roles = json.loads((ROOT / "infra" / "roles.json").read_text(encoding="utf-8"))
    roles["key_vault_secrets_officer"] = "b86a8fe4-44ce-4948-aee5-eccb2c155cd7"
    developer = values["AZURE_PRINCIPAL_ID"]
    project_id = project.get("identity", {}).get("principalId", "")
    search_id = search.get("identity", {}).get("principalId", "")
    tools_id = identity.get("properties", {}).get("principalId", "")
    expected = [
        (account, developer, "foundry_user"),
        (account, developer, "foundry_project_manager"),
        (account, project_id, "foundry_user"),
        (vault, developer, "key_vault_secrets_officer"),
        (search, developer, "search_index_contributor"),
        (search, developer, "search_service_contributor"),
        (storage, developer, "blob_contributor"),
        (storage, developer, "table_contributor"),
        (workspace, developer, "log_analytics_reader"),
        (search, project_id, "search_index_reader"),
        (storage, project_id, "blob_reader"),
        (registry, project_id, "acr_pull"),
        (workspace, project_id, "log_analytics_data_reader"),
        (insights, project_id, "reader"),
        (storage, search_id, "blob_reader"),
        (account, search_id, "cognitive_services_user"),
        (storage, tools_id, "table_contributor"),
        (registry, tools_id, "acr_pull"),
        (project, tools_id, "foundry_user"),
    ]
    try:
        assignments = json_cli(
            [
                "az",
                "role",
                "assignment",
                "list",
                "--scope",
                f"/subscriptions/{subscription}/resourceGroups/{group}",
                "--all",
                "--subscription",
                subscription,
                "--fill-principal-name",
                "false",
            ]
        )
        observed = {
            (
                row["scope"].lower(),
                row["principalId"].lower(),
                row["roleDefinitionId"].split("/")[-1].lower(),
            )
            for row in assignments
        }
        for index, (resource, principal, role) in enumerate(expected, start=1):
            key = (resource.get("id", "").lower(), principal.lower(), roles[role].lower())
            check(f"Role {index:02d}: {role}", bool(principal) and key in observed)
    except (PlatformError, KeyError, TypeError) as error:
        check("Role assignment inventory", False, str(error))

    if include_diagnosis:
        label = "Service model-caller contract"
        try:
            service_principal, proxy_principal = _model_caller_binding(values, resources)
            check("Work-orders model-caller identity/project/router bindings", True)
            _model_permissions(
                subscription, values["AZURE_AI_PROJECT_ID"], service_principal,
                PROJECT_INFERENCE_ACTIONS,
            )
            check("Service project inference DataActions (Responses + agent storage)", True)
            _model_permissions(
                subscription, values["AZURE_AI_ACCOUNT_ID"], proxy_principal,
                ("Microsoft.CognitiveServices/accounts/OpenAI/responses/write",),
                required_role=roles["foundry_user"],
            )
            check("Project managed identity account proxy grant", True)
            check(label, True, "read-only metadata; effective model access is NOT proven")
        except PlatformError as error:
            check(label, False, str(error))
        except (KeyError, TypeError, AttributeError, ValueError):
            check(label, False, "incomplete/malformed model-caller metadata; access is unverified")

    for label, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f": {detail}" if detail else ""))
    passed = all(ok for _, ok, _ in checks)
    print("Foundation verified." if passed else "Foundation verification failed; see FAIL rows.")
    if passed:
        for key in (
            "AZURE_AI_PROJECT_ENDPOINT",
            "STORAGE_TABLE_ENDPOINT",
            "SEARCH_ENDPOINT",
            "AZURE_CONTAINER_REGISTRY_ENDPOINT",
        ):
            if key in values:
                print(f"{key}={values[key]}")
    return 0 if passed else 1
