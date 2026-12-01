"""Read-only-by-default, fail-closed planning for the Phase 4 model manifest.

ARM routing and version pins:
https://learn.microsoft.com/azure/templates/microsoft.cognitiveservices/2026-09-01/accounts/deployments
Catalog capacity/usageName and regional quota:
https://learn.microsoft.com/rest/api/aiservices/accountmanagement/accounts/list-models
https://learn.microsoft.com/rest/api/aiservices/accountmanagement/usages/list
"""

from __future__ import annotations

import json
import math
import re
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from uuid import UUID

from scripts.azure_platform import ROOT, PlatformError, load_environment, run_cli

API_VERSION = "2026-09-01"
NAMESPACE = "Microsoft.CognitiveServices"
ALLOWED_SKUS = {"GlobalStandard", "DataZoneStandard"}
MODEL_FIELDS = {"format", "name", "version"}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
DEPLOYMENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,63}")
DEPLOYMENT_MODELS = {
    ("Fireworks", "FW-Nemotron-3-Ultra-NVFP4"),
    ("Fireworks", "FW-Nemotron-Lightning-3.5-30B-A3B"),
    ("Anthropic", "claude-opus-5"),
    ("OpenAI", "model-router"),
    ("OpenAI", "gpt-5.4-mini"),
    ("OpenAI", "text-embedding-3-large"),
}
ROUTER_MODELS = {
    ("OpenAI", "gpt-6-astra"), ("OpenAI", "gpt-5.4-mini"), ("Anthropic", "claude-opus-5")
}


