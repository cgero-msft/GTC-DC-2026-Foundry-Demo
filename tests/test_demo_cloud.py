"""Injected cloud orchestration checks; no Azure account, credential or API calls."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from uuid import uuid4

import pytest

from scripts import azure_platform as platform
from scripts import demo_cloud as cloud

SUBSCRIPTION = "11111111-1111-4111-8111-111111111111"
PRINCIPAL = "22222222-2222-4222-8222-222222222222"


def configure_arguments():
    return ["configure", "--environment", "attendee", "--subscription", SUBSCRIPTION,
            "--principal", PRINCIPAL, "--client-ip", "8.8.8.8", "--location", "westus3"]


@pytest.mark.parametrize("command,module,function", [
    ("platform", "azure_platform", "provision_platform"),
    ("models", "model_deployments", "deploy_models"),
    ("seed", "cloud_data", "seed_cloud"),
    ("knowledge", "knowledge", "setup_knowledge"),
    ("tools", "tool_deployments", "deploy_tools"),
    ("toolbox", "toolbox", "setup_toolbox"),
])
def test_cloud_defaults_are_read_only(monkeypatch, command, module, function):
    calls = []
    helper = importlib.import_module("scripts." + module)
    monkeypatch.setattr(helper, function, lambda *args, **kwargs: calls.append((args, kwargs)) or 0)
    assert cloud.main([command, "--environment", "attendee"]) == 0
    assert calls[0][0] == ("attendee",)
    assert calls[0][1]["apply"] is False
    if command == "toolbox":
        assert calls[0][1]["include_diagnosis"] is True


def test_tools_requires_explicit_plan_before_apply(monkeypatch):
    from scripts import tool_deployments

    calls = []
    monkeypatch.setattr(tool_deployments, "deploy_tools", lambda *a, **k: calls.append(k) or 0)
    assert cloud.main(["tools", "--environment", "attendee", "--apply"]) == 1
    assert calls == []
    assert cloud.main(["tools", "--environment", "attendee", "--apply", "--approved-plan", "abc"]) == 0
    assert calls == [{"apply": True, "approved_plan": "abc"}]


def test_configure_plan_does_not_read_account_or_write_state(monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("A configure plan must not invoke a CLI")

    monkeypatch.setattr(platform, "run_cli", forbidden)
    monkeypatch.setattr(platform, "json_cli", forbidden)
    assert cloud.main(configure_arguments()) == 0
    assert json.loads(capsys.readouterr().out)["writes"] is False


@pytest.mark.parametrize("option", ["--environment", "--subscription", "--principal", "--client-ip", "--location"])
def test_configure_requires_explicit_attendee_context(option):
    arguments = configure_arguments()
    offset = arguments.index(option)
    del arguments[offset:offset + 2]
    with pytest.raises(SystemExit) as error:
        cloud.main(arguments)
    assert error.value.code == 2


def test_configure_rejects_wrong_active_subscription_before_mutation(monkeypatch):
    monkeypatch.setattr(platform, "json_cli", lambda args: {"id": str(uuid4()), "state": "Enabled"})
    monkeypatch.setattr(platform, "run_cli", lambda *a, **k: pytest.fail("No mutation permitted"))
    assert cloud.main([*configure_arguments(), "--apply"]) == 1


def test_configure_apply_only_sets_nonsecret_attendee_values(monkeypatch):
    calls = []
    monkeypatch.setattr(platform, "ROOT", platform.ROOT / ".runtime" / "tests" / str(uuid4()))
    monkeypatch.setattr(platform, "json_cli", lambda args: {"id": SUBSCRIPTION, "state": "Enabled"})
    monkeypatch.setattr(platform, "run_cli", lambda args, **k: calls.append(args) or "")
    assert cloud.main([*configure_arguments(), "--apply"]) == 0
    assert [args[1:3] for args in calls] == [["env", "new"], ["env", "set"]]
    assert "AZURE_SUBSCRIPTION_ID=" + SUBSCRIPTION in calls[-1]
    assert not any("KEY=" in value or "TOKEN=" in value or "SECRET=" in value for args in calls for value in args)


@pytest.mark.parametrize("address", ["10.0.0.1", "127.0.0.1", "0.0.0.0", "8.8.8.8/32", "::1"])
def test_firewall_requires_one_public_ipv4(address):
    with pytest.raises(platform.PlatformError):
        cloud.validate_client_ip(address)


def test_environment_rejects_foreign_subscription_and_resource_group(monkeypatch):
    values = {"AZURE_ENV_NAME": "attendee", "AZURE_LOCATION": "westus3",
              "AZURE_SUBSCRIPTION_ID": SUBSCRIPTION, "AZURE_PRINCIPAL_ID": PRINCIPAL,
              "AZURE_RESOURCE_GROUP": "rg-attendee"}
    monkeypatch.setattr(platform, "run_cli", lambda *a, **k: "\n".join(f'{k}="{v}"' for k, v in values.items()))
    monkeypatch.setattr(platform, "json_cli", lambda args: {"id": str(uuid4()), "state": "Enabled"})
    with pytest.raises(platform.PlatformError, match="Active Azure subscription"):
        platform.load_environment("attendee")
    values["AZURE_RESOURCE_GROUP"] = "rg-other"
    with pytest.raises(platform.PlatformError, match="Resource group"):
        platform.load_environment("attendee")


def test_tools_exact_plan_mismatch_never_reads_or_creates_key(monkeypatch, capsys):
    from scripts import tool_deployments as tools

    monkeypatch.setattr(tools, "_environment", lambda *a: {"TOOLS_IDENTITY_ID": "id"})
    monkeypatch.setattr(tools, "_resource", lambda *a: {"properties": {"clientId": "client"}})
    monkeypatch.setattr(tools, "_discover", lambda *a: {"plan_id": "current", "blockers": [], "apps": []})
    monkeypatch.setattr(tools, "_key", lambda *a, **k: pytest.fail("Unapproved key read"))
    with pytest.raises(platform.PlatformError, match="exact current plan_id"):
        tools.deploy_tools("attendee", apply=True, approved_plan="stale")
    assert "current" in capsys.readouterr().out


def test_hosted_stage_is_allowlisted_and_plan_never_writes(monkeypatch):
    from scripts import stage_hosted

    root = Path(__file__).resolve().parents[1] / ".runtime" / "tests" / str(uuid4())
    files = {
        "src\\hosted\\main.py": "pass\n", "src\\hosted\\requirements.txt": "httpx==0.28.1\n",
        "src\\field_agent\\__init__.py": "", "src\\field_agent\\instructions.md": "Synthetic demo",
        "src\\diagnosis_cache\\__init__.py": "", "src\\diagnosis_cache\\demo_config.json": "{}",
        "src\\field_agent\\.env": "not-for-upload", "data\\example.csv": "not-for-upload",
    }
    for name, value in files.items():
        path = root / Path(*name.split("\\"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
    monkeypatch.setattr(stage_hosted, "ROOT", root)
    plan = stage_hosted.stage_hosted()
    assert not (root / "build").exists()
    assert stage_hosted.stage_hosted(apply=True)["sha256"] == plan["sha256"]
    staged = root / "build" / "hosted"
    assert {p.relative_to(staged) for p in staged.rglob("*") if p.is_file()} == {
        Path("main.py"), Path("requirements.txt"), Path("field_agent") / "__init__.py",
        Path("field_agent") / "instructions.md", Path("diagnosis_cache") / "__init__.py",
        Path("diagnosis_cache") / "demo_config.json",
    }


def test_tools_context_includes_diagnosis_resources(monkeypatch):
    from scripts import tool_deployments as tools

    root = Path(__file__).resolve().parents[1] / ".runtime" / "tests" / str(uuid4())
    required = ["pyproject.toml", "src\\mcp_servers\\Dockerfile", "config\\models.json",
                "src\\diagnosis_cache\\demo_config.json", "src\\field_agent\\instructions.md",
                "src\\field_agent\\local_instructions.md", "data\\seed\\fixture.csv"]
    for name in required:
        path = root / Path(*name.split("\\"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(tools, "ROOT", root)
    paths = {path.relative_to(root) for path in tools._context_files()}
    assert {Path(*name.split("\\")) for name in required}.issubset(paths)
    monkeypatch.setattr(tools, "_env_path", lambda environment: root / ".runtime" / "stage" / ".env")
    stage = tools._stage_context({"image": {"context_sha256": tools._context_digest()}}, "attendee")
    assert (stage / "config" / "models.json").is_file()
    assert (stage / "src" / "diagnosis_cache" / "demo_config.json").is_file()
    assert (stage / ".dockerignore").read_text(encoding="utf-8").splitlines() == tools.CONTEXT_RULES


def test_diagnosis_runtime_uses_actual_server_setting_names():
    from scripts.tool_deployments import _runtime_environment

    rows = _runtime_environment({"STORAGE_TABLE_ENDPOINT": "https://table/", "TOOLS_IDENTITY_CLIENT_ID": PRINCIPAL,
                                 "AZURE_AI_PROJECT_ENDPOINT": "https://project/"}, "work-orders", "host")
    settings = {row["name"]: row for row in rows}
    assert settings["MCP_DIAGNOSIS_ENABLED"]["value"] == "1"
    assert settings["AZURE_AI_PROJECT_ENDPOINT"]["value"] == "https://project/"
    assert settings["ROUTER_DEPLOYMENT"]["value"] == "model-router"


def test_hosted_plan_cannot_package_write_env_or_deploy(monkeypatch):
    from scripts import model_deployments, stage_hosted

    identifier = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg-attendee/providers/Microsoft.CognitiveServices/accounts/aif-attendee"
    monkeypatch.setattr(platform, "load_environment", lambda name: {
        "AZURE_AI_PROJECT_ENDPOINT": "https://aif-attendee.services.ai.azure.com/api/projects/field",
    })
    monkeypatch.setattr(model_deployments, "_binding", lambda name: {"account_id": identifier})
    staged = []
    monkeypatch.setattr(stage_hosted, "stage_hosted", lambda **kwargs: staged.append(kwargs) or {"mode": "plan"})
    monkeypatch.setattr(platform, "run_cli", lambda *a, **k: pytest.fail("No hosted write without --apply"))
    assert cloud.main(["hosted", "--environment", "attendee"]) == 0
    assert staged == [{"apply": False}]


def test_role_matcher_preserves_data_action_exclusions():
    role = {"permissions": [{"dataActions": ["Microsoft.Example/*"],
                             "notDataActions": ["Microsoft.Example/private/*"]}]}
    assert platform._covers(role, "microsoft.example/public/read", data=True)
    assert not platform._covers(role, "Microsoft.Example/private/read", data=True)
