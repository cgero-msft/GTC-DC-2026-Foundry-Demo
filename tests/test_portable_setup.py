import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import demo
from scripts.local_sdk_config import isolated_config


def test_help_and_default_setup_never_run_external_commands(monkeypatch):
    monkeypatch.setattr(demo, "invoke", lambda *_a, **_kw: pytest.fail("No side effects allowed"))
    assert demo.main(["setup"]) == 0
    with pytest.raises(SystemExit) as result:
        demo.main(["--help"])
    assert result.value.code == 0


def test_installation_keeps_sdk_separate_and_applies_only_version_constraints(monkeypatch):
    calls = []
    monkeypatch.setattr(demo, "invoke", lambda command, **kwargs: calls.append(command))
    assert demo.setup(install=True) == 0
    installs = [command for command in calls if command[1:4] == ["-m", "pip", "install"]]
    assert len(installs) == 2
    paths = [Path(command[command.index("--constraint") + 1]) for command in installs]
    assert {path.name for path in paths} == {"clients-py313.txt", "sdk25-py313.txt"}
    assert installs[0][0] != installs[1][0]
    assert all(path.is_relative_to(demo.ROOT) and path.is_file() for path in paths)
    assert all("@ file:" not in path.read_text("utf-8") and "://" not in path.read_text("utf-8") for path in paths)


def test_new_clone_paths_do_not_require_the_author_workspace():
    from local_runtime import model_manager
    from local_runtime.manuals import local_path
    from scripts import floor_qualification

    assert model_manager.OUTPUTS == demo.ROOT
    assert floor_qualification.PROJECT == floor_qualification.SOURCE == demo.ROOT
    path = demo.ROOT / ".runtime" / "example" / "manuals.db"
    assert local_path(path) == path
    with pytest.raises(Exception, match="repository"):
        local_path(demo.ROOT.parent / "outside.db")


def test_sdk_configuration_is_private_loopback_only_and_repository_owned():
    from scripts import local_sdk_config as config

    class Configuration:
        @staticmethod
        def WebService(**kwargs):
            return kwargs

        def __init__(self, **kwargs):
            self.values = kwargs

        def validate(self):
            pass

    sdk = SimpleNamespace(Configuration=Configuration)
    root = demo.ROOT / ".runtime" / "test-sdk-config"
    value = isolated_config(sdk, "http://127.0.0.1:12345", sdk_root=root)
    assert value.values["use_shared_host"] is False
    assert value.values["disable_nonessential_telemetry"] is True
    assert Path(value.values["model_cache_dir"]).is_relative_to(demo.ROOT)
    for url in ("http://0.0.0.0:12345", "https://example.com:12345", "http://127.0.0.1:12345?token=value"):
        with pytest.raises(ValueError):
            isolated_config(sdk, url, sdk_root=root)
    with pytest.raises(ValueError):
        config.isolated_config(sdk, sdk_root=demo.ROOT.parent)


def test_model_download_requires_explicit_license_acknowledgement():
    from scripts.prepare_models import prepare

    with pytest.raises(ValueError, match="accept-model-terms"):
        prepare(download=True, accept_terms=False, sdk=object())


def test_dependency_constraint_names_are_unique_and_contain_no_paths():
    import re

    for path in (demo.ROOT / "requirements").glob("*.txt"):
        rows = [line for line in path.read_text("utf-8").splitlines() if line and not line.startswith("#")]
        assert all(re.fullmatch(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.+!-]+", row) for row in rows)
        names = [re.sub(r"[-_.]+", "-", row.split("==")[0]).lower() for row in rows]
        assert len(names) == len(set(names))


def test_selected_environment_is_explicit_and_never_escapes_repo():
    for name in (None, "..", "../private", "C:\\private", "bad_name"):
        with pytest.raises(ValueError):
            demo.environment_file(name)


def test_selected_context_ignores_stale_project_and_telemetry_environment(monkeypatch, tmp_path):
    import os

    from scripts.floor_observability import project_endpoint

    path = tmp_path / "metadata.env"
    path.write_text('AZURE_AI_PROJECT_ENDPOINT="https://attendee.invalid/project"\n', "utf-8")
    monkeypatch.setenv("AZURE_AI_PROJECT_ENDPOINT", "https://stale.invalid/project")
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "unrelated-process-only-test")
    assert project_endpoint(path) == "https://attendee.invalid/project"
    with demo.selected_cloud_context(path):
        assert os.environ["AZURE_AI_PROJECT_ENDPOINT"] == "https://attendee.invalid/project"
        assert os.environ["APPLICATIONINSIGHTS_CONNECTION_STRING"] == ""
    assert os.environ["AZURE_AI_PROJECT_ENDPOINT"] == "https://stale.invalid/project"
    assert os.environ["APPLICATIONINSIGHTS_CONNECTION_STRING"] == "unrelated-process-only-test"


def test_public_questions_and_expectations_are_integrity_bound():
    import hashlib

    contract = json.loads((demo.ROOT / "eval.yaml").read_text("utf-8"))
    for file, key in (("questions.jsonl", "questions_sha256"), ("expectations.json", "predictions_sha256")):
        assert hashlib.sha256((demo.ROOT / "evals" / file).read_bytes()).hexdigest() == contract["comparison"][key]
    rows = [json.loads(line) for line in (demo.ROOT / "evals" / "questions.jsonl").read_text("utf-8").splitlines()]
    assert len(rows) == len({row["id"] for row in rows}) == 15


def test_stopped_or_error_ui_cannot_be_captured_as_a_complete_evaluation_answer():
    from scripts.floor_evaluation import capture_complete

    done = [{"type": "done"}]
    assert capture_complete(200, done, {"turn_state": "done", "javascript_errors": []})
    assert not capture_complete(200, done, {"turn_state": "stopped", "javascript_errors": []})
    assert not capture_complete(200, [{"type": "error"}, *done], {"turn_state": "done", "javascript_errors": []})
    assert not capture_complete(200, done, {"turn_state": "done", "javascript_errors": ["fixture error"]})