def _object(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise PlatformError(f"{label} must be a JSON object")
    return value


def _model(value: object) -> dict:
    value = _object(value, "Model pin")
    if set(value) != MODEL_FIELDS or not all(
        isinstance(part, str) and NAME.fullmatch(part) for part in value.values()
    ):
        raise PlatformError("Model pins require explicit, safe format/name/version strings")
    if value["format"] not in {"OpenAI", "Fireworks", "Anthropic"}:
        raise PlatformError("Model format is outside the approved Phase 4 providers")
    if value["version"].casefold() in {"latest", "default", "auto"}:
        raise PlatformError("Model versions must be explicit pins, never latest/default/auto")
    return dict(value)


def _pin(model: dict) -> tuple:
    return tuple(
        model.get(key) if isinstance(model.get(key), str) else None
        for key in ("format", "name", "version")
    )


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON member")
        result[key] = value
    return result


def _manifest(path: Path | None = None) -> list[dict]:
    try:
        manifest = json.loads(
            (path if path is not None else ROOT / "config" / "models.json").read_text(
                encoding="utf-8"
            ),
            object_pairs_hook=_unique_pairs,
        )
    except (OSError, UnicodeError, ValueError):
        raise PlatformError("Cannot read config/models.json; provide the reviewed Phase 4 pins") from None
    manifest = _object(manifest, "Model manifest")
    if (
        set(manifest) != {"schema_version", "deployments"}
        or type(manifest["schema_version"]) is not int
        or manifest["schema_version"] != 1
        or not isinstance(manifest["deployments"], list)
        or not manifest["deployments"]
    ):
        raise PlatformError("Expected schema_version 1 and a nonempty deployments list")
    names = set()
    result = []
    for raw in manifest["deployments"]:
        item = _object(raw, "Deployment")
        if not {"name", "model", "sku", "kind"} <= item.keys() or item.keys() - {
            "name", "model", "sku", "kind", "terms", "routing"
        }:
            raise PlatformError("Deployment has missing or unapproved manifest fields")
        name = item["name"]
        if (
            not isinstance(name, str)
            or not DEPLOYMENT_NAME.fullmatch(name)
            or name.casefold() in names
        ):
            raise PlatformError("Deployment names must be safe and unique, ignoring case")
        names.add(name.casefold())
        model = _model(item["model"])
        if (model["format"], model["name"]) not in DEPLOYMENT_MODELS:
            raise PlatformError("Model is outside the Phase 4 deployment allowlist")
        sku = _object(item["sku"], "Deployment SKU")
        if (
            set(sku) != {"name", "capacity"}
            or not isinstance(sku["name"], str)
            or not NAME.fullmatch(sku["name"])
            or type(sku["capacity"]) is not int
            or sku["capacity"] < 1
            or not isinstance(item["kind"], str)
            or item["kind"] not in {"chat", "embedding"}
        ):
            raise PlatformError("SKU needs a name and positive integer capacity; kind must be chat/embedding")
        if sku["name"] not in ALLOWED_SKUS:
            raise PlatformError("Only pay-per-token GlobalStandard/DataZoneStandard SKUs are allowed")
        if (item["kind"] == "embedding") != (model["name"] == "text-embedding-3-large"):
            raise PlatformError("Deployment kind does not match the Phase 4 model")
        provider_terms = {"Fireworks": "fireworks", "Anthropic": "anthropic"}.get(model["format"])
        if "terms" in item and item["terms"] != provider_terms:
            raise PlatformError("Manifest terms marker does not match the model provider")
        entry = {"name": name, "model": model, "sku": dict(sku), "kind": item["kind"]}
        if provider_terms:
            entry["terms"] = provider_terms
        if "routing" in item:
            routing = _object(item["routing"], "Router configuration")
            if (
                model["name"] != "model-router"
                or model["format"] != "OpenAI"
                or set(routing) != {"mode", "models"}
                or routing["mode"] != "quality"
                or not isinstance(routing["models"], list)
                or not routing["models"]
                or item["kind"] != "chat"
            ):
                raise PlatformError("Phase 4 routing requires model-router, quality mode and explicit model pins")
            targets = [_model(target) for target in routing["models"]]
            if any((target["format"], target["name"]) not in ROUTER_MODELS for target in targets):
                raise PlatformError("Router target is outside the Phase 4 routing allowlist")
            if len({_pin(target) for target in targets}) != len(targets):
                raise PlatformError("Router target pins must be unique")
            entry["routing"] = {"mode": "quality", "models": targets}
        elif model["name"] == "model-router":
            raise PlatformError("model-router requires an explicit quality-mode routing subset")
        result.append(entry)
    return result


def _json(arguments: list[str], label: str, *, timeout: int = 60) -> object:
    try:
        output = run_cli([*arguments, "--only-show-errors", "--output", "json"], timeout=timeout)
    except PlatformError:
        raise PlatformError(
            f"{label} failed or timed out; inspect Azure state and access before retrying. "
            "Provider error bodies are suppressed."
        ) from None
    try:
        return json.loads(output)
    except (ValueError, TypeError):
        raise PlatformError(f"{label} returned invalid JSON; inspect Azure state before retrying") from None


def _rows(value: object, label: str) -> list[dict]:
    if isinstance(value, dict):
        if value.get("nextLink"):
            raise PlatformError(f"{label} is incomplete (pagination); resolve before applying")
        value = value.get("value")
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise PlatformError(f"{label} must contain a complete JSON array")
    return value


def _westus3(value: object) -> bool:
    return isinstance(value, str) and "".join(value.split()).casefold() == "westus3"


def _binding(environment: str) -> dict[str, str]:
    try:
        values = load_environment(environment)
    except PlatformError:
        raise PlatformError(
            "Cannot validate the local azd environment and active subscription; "
            "check their binding before model reads or writes"
        ) from None
    required = {
        "AZURE_ENV_NAME", "AZURE_SUBSCRIPTION_ID", "AZURE_LOCATION",
        "AZURE_RESOURCE_GROUP", "AZURE_AI_ACCOUNT_ID", "AZURE_AI_PROJECT_ID",
    }
    if required - values.keys():
        raise PlatformError("Foundation account/project bindings are missing; verify Phase 3 first")
    subscription = values["AZURE_SUBSCRIPTION_ID"]
    try:
        UUID(subscription)
    except (TypeError, ValueError):
        raise PlatformError("The bound subscription must be a UUID") from None
    group = values["AZURE_RESOURCE_GROUP"]
    if (
        values["AZURE_ENV_NAME"] != environment
        or values["AZURE_LOCATION"] != "westus3"
        or not isinstance(group, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.()-]{0,89}", group)
    ):
        raise PlatformError("Environment/group/region differs from the West US 3 foundation")
    group_id = f"/subscriptions/{subscription}/resourceGroups/{group}"
    account_id = values["AZURE_AI_ACCOUNT_ID"]
    project_id = values["AZURE_AI_PROJECT_ID"]
    prefix = f"{group_id}/providers/{NAMESPACE}/accounts/"
    if not isinstance(account_id, str) or not account_id.casefold().startswith(prefix.casefold()):
        raise PlatformError("Account ID is outside the exact subscription/group/CognitiveServices namespace")
    account_name = account_id[len(prefix):]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,63}", account_name):
        raise PlatformError("Account ID must identify exactly one CognitiveServices account")
    if not isinstance(project_id, str) or project_id.casefold() != f"{account_id}/projects/field".casefold():
        raise PlatformError("Project ID must be the field project directly under the bound account")

    def verify(value: object, identifier: str, resource_type: str, name: str) -> dict:
        resource = _object(value, "Foundation resource")
        tags = _object(resource.get("tags"), "Foundation resource tags")
        if (
            not isinstance(resource.get("id"), str)
            or resource["id"].casefold() != identifier.casefold()
            or str(resource.get("type", "")).casefold() != resource_type.casefold()
            or str(resource.get("name", "")).split("/")[-1].casefold() != name.casefold()
            or not _westus3(resource.get("location"))
            or tags.get("demo") != "contoso-field-agent"
            or tags.get("azd-env-name") != environment
        ):
            raise PlatformError("Live foundation identity, namespace, region or environment tags do not match")
        return resource

    common = ["--subscription", subscription]
    verify(
        _json(["az", "group", "show", "--name", group, *common], "Resource-group binding read"),
        group_id, "Microsoft.Resources/resourceGroups", group,
    )
    resources = []
    for identifier, resource_type, name in [
        (account_id, f"{NAMESPACE}/accounts", account_name),
        (project_id, f"{NAMESPACE}/accounts/projects", "field"),
    ]:
        resource = verify(
            _json(
                ["az", "resource", "show", "--ids", identifier, "--api-version", API_VERSION, *common],
                "Foundry binding read",
            ),
            identifier, resource_type, name,
        )
        properties = _object(resource.get("properties"), "Foundry resource properties")
        if properties.get("provisioningState") != "Succeeded":
            raise PlatformError("Bound Foundry account/project is not Succeeded; inspect Phase 3 state")
        resources.append(resource)
    if (
        resources[0].get("kind") != "AIServices"
        or resources[0].get("properties", {}).get("allowProjectManagement") is not True
    ):
        raise PlatformError("Bound account must be AIServices with project management enabled")
    return {
        "subscription_id": subscription, "resource_group": group,
        "account_id": account_id, "account": account_name, "project": "field",
    }


