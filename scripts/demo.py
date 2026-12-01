"""Attendee entrypoint. Help and doctor never authenticate, download or record."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
RUNTIME = ROOT / ".runtime"


def python_in(venv):
    return venv / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")


def invoke(command, **kwargs):
    return subprocess.run(command, cwd=ROOT, check=True, **kwargs)


def setup(install=False):
    if not install:
        print("No installation performed. Use setup --install for repository-local Python environments; no Azure, model download or device action.")
        return 0
    if sys.version_info[:2] != (3, 13):
        raise ValueError("Use CPython 3.13 to reproduce the pinned demo dependencies.")
    for location, requirements, constraints in (
        (RUNTIME / "venv", ["-e", ".[local,diagnosis,dev,floor-observe,floor-ui-test]"], "clients-py313.txt"),
        (RUNTIME / "sdk" / ".venv", ["foundry-local-sdk==2.5.0"], "sdk25-py313.txt"),
    ):
        executable = python_in(location)
        if not executable.exists():
            invoke([sys.executable, "-m", "venv", str(location)])
        invoke([str(executable), "-m", "pip", "install", "--timeout", "60", "--retries", "5",
                "--constraint", str(ROOT / "requirements" / constraints), *requirements])
    print("Python environments prepared. Run .runtime\\venv\\Scripts\\python.exe scripts\\demo.py doctor next on Windows.")
    return 0


def doctor():
    packages = {}
    for name in ("agent-framework-core", "azure-ai-projects", "psutil", "fastapi", "playwright"):
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            packages[name] = None
    result = {"python": platform.python_version(), "platform": platform.platform(),
        "architecture": platform.machine(), "local_floor_supported_os": os.name == "nt",
        "sdk_environment_present": python_in(RUNTIME / "sdk" / ".venv").is_file(),
        "tools": {name: shutil.which(name) is not None for name in ("az", "azd", "pwsh")},
        "dependencies": packages, "snapshot_present": (RUNTIME / "snapshot" / "snapshot.json").is_file(),
        "cloud_access_verified": False, "model_cache_verified": False,
        "actions": "read-only local inspection; no sign-in, model, network probe, microphone or adapter changes"}
    print(json.dumps(result, indent=2))
    return 0 if (all(packages.values()) and sys.version_info[:2] == (3, 13)
                 and result["sdk_environment_present"] and result["local_floor_supported_os"]) else 2


def environment_file(environment):
    if not environment or Path(environment).name != environment or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in environment):
        raise ValueError("Pass an attendee environment name containing lowercase letters, digits and hyphens.")
    path = ROOT / ".azure" / environment / ".env"
    if not path.is_file():
        raise ValueError("No attendee environment metadata exists. Complete cloud configure/provision first.")
    return path


@contextmanager
def selected_cloud_context(path):
    from scripts.floor_observability import project_endpoint
    from scripts.floor_qualification import environment

    with environment({"AZURE_AI_PROJECT_ENDPOINT": project_endpoint(path),
                      "APPLICATIONINSIGHTS_CONNECTION_STRING": ""}):
        yield


def freeze_snapshot(snapshot):
    config = json.loads((ROOT / "eval.yaml").read_text("utf-8"))
    questions = ROOT / config["dataset"]["local_uri"]
    expectations = ROOT / "evals" / "expectations.json"
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    if digest(questions) != config["comparison"]["questions_sha256"] or digest(expectations) != config["comparison"]["predictions_sha256"]:
        raise ValueError("Public evaluation contract changed; freeze new questions before collecting answers.")
    value = {"snapshot_hashes": {name: digest(snapshot / name) for name in ("field.db", "manuals.db", "snapshot.json")},
             "questions_sha256": digest(questions), "expectations_sha256": digest(expectations),
             "scope": "Fresh attendee snapshot frozen before any scored run; no author's responses or scores."}
    path = snapshot / "evaluation-freeze.json"
    if path.exists():
        if json.loads(path.read_text("utf-8")) != value:
            raise ValueError("Existing evaluation freeze differs; no overwrite permitted.")
    else:
        with path.open("x", encoding="utf-8") as output:
            json.dump(value, output, indent=2)


def prepare_local(source, environment, snapshot=None):
    from local_runtime.snapshot import snapshot_local

    if source == "cloud" and not environment:
        raise ValueError("Cloud snapshot preparation requires --environment from your subscription.")
    target = snapshot or RUNTIME / "snapshot"
    target = (ROOT / target).resolve() if not target.is_absolute() else target
    result = snapshot_local(environment or "attendee", source=source, apply=True, data_dir=target)
    freeze_snapshot(target)
    print(json.dumps(result, indent=2))
    return 0


def make_voice_fixture():
    import wave

    from scripts.local_rehearsal import COLD

    if os.name != "nt":
        raise ValueError("The local SAPI fixture generator requires Windows. Bring your own 16kHz mono PCM16 WAV on other systems.")
    path = RUNTIME / "speech" / "scripted-question.wav"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        script = """$ErrorActionPreference='Stop'; Add-Type -AssemblyName System.Speech
