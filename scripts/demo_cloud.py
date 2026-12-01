"""Attendee-scoped Azure setup. Every write requires --apply; no sign-in is performed.

Order: configure, platform, models, seed, knowledge, tools (approve exact plan),
toolbox, hosted, verify. Each defaults to a plan or metadata reads. Human login,
resource-provider registration, model terms/entitlements and regional quota are
prerequisites, not automatically changed. West US 3 is the validated demo region.
Hosted code deployment additionally needs the installed azd azure.ai.agents
extension >=1.0.0-beta.22, pwsh, and subscription access to hosted agents with
Python 3.13 remote build and Responses 2.0. No local Docker is required.
azd configures the new hosted instance identity's default inference/session
permissions; subscription deployment and role-assignment permissions are needed.
https://learn.microsoft.com/azure/foundry/agents/how-to/deploy-hosted-agent-code
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import shlex
from uuid import UUID

from scripts import azure_platform as platform


def validate_client_ip(value: str) -> str:
    try:
        address = ipaddress.IPv4Address(value)
        if not address.is_global or str(address) != value:
            raise ValueError
    except (ipaddress.AddressValueError, ValueError):
        raise platform.PlatformError("--client-ip must be one explicit public IPv4 address, not a CIDR") from None
    return str(address)


def _environment(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}", value):
        raise argparse.ArgumentTypeError("Use 1-24 lowercase letters, digits or hyphens")
    return value


def _uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except ValueError:
        raise argparse.ArgumentTypeError("An explicit UUID is required") from None


def _configure(args) -> int:
    client_ip = validate_client_ip(args.client_ip)
    try:
        vnet = ipaddress.IPv4Network(args.vnet_prefix, strict=True)
        subnet = ipaddress.IPv4Network(args.apps_subnet_prefix, strict=True)
        if not vnet.is_private or not subnet.subnet_of(vnet) or subnet.prefixlen != 26:
            raise ValueError
    except ValueError:
        raise platform.PlatformError("Choose a private VNet and a contained, dedicated /26 tools subnet") from None
    values = {
        "AZURE_SUBSCRIPTION_ID": args.subscription, "AZURE_PRINCIPAL_ID": args.principal,
        "AZURE_LOCATION": args.location, "AZURE_RESOURCE_GROUP": "rg-" + args.environment,
        "AZURE_CLIENT_IP": client_ip, "TOOLS_VNET_ADDRESS_PREFIX": str(vnet),
        "TOOLS_APPS_SUBNET_PREFIX": str(subnet),
    }
    if not args.apply:
        print(json.dumps({"mode": "plan", "environment": args.environment,
                          "values": values, "writes": False}, sort_keys=True))
        return 0
    account = platform.json_cli(["az", "account", "show"])
    if not isinstance(account, dict) or (
        account.get("id") != args.subscription or account.get("state") != "Enabled"
    ):
        raise platform.PlatformError("Select the requested enabled subscription manually before configure")
    directory = platform.ROOT / ".azure" / args.environment
    if any(p.is_symlink() for p in (directory, *directory.parents)):
        raise platform.PlatformError("azd environment paths must not be symlinks")
    if directory.exists():
        current = {}
        output = platform.run_cli([
            "azd", "env", "get-values", "--environment", args.environment, "--no-prompt",
        ])
        for line in output.splitlines():
            key, separator, raw = line.partition("=")
            if separator and key in {"AZURE_SUBSCRIPTION_ID", "AZURE_PRINCIPAL_ID", "AZURE_ENV_NAME"}:
                try:
                    parts = shlex.split(raw)
                except ValueError:
                    raise platform.PlatformError("Existing azd binding is malformed") from None
                if key in current or len(parts) != 1:
                    raise platform.PlatformError("Existing azd binding is ambiguous")
                current[key] = parts[0]
        if current != {"AZURE_SUBSCRIPTION_ID": args.subscription,
                       "AZURE_PRINCIPAL_ID": args.principal, "AZURE_ENV_NAME": args.environment}:
            raise platform.PlatformError("Existing environment identity differs; choose a fresh environment name")
        platform.run_cli(["azd", "env", "select", args.environment, "--no-prompt"])
    else:
        platform.run_cli([
            "azd", "env", "new", args.environment, "--subscription", args.subscription,
            "--location", args.location, "--no-prompt",
        ])
    platform.run_cli([
        "azd", "env", "set", *(f"{key}={value}" for key, value in values.items()),
        "--environment", args.environment, "--no-prompt",
    ])
    print("Nonsecret azd configuration saved. No Azure resource or identity was changed.")
    return 0


def _hosted(args) -> int:
    from scripts import model_deployments, stage_hosted, toolbox

    values = platform.load_environment(args.environment)
    target = model_deployments._binding(args.environment)
    name = target["account_id"].rsplit("/", 1)[-1]
    endpoint = values.get("AZURE_AI_PROJECT_ENDPOINT", "").rstrip("/")
    if endpoint != f"https://{name}.services.ai.azure.com/api/projects/field":
        raise platform.PlatformError("Hosted endpoint differs from the exact selected Foundry project")
    consumer = endpoint + "/toolboxes/contoso-field-tools/mcp?api-version=v1"
    if values.get("TOOLBOX_ENDPOINT", consumer) != consumer:
        raise platform.PlatformError("Existing Toolbox endpoint conflicts with the selected project")
    print(json.dumps(stage_hosted.stage_hosted(apply=False), sort_keys=True))
    print("Hosted plan: contoso-field-agent; nemotron-3-ultra; model-router; four-source Toolbox.")
    if not args.apply:
        print("No packaging, upload, publish, agent version or azd config write. Use --apply to deploy.")
        return 0
    budget = toolbox._Budget(600)
    binding = toolbox._binding(args.environment, budget)
    with toolbox._Session(binding, budget) as session:
        _, _, states, version = toolbox._plan(session, include_diagnosis=True)
        if version is None or any(state == "create" for state in states.values()):
            raise platform.PlatformError("Apply knowledge, tools and diagnosis-enabled Toolbox before hosted")
    if platform.verify_infra(args.environment, include_diagnosis=True):
        raise platform.PlatformError("Hosted deployment requires successful foundation/diagnosis verification")
    stage_hosted.stage_hosted(apply=True)
    platform.run_cli([
        "azd", "env", "set", "TOOLBOX_ENDPOINT", consumer,
        "--environment", args.environment, "--no-prompt",
    ])
    print("Deploying hosted code through azd; up to 1200s, no automatic retry.", flush=True)
    platform.run_cli([
        "azd", "deploy", "contoso-field-agent", "--environment", args.environment,
        "--timeout", "1200", "--no-prompt",
    ], timeout=1500)
    print("azd hosted deployment completed; live invocation and effective runtime access remain to verify.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    configure = commands.add_parser("configure", help="Plan or initialize an attendee's nonsecret azd environment")
    configure.add_argument("--environment", required=True, type=_environment)
    configure.add_argument("--subscription", required=True, type=_uuid)
    configure.add_argument("--principal", required=True, type=_uuid, help="Developer object ID; not application/client ID")
    configure.add_argument("--client-ip", required=True, help="Your explicit public IPv4 for data-plane firewall access")
    configure.add_argument("--location", required=True, choices=["westus3"])
    configure.add_argument("--vnet-prefix", default="10.43.0.0/23", help="Review non-overlap before applying")
    configure.add_argument("--apps-subnet-prefix", default="10.43.0.0/26")
    configure.add_argument("--apply", action="store_true")
    for command, help_text in (
        ("platform", "Foundation plan; --apply provisions billed resources"),
        ("models", "Check exact catalog pins, provider terms and quota; --apply creates missing models"),
        ("seed", "Plan fixture upserts; --apply seeds eight tables, preserving mutable tables"),
        ("knowledge", "Plan manuals and Search Knowledge; --apply uploads and ingests"),
        ("tools", "Read-only immutable-image CPU MCP plan; apply requires its exact --approved-plan"),
        ("toolbox", "Plan four sources including deep_diagnosis; --apply creates and checks auth"),
        ("hosted", "Plan allowlisted Responses code stage; --apply stages and azd deploys"),
        ("verify", "Read-only foundation metadata; no inference or business tool calls"),
    ):
        child = commands.add_parser(command, help=help_text, description=help_text)
        child.add_argument("--environment", required=True, type=_environment)
        if command != "verify":
            child.add_argument("--apply", action="store_true")
        if command == "tools":
            child.add_argument("--approved-plan", help="Exact plan_id from a prior read-only tools invocation")
        if command == "verify":
            child.add_argument("--diagnosis", action="store_true", help="Also verify work-orders identity/project/router metadata")
    args = parser.parse_args(argv)
    try:
        if args.command == "configure":
            return _configure(args)
        if args.command == "hosted":
            return _hosted(args)
        if args.command == "platform":
            return platform.provision_platform(args.environment, apply=args.apply)
        if args.command == "models":
            from scripts.model_deployments import deploy_models

            return deploy_models(args.environment, apply=args.apply)
        if args.command == "seed":
            from scripts.cloud_data import seed_cloud

            return seed_cloud(args.environment, apply=args.apply)
        if args.command == "knowledge":
            from scripts.knowledge import setup_knowledge

            return setup_knowledge(args.environment, apply=args.apply)
        if args.command == "tools":
            from scripts.tool_deployments import deploy_tools

            if args.apply and not args.approved_plan:
                raise platform.PlatformError("Run tools without --apply, then approve its exact --approved-plan")
            return deploy_tools(args.environment, apply=args.apply, approved_plan=args.approved_plan)
        if args.command == "toolbox":
            from scripts.toolbox import setup_toolbox

            return setup_toolbox(args.environment, apply=args.apply, include_diagnosis=True)
        return platform.verify_infra(args.environment, include_diagnosis=args.diagnosis)
    except platform.PlatformError as error:
        print(f"Cloud operation stopped: {error}")
        return 1
    except (OSError, ValueError):
        print("Cloud operation stopped: invalid or unavailable local input; diagnostics withheld")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