def _deployment_url(target: dict, name: str = "") -> str:
    suffix = f"/{name}" if name else ""
    return f"{target['account_id']}/deployments{suffix}?api-version={API_VERSION}"


def _existing(target: dict, *, timeout: int = 60) -> dict[str, dict]:
    rows = _rows(
        _json(
            ["az", "rest", "--method", "get", "--url", _deployment_url(target),
             "--subscription", target["subscription_id"]],
            "Existing-deployment read", timeout=timeout,
        ),
        "Existing deployments",
    )
    result = {}
    for row in rows:
        name = row.get("name")
        if (
            not isinstance(name, str)
            or not DEPLOYMENT_NAME.fullmatch(name)
            or name.casefold() in result
            or not isinstance(row.get("id"), str)
            or row["id"].casefold() != f"{target['account_id']}/deployments/{name}".casefold()
            or str(row.get("type", "")).casefold() != f"{NAMESPACE}/accounts/deployments".casefold()
        ):
            raise PlatformError("Existing deployments have an invalid or foreign account/namespace binding")
        result[name.casefold()] = row
    return result


def _matches(existing: dict, desired: dict) -> bool:
    properties = existing.get("properties", {})
    if not isinstance(properties, dict):
        return False
    model = properties.get("model", {})
    sku = existing.get("sku", {})
    if (
        not isinstance(model, dict)
        or not isinstance(sku, dict)
        or _pin(model) != _pin(desired["model"])
        or model.get("source")
        or model.get("sourceAccount")
        or sku.get("name") != desired["sku"]["name"]
        or type(sku.get("capacity")) is not int
        or sku["capacity"] != desired["sku"]["capacity"]
        or properties.get("provisioningState") != "Succeeded"
        or properties.get("serviceTier") not in (None, "Default")
        or properties.get("deploymentState") not in (None, "Running")
    ):
        return False
    routing = properties.get("routing")
    if "routing" not in desired:
        return not routing
    if not isinstance(routing, dict) or routing.get("mode") != desired["routing"]["mode"]:
        return False
    models = routing.get("models")
    return (
        isinstance(models, list)
        and all(isinstance(model, dict) for model in models)
        and len(models) == len(desired["routing"]["models"])
        and {_pin(model) for model in models} == {_pin(model) for model in desired["routing"]["models"]}
    )