$voice=New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
 $format=New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000,[System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,[System.Speech.AudioFormat.AudioChannel]::Mono)
 $voice.SetOutputToWaveFile($env:CFA_FIXTURE_TARGET,$format)
 $voice.Speak($env:CFA_FIXTURE_TEXT)
} finally {$voice.Dispose()}
"""
        invoke(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
               env={**os.environ, "CFA_FIXTURE_TARGET": str(path), "CFA_FIXTURE_TEXT": COLD}, timeout=60)
    with wave.open(str(path), "rb") as audio:
        if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth(), audio.getcomptype()) != (16000, 1, 2, "NONE"):
            raise ValueError("Generated WAV does not match the ASR format; existing evidence preserved.")
    print(json.dumps({"wav": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "microphone_used": False}))
    return 0


def local(args):
    if args.action == "prepare":
        return prepare_local(args.source, args.environment, args.snapshot)
    if args.action == "voice-fixture":
        return make_voice_fixture()
    if args.action == "models":
        executable = python_in(RUNTIME / "sdk" / ".venv")
        if not executable.is_file():
            raise ValueError("SDK environment missing. Run setup --install first.")
        command = [str(executable), "-B", str(ROOT / "scripts" / "prepare_models.py")]
        command.extend(flag for enabled, flag in ((args.prepare, "--prepare"), (args.accept_model_terms, "--accept-model-terms"), (args.voice, "--voice")) if enabled)
        return invoke(command).returncode
    if os.name != "nt":
        raise ValueError("The measured offline floor requires Windows and an NVIDIA GPU; this checkout does not claim another platform qualified.")
    snapshot = args.snapshot if args.snapshot.is_absolute() else ROOT / args.snapshot
    common = ["--sdk-root", str(RUNTIME / "sdk"), "--snapshot", str(snapshot),
              "--evidence-root", str(RUNTIME / "evidence")]
    if args.action == "run":
        from scripts.floor_console import main as floor_main

        if args.auto_switch or args.telemetry:
            common += ["--enable-telemetry", "--project-env-file", str(environment_file(args.environment))]
        common += ["--summary", "off", "--auto-switch", "on" if args.auto_switch else "off",
                   "--voice-input", "on" if args.voice else "off"]
        if args.microphone_device is not None:
            common += ["--microphone-device", str(args.microphone_device)]
        return floor_main(common)
    if args.action == "rehearse":
        from scripts.rehearse_floor import add_arguments, execute

        parser = argparse.ArgumentParser()
        add_arguments(parser)
        return execute(parser.parse_args(common + ["--runs", str(args.runs), "--mechanics-only"]))
    if args.action == "qualify":
        from scripts.floor_qualification import add_arguments, execute

        parser = argparse.ArgumentParser()
        add_arguments(parser)
        return execute(parser.parse_args(common + ["--project-env-file", str(environment_file(args.environment)), "--run" if args.run else "--check-only"]))
    if args.action == "voice-qualify":
        command = [sys.executable, "-B", str(ROOT / "scripts" / "qualify_floor_voice.py"),
                   "--snapshot", str(snapshot), "--project-env-file", str(environment_file(args.environment)),
                   "--run" if args.run else "--check-only"]
        if args.microphone_device is not None:
            command += ["--microphone-device", str(args.microphone_device)]
        return invoke(command).returncode
    raise ValueError("Unsupported local action.")


def parser():
    root = argparse.ArgumentParser(description="GTC-DC 2026 Foundry Demo: explicit preparation, owned local inference, and attendee-scoped Azure resources.")
    commands = root.add_subparsers(dest="command", required=True)
    setup_parser = commands.add_parser("setup", help="Create local Python environments; no model or Azure resources.")
    setup_parser.add_argument("--install", action="store_true")
    commands.add_parser("doctor", help="Read-only local prerequisites; never authenticates.")
    commands.add_parser("cloud", help="Attendee-scoped Azure preparation; use cloud --help.", add_help=False)
    commands.add_parser("evaluate", help="Frozen cloud/laptop evaluation; use evaluate --help.", add_help=False)
    commands.add_parser("verify", help="Check the publishable tree for private files and bindings.")
    local_parser = commands.add_parser("local")
    actions = local_parser.add_subparsers(dest="action", required=True)
    prepare = actions.add_parser("prepare", help="Create an immutable local snapshot and pre-score evaluation freeze.")
    prepare.add_argument("--source", choices=("fixtures", "cloud"), default="fixtures")
    prepare.add_argument("--environment")
    prepare.add_argument("--snapshot", type=Path, default=RUNTIME / "snapshot", help="New immutable snapshot path inside the clone.")
    models = actions.add_parser("models", help="Inspect exact official model metadata; download only explicitly.")
    models.add_argument("--prepare", action="store_true")
    models.add_argument("--accept-model-terms", action="store_true")
    models.add_argument("--voice", action="store_true")
    run = actions.add_parser("run", help="Serve /floor, offline-ready once prepared.")
    run.add_argument("--auto-switch", action="store_true")
    run.add_argument("--voice", action="store_true")
    run.add_argument("--telemetry", action="store_true")
    run.add_argument("--environment")
    run.add_argument("--microphone-device", type=int)
    run.add_argument("--snapshot", type=Path, default=RUNTIME / "snapshot")
    rehearse = actions.add_parser("rehearse")
    rehearse.add_argument("--runs", choices=(1, 5), type=int, default=1)
    rehearse.add_argument("--snapshot", type=Path, default=RUNTIME / "snapshot")
    for name in ("qualify", "voice-qualify"):
        item = actions.add_parser(name, help="Default online checks only; --run waits for human physical OFFLINE.")
        item.add_argument("--environment", required=True)
        item.add_argument("--run", action="store_true")
        item.add_argument("--snapshot", type=Path, default=RUNTIME / "snapshot")
        if name == "voice-qualify":
            item.add_argument("--microphone-device", type=int)
    actions.add_parser("voice-fixture", help="Generate a local scripted WAV, never records a microphone.")
    return root


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if argv and argv[0] == "cloud":
            from scripts.demo_cloud import main as cloud_main

            return cloud_main(argv[1:])
        if argv and argv[0] == "evaluate":
            from scripts.demo_evaluate import main as evaluate_main

            return evaluate_main(argv[1:])
        args = parser().parse_args(argv)
        if args.command == "setup":
            return setup(args.install)
        if args.command == "doctor":
            return doctor()
        if args.command == "verify":
            from tools.release_check import main as verify_main

            return verify_main([])
        networked = args.action in {"qualify", "voice-qualify"} or (
            args.action == "run" and (args.auto_switch or args.telemetry))
        if networked:
            with selected_cloud_context(environment_file(args.environment)):
                return local(args)
        return local(args)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"Stopped ({type(error).__name__}): {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
