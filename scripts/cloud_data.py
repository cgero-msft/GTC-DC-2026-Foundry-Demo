"""Validated, non-destructive seeding of the eight foundation seed tables."""

from __future__ import annotations

import json
import re
from uuid import UUID

from mcp_servers.common.seed_schema import SEED_COLUMNS
from mcp_servers.common.store import TableStore, TableStoreError, _read_seed
from scripts import azure_platform as platform
from scripts.azure_platform import PlatformError


def _json_cli(arguments: list[str], timeout: int) -> object:
    output = platform.run_cli([*arguments, "--output", "json"], timeout=timeout)
    try:
        return json.loads(output)
    except json.JSONDecodeError:
        raise PlatformError("Azure returned invalid foundation metadata") from None


def _verify_binding(values: dict[str, str], environment: str, timeout: int) -> str:
    required = {
        "AZURE_ENV_NAME",
        "AZURE_LOCATION",
        "AZURE_SUBSCRIPTION_ID",
        "AZURE_RESOURCE_GROUP",
        "STORAGE_ACCOUNT_ID",
        "STORAGE_TABLE_ENDPOINT",
    }
    if not required.issubset(values) or any(
        not isinstance(values[key], str) or not values[key] for key in required
    ):
        raise PlatformError("Storage foundation binding is missing; refresh verified azd outputs")
    subscription = values["AZURE_SUBSCRIPTION_ID"]
    try:
        UUID(subscription)
    except ValueError:
        raise PlatformError("Storage subscription binding must be a UUID") from None
    group = values["AZURE_RESOURCE_GROUP"]
    if (
        values["AZURE_ENV_NAME"] != environment
        or values["AZURE_LOCATION"] != "westus3"
        or group != f"rg-{environment}"
    ):
        raise PlatformError("Storage environment/group/region conflicts with the foundation")
    group_id = f"/subscriptions/{subscription}/resourceGroups/{group}"
    identifier = values["STORAGE_ACCOUNT_ID"]
    prefix = group_id + "/providers/Microsoft.Storage/storageAccounts/"
    if not identifier.lower().startswith(prefix.lower()):
        raise PlatformError("Storage resource ID is outside the bound subscription/group")
    account = identifier[len(prefix) :]
    if not re.fullmatch(r"[a-z0-9]{3,24}", account):
        raise PlatformError("Storage resource ID must identify exactly one storage account")
    endpoint = values["STORAGE_TABLE_ENDPOINT"]
    expected_endpoint = f"https://{account}.table.core.windows.net"
    if endpoint not in {expected_endpoint, expected_endpoint + "/"}:
        raise PlatformError("Storage table endpoint conflicts with the bound resource ID")

    tags = {"demo": "contoso-field-agent", "azd-env-name": environment}

    def metadata(resource: object, expected_id: str) -> dict:
        if (
            not isinstance(resource, dict)
            or not isinstance(resource.get("id"), str)
            or resource["id"].lower() != expected_id.lower()
            or not platform._is_westus3(resource.get("location"))
            or not isinstance(resource.get("tags"), dict)
            or any(resource["tags"].get(key) != value for key, value in tags.items())
        ):
            raise PlatformError("Storage foundation identity/location/tags verification failed")
        return resource

    metadata(
        _json_cli(
            ["az", "group", "show", "--name", group, "--subscription", subscription], timeout
        ),
        group_id,
    )
    storage = metadata(
        _json_cli(["az", "resource", "show", "--ids", identifier], timeout), identifier
    )
    properties = storage.get("properties", {})
    if (
        not isinstance(storage.get("type"), str)
        or storage["type"].lower() != "microsoft.storage/storageaccounts"
        or storage.get("name") != account
        or not isinstance(storage.get("sku"), dict)
        or storage.get("sku", {}).get("name") != "Standard_LRS"
        or not isinstance(properties, dict)
        or properties.get("allowSharedKeyAccess") is not False
        or properties.get("defaultToOAuthAuthentication") is not True
        or not isinstance(properties.get("primaryEndpoints"), dict)
        or properties.get("primaryEndpoints", {}).get("table")
        not in {expected_endpoint, expected_endpoint + "/"}
    ):
        raise PlatformError("Storage keyless account/endpoint verification failed")
    inventory = _json_cli(
        [
            "az",
            "rest",
            "--method",
            "get",
            "--url",
            identifier + "/tableServices/default/tables?api-version=2025-06-01",
        ],
        timeout,
    )
    if (
        not isinstance(inventory, dict)
        or not isinstance(inventory.get("value"), list)
        or any(
            not isinstance(row, dict) or not isinstance(row.get("name"), str)
            for row in inventory["value"]
        )
    ):
        raise PlatformError("Storage table inventory is invalid")
    names = {row["name"].split("/")[-1] for row in inventory["value"]}
    if not platform.TABLES.issubset(names):
        raise PlatformError("The eleven foundation tables must already exist; no tables created")
    return expected_endpoint


def seed_cloud(
    environment: str = "cfa-dev", *, apply: bool = False, timeout_seconds: int = 60
) -> int:
    """Plan by default; explicitly apply idempotent upserts of all eight CSV fixtures.

    All CSV rows and physical entities are validated before any CLI/SDK activity.
    The default plan performs only management-plane reads. Existing rows not in
    the fixtures, and orders/schedule/idempotency, are never changed.
    """
    if not isinstance(environment, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9-]{0,23}", environment
    ):
        raise PlatformError("Environment name must be 1-24 lowercase letters, digits, or hyphens")
    if type(apply) is not bool:
        raise PlatformError("apply must be a boolean")
    if type(timeout_seconds) is not int or timeout_seconds < 1:
        raise PlatformError("timeout_seconds must be a positive integer")
    try:
        fixtures = _read_seed(platform.ROOT / "data" / "seed")
        rows = {
            table: [dict(zip(SEED_COLUMNS[table], row, strict=True)) for row in fixtures[table]]
            for table in SEED_COLUMNS
        }
        for table, records in rows.items():
            for row in records:
                TableStore.entity_from_row(table, row)
    except (OSError, TypeError, ValueError):
        raise PlatformError(
            "Seed CSV validation failed; check all eight registered fixtures"
        ) from None
    values = platform.load_environment(environment)
    endpoint = _verify_binding(values, environment, timeout_seconds)
    if not apply:
        print("PLAN validated; no cloud writes or table creation.")
        for table, records in rows.items():
            print(f"{table}: {len(records)} rows")
        return 0
    try:
        with TableStore(endpoint, timeout_seconds=timeout_seconds) as store:
            for table, records in rows.items():
                count = store.upsert_rows(table, records)
                print(f"{table}: {count} rows upserted", flush=True)
    except TableStoreError as error:
        raise PlatformError(
            f"{error}. Cloud seeding stopped; acknowledged upserts may remain. "
            "Resolve the access/service failure before retrying; no rows deleted."
        ) from None
    print("Cloud seed upserts completed; mutable tables unchanged.")
    return 0