def _catalog_model(catalog: list[dict], pin: dict) -> dict | None:
    matches = [model for model in catalog if _pin(model) == _pin(pin)]
    return matches[0] if len(matches) == 1 else None


def _catalog_sku(model: dict, name: str) -> dict | None:
    skus = model.get("skus")
    if not isinstance(skus, list):
        return None
    matches = [sku for sku in skus if isinstance(sku, dict) and sku.get("name") == name]
    return matches[0] if len(matches) == 1 else None


def _capacity_blockers(sku: dict, requested: int) -> list[str]:
    capacity = sku.get("capacity")
    if not isinstance(capacity, dict):
        return ["catalog exposes no capacity constraints; human verification is required"]
    capacity = {key: value for key, value in capacity.items() if value is not None}
    if not capacity.keys() & {"minimum", "maximum", "step", "allowedValues"}:
        return ["catalog exposes no capacity constraints; human verification is required"]
    for key in ("minimum", "maximum", "step"):
        if key in capacity and (
            type(capacity[key]) is not int
            or capacity[key] < 0
            or key == "step" and capacity[key] == 0
        ):
            return ["catalog capacity constraints are invalid; inspect the catalog"]
    minimum, maximum = capacity.get("minimum"), capacity.get("maximum")
    if minimum is not None and maximum is not None and maximum < minimum:
        return ["catalog capacity range is invalid; inspect the catalog"]
    if (
        minimum is not None and requested < minimum
        or maximum is not None and requested > maximum
    ):
        return ["capacity is outside the catalog's exposed minimum/maximum; review the desired pin"]
    if "allowedValues" in capacity:
        allowed = capacity["allowedValues"]
        if (
            not isinstance(allowed, list)
            or not allowed
            or any(type(value) is not int or value < 0 for value in allowed)
            or requested not in allowed
        ):
            return ["capacity does not match catalog allowedValues; review the desired pin"]
    if "step" in capacity:
        if minimum is None:
            return ["catalog exposes a step without its minimum; do not infer a capacity range"]
        if (requested - minimum) % capacity["step"]:
            return ["capacity does not match the catalog minimum/step; review the desired pin"]
    return []


def _router_blockers(desired: dict, model: dict, catalog: list[dict], manifest: list[dict],
                     existing: dict[str, dict]) -> list[str]:
    if "routing" not in desired:
        return []
    capabilities = model.get("capabilities", {})
    advertised = capabilities.get("models") if isinstance(capabilities, dict) else None
    if isinstance(advertised, str):
        try:
            advertised = json.loads(advertised)
        except ValueError:
            advertised = None
    if not isinstance(advertised, list) or not all(isinstance(item, dict) for item in advertised):
        return ["router capabilities.models is missing or invalid; inspect the actual router catalog"]
    blockers = []
    for pin in desired["routing"]["models"]:
        label = f"{pin['format']}/{pin['name']}/{pin['version']}"
        if _pin(pin) not in {_pin(item) for item in advertised}:
            blockers.append(f"router target {label} is not advertised in actual capabilities.models")
        target_model = _catalog_model(catalog, pin)
        if target_model is None or _catalog_sku(target_model, desired["sku"]["name"]) is None:
            blockers.append(f"router target {label} lacks the router's exact catalog SKU")
        if pin["format"] == "Anthropic":
            candidates = [
                entry for entry in manifest
                if _pin(entry["model"]) == _pin(pin)
                and entry["sku"]["name"] == desired["sku"]["name"]
            ]
            if not any(
                _matches(existing.get(entry["name"].casefold(), {}), entry) for entry in candidates
            ):
                blockers.append(
                    f"router target {label} requires an exact existing Succeeded Claude deployment "
                    "in this account with the same SKU, created by a human in the portal"
                )
    return blockers


def _preflight(manifest: list[dict], target: dict) -> dict:
    blockers = []
    subscription = ["--subscription", target["subscription_id"]]

    def read_rows(arguments: list[str], label: str) -> list[dict]:
        try:
            return _rows(_json(arguments, label), label)
        except PlatformError as error:
            blockers.append(str(error))
            return []

    catalog = read_rows(
        ["az", "cognitiveservices", "account", "list-models", "--name", target["account"],
         "--resource-group", target["resource_group"], *subscription],
        "Account model catalog read",
    )
    usages = read_rows(
        ["az", "cognitiveservices", "usage", "list", "--location", "westus3", *subscription],
        "West US 3 quota read",
    )
    try:
        existing = _existing(target)
    except PlatformError as error:
        blockers.append(str(error))
        existing = {}
    feature_state = "NotRequired"
    if any(entry["model"]["format"] == "Fireworks" for entry in manifest):
        feature_state = "Unknown"
        try:
            feature = _object(
                _json(
                    ["az", "feature", "show", "--namespace", NAMESPACE,
                     "--name", "Fireworks.EnableDeploy", *subscription],
                    "Fireworks feature read",
                ),
                "Fireworks feature",
            )
            expected_id = (
                f"/subscriptions/{target['subscription_id']}/providers/Microsoft.Features"
                f"/providers/{NAMESPACE}/features/Fireworks.EnableDeploy"
            )
            if (
                str(feature.get("id", "")).casefold() != expected_id.casefold()
                or feature.get("name") != f"{NAMESPACE}/Fireworks.EnableDeploy"
            ):
                raise PlatformError("Fireworks feature has a foreign subscription/namespace binding")
            properties = _object(feature.get("properties"), "Fireworks feature properties")
            state = properties.get("state")
            if isinstance(state, str) and state in {
                "Registered", "Registering", "NotRegistered", "Unregistering", "Pending"
            }:
                feature_state = state
        except PlatformError as error:
            blockers.append(str(error))
        if feature_state != "Registered":
            blockers.append(
                "Fireworks.EnableDeploy is not Registered. H-3 requires a human to review/accept "
                "Fireworks terms and complete feature/provider registration; this tool never registers them."
            )
    deployments = []
    required = defaultdict(int)
    additional = defaultdict(int)
    for desired in manifest:
        name = desired["name"]
        entry = {**desired, "action": "create", "blockers": []}
        issues = entry["blockers"]
        current = existing.get(name.casefold())
        if current is not None:
            if _matches(current, desired):
                entry["action"] = "keep"
            else:
                issues.append(
                    "existing deployment conflicts with the exact pins/SKU/routing or is not Succeeded; "
                    "inspect it first (including any timed-out operation). No overwrite or automatic retry."
                )
        if desired["sku"]["name"] not in ALLOWED_SKUS:
            issues.append("only pay-per-token GlobalStandard/DataZoneStandard are approved; review the manifest")
        if desired["model"]["format"] == "Anthropic" and entry["action"] != "keep":
            issues.append(
                "Anthropic creation is blocked: a human must resolve terms and industry requirements "
                "and create the exact matching Claude deployment in the portal. No consent/modelProviderData is sent."
            )
        model = _catalog_model(catalog, desired["model"])
        if model is None:
            issues.append(
                "exact format/name/version is absent or ambiguous in the actual account catalog; "
                "complete relevant H-3 prerequisites, reread the catalog and review pins (never select latest)"
            )
        else:
            capabilities = model.get("capabilities", {})
            capability = "chatCompletion" if desired["kind"] == "chat" else "embeddings"
            enabled = capabilities.get(capability) if isinstance(capabilities, dict) else None
            if enabled is not True and enabled != "true":
                issues.append(f"catalog does not advertise required {capability} capability")
            if model.get("lifecycleStatus") == "Deprecated":
                issues.append("catalog marks the pinned model Deprecated; human pin review is required")
            sku = _catalog_sku(model, desired["sku"]["name"])
            if sku is None:
                issues.append("exact desired SKU is absent or ambiguous in the pinned model catalog")
            else:
                issues.extend(_capacity_blockers(sku, desired["sku"]["capacity"]))
                capacity = sku.get("capacity")
                if isinstance(capacity, dict) and any(
                    capacity.get(key) is None for key in ("minimum", "step")
                ):
                    entry["capacity_note"] = (
                        "Catalog minimum/step are unexposed, not inferred. "
                        "Only observed constraints and quota are checked; Azure validates the request."
                    )
                usage_name = sku.get("usageName")
                if not isinstance(usage_name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,256}", usage_name):
                    issues.append("catalog SKU has no verifiable usageName; quota cannot be inferred")
                else:
                    entry["usage_name"] = usage_name
                    required[usage_name] += desired["sku"]["capacity"]
                    if entry["action"] != "keep":
                        additional[usage_name] += desired["sku"]["capacity"]
            issues.extend(_router_blockers(desired, model, catalog, manifest, existing))
        if issues:
            entry["action"] = "blocked"
        deployments.append(entry)
    quota = []
    for usage_name in sorted(required):
        rows = [
            usage for usage in usages
            if isinstance(usage.get("name"), dict) and usage["name"].get("value") == usage_name
        ]
        item = {
            "usage_name": usage_name, "desired_capacity": required[usage_name],
            "additional_capacity": additional[usage_name],
        }
        if len(rows) != 1:
            blockers.append(f"Quota {usage_name} is missing/ambiguous; absence is not unlimited quota")
        else:
            usage = rows[0]
            numeric = all(
                type(usage.get(key)) in {int, float}
                and math.isfinite(usage[key])
                and usage[key] >= 0
                for key in ("currentValue", "limit")
            )
            if not numeric or usage.get("unit") != "Count":
                blockers.append(
                    f"Quota {usage_name} has unverified values/units; do not infer capacity conversions"
                )
            else:
                available = usage["limit"] - usage["currentValue"]
                item.update(
                    current=usage["currentValue"], limit=usage["limit"],
                    available=available, unit="Count",
                )
                if usage.get("status") not in (None, "Included"):
                    blockers.append(f"Quota {usage_name} is not usable; human quota review is required")
                if additional[usage_name] > available:
                    blockers.append(
                        f"Quota {usage_name} cannot cover aggregate additional capacity "
                        f"{additional[usage_name]} (available {available}); review shared quota/pins. "
                        "No quota request or region fallback is performed."
                    )
        quota.append(item)
    blockers.extend(f"{entry['name']}: {issue}" for entry in deployments for issue in entry["blockers"])
    return {
        "api_version": API_VERSION, "location": "westus3", "target": target,
        "fireworks_feature": feature_state, "deployments": deployments,
        "quota": quota, "blockers": blockers,
    }


def _remaining(deadline: float) -> int:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise PlatformError(
            "Model apply timed out; Azure may still be working. Inspect existing deployments first. "
            "Do not automatically retry, overwrite or delete."
        )
    return max(1, min(60, math.ceil(remaining)))


def _request_file(payload: dict, target: dict, name: str) -> Path:
    directory = ROOT / ".azure" / target["environment"] / "model-requests"
    stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M")
    version = 1
    try:
        directory.mkdir(parents=True, exist_ok=True)
        while True:
            path = directory / f"contoso-field-agent_{name}_request_v{version}_{stamp}.json"
            try:
                with path.open("x", encoding="utf-8", newline="\n") as stream:
                    json.dump(payload, stream, indent=2)
                    stream.write("\n")
                return path
            except FileExistsError:
                version += 1
    except OSError:
        raise PlatformError("Cannot persist the nonsecret model request; no create attempted") from None


def _apply_one(desired: dict, target: dict, deadline: float) -> None:
    current = _existing(target, timeout=_remaining(deadline)).get(desired["name"].casefold())
    if current is not None:
        if _matches(current, desired):
            return
        raise PlatformError("Deployment changed after preflight; inspect existing deployment first. No overwrite.")
    if desired["model"]["format"] == "Anthropic":
        raise PlatformError("Anthropic creation is human-only; inspect the portal deployment first")
    properties = {"model": desired["model"], "versionUpgradeOption": "NoAutoUpgrade"}
    if "routing" in desired:
        properties["routing"] = desired["routing"]
    payload = {
        "sku": desired["sku"], "properties": properties,
        "tags": {"demo": "contoso-field-agent", "azd-env-name": target["environment"]},
    }
    request_path = _request_file(payload, target, desired["name"])
    arguments = [
        "az", "rest", "--method", "put", "--url", _deployment_url(target, desired["name"]),
        "--subscription", target["subscription_id"],
        "--headers", "If-None-Match=*", "Content-Type=application/json",
        "--body", "@" + str(request_path),
    ]
    _json(arguments, "Model create; inspect existing deployment first", timeout=_remaining(deadline))
    while True:
        resource = _object(
            _json(
                ["az", "rest", "--method", "get", "--url", _deployment_url(target, desired["name"]),
                 "--subscription", target["subscription_id"]],
                "Model status read; inspect existing deployment first", timeout=_remaining(deadline),
            ),
            "Deployment status",
        )
        if (
            str(resource.get("id", "")).casefold()
            != f"{target['account_id']}/deployments/{desired['name']}".casefold()
            or str(resource.get("type", "")).casefold() != f"{NAMESPACE}/accounts/deployments".casefold()
        ):
            raise PlatformError("Deployment status has a foreign account/namespace binding; stop and inspect")
        properties = _object(resource.get("properties"), "Deployment properties")
        state = properties.get("provisioningState")
        if state == "Succeeded":
            if not _matches(resource, desired):
                raise PlatformError("Created deployment differs from the exact reviewed pins; stop and inspect")
            print(json.dumps({"deployment": desired["name"], "status": "Succeeded"}), flush=True)
            return
        if state not in ("Accepted", "Creating", "Updating", "Moving"):
            raise PlatformError("Deployment did not succeed; inspect its Azure state. No retry or rollback is performed.")
        _remaining(deadline)
        print(json.dumps({"deployment": desired["name"], "status": "Pending"}), flush=True)
        time.sleep(min(2, max(0, deadline - time.monotonic())))


def deploy_models(
    environment: str = "cfa-dev", *, apply: bool = False, timeout_seconds: int = 600
) -> int:
    """Print a sanitized live preflight; create only on explicit apply with no blockers.

    No registrations, terms acceptance, quota changes, inference or deletes occur.
    Apply uses a single bounded attempt per missing deployment, then polls ARM.
    """
    if type(timeout_seconds) is not int or timeout_seconds < 1:
        raise PlatformError("Model timeout_seconds must be a positive integer")
    if type(apply) is not bool:
        raise PlatformError("Model apply must be an explicit boolean")
    manifest = _manifest()
    target = _binding(environment)
    target["environment"] = environment
    plan = _preflight(manifest, target)
    plan["mode"] = "apply" if apply else "plan"
    plan["writes_performed"] = 0
    print(json.dumps(plan, indent=2, sort_keys=True), flush=True)
    if plan["blockers"]:
        return 1
    if not apply:
        return 0
    if not any(entry["action"] == "create" for entry in plan["deployments"]):
        return 0
    if _binding(environment) != {key: value for key, value in target.items() if key != "environment"}:
        raise PlatformError("Foundation binding changed after preflight; no apply is permitted")
    plan = _preflight(manifest, target)
    if plan["blockers"]:
        print(json.dumps({"mode": "apply-recheck", "blockers": plan["blockers"]}, indent=2), flush=True)
        return 1
    deadline = time.monotonic() + timeout_seconds
    for desired in sorted(manifest, key=lambda entry: "routing" in entry):
        if next(entry for entry in plan["deployments"] if entry["name"] == desired["name"])["action"] == "create":
            _apply_one(desired, target, deadline)
    return 0
