"""Online pre-arm, then human physical OFFLINE -> five WAV cases -> real PTT UI."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from scripts.floor_qualification import (
    MODEL,
    PROJECT,
    Components,
    fresh_directory,
    resolve_environment_file,
    wait_state,
)
from scripts.floor_sdk_server import write
from scripts.floor_speech_owner import SPEECH_VARIANT


def console_command(args, directory, environment_file, network_target, storage):
    command = [sys.executable, "-B", str(ROOT / "scripts" / "floor_console.py"),
        "--sdk-root", str(args.sdk_root), "--snapshot", str(args.snapshot),
        "--evidence-root", str(directory / "console"), "--project-env-file", str(environment_file),
        "--network-target-file", str(network_target), "--telemetry-cache", storage["cache_directory"],
        "--variant", MODEL, "--summary", "off", "--auto-switch", "off", "--enable-telemetry",
        "--voice-input", "on", "--speech-variant", SPEECH_VARIANT,
        "--qualify-voice-wav", str(args.wav), "--voice-cases", "5"]
    if args.microphone_device is not None:
        command.extend(["--microphone-device", str(args.microphone_device)])
    return command


def check_cached(args, directory, variant):
    result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / "floor_speech_probe.py"),
        "--sdk-root", str(args.sdk_root), "--evidence-root", str(directory / "cache-checks"),
        "--variant", variant], cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, encoding="utf-8", check=False, timeout=180)
    if result.returncode:
        raise RuntimeError("Official cached-model metadata check failed; no model load/download attempted. Preserve cache-check evidence.")
    rows = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    metadata = next((row["result"] for row in rows if "result" in row), None)
    if metadata is None or metadata["id"] != variant or not metadata["is_cached"] or metadata["loaded_for_run"]:
        raise RuntimeError("Exact ASR/chat variant is not confirmed cached without load; prepare it online first.")
    return metadata


def execute(args):
    from local_runtime.telemetry_storage import prepare_telemetry_storage, write_telemetry_location
    from scripts.floor_console import wait_for_console_exit
    from scripts.floor_observability import OfflinePreparationError, prepare_offline_configuration

    directory = fresh_directory(args.evidence_root, "voice-arm")
    print(json.dumps({"evidence_directory": str(directory), "model_started": False}), flush=True)
    try:
        if not args.wav.is_file() or not 1 <= args.wait_seconds <= 600:
            raise ValueError("An existing generated --wav and wait between1and600seconds are required.")
        if args.microphone_device is not None and args.microphone_device < 0:
            raise ValueError("Microphone input index must be nonnegative; no device will be changed automatically.")
        write(directory / "hypothesis.json", {"hypothesis": "Both cached models cold-start under human-verified R3 OFFLINE; five raw WAV cases pass before a separate live microphone turn.",
            "prediction": "Five consecutive unchanged transcripts/native F2 passes, genuine cache replay and clean ownership; microphone remains human-unverified until a real PTT submission.",
            "scope": "No adapter, privacy setting, auth mode or source data changes; no model in default/check-only.",
            "interaction_approved": "Record while holding the key; release to transcribe, review the exact text, then Ask (recommended)"})
        cached = [check_cached(args, directory, variant) for variant in (SPEECH_VARIANT, MODEL)]
        env_file = resolve_environment_file(args.project_env_file)
        target_file = directory / "network-target.json"
        prepared = prepare_offline_configuration(env_file, target_file)
        storage = prepare_telemetry_storage(PROJECT)
        write_telemetry_location(directory, storage)
        write(directory / "pre-arm.json", {"cached_models": cached, "environment_file": str(env_file),
            "snapshot": str(args.snapshot), "chat_variant": MODEL, "speech_variant": SPEECH_VARIANT,
            "snapshot_hashes": {name: hashlib.sha256((args.snapshot / name).read_bytes()).hexdigest()
                                for name in ("field.db", "manuals.db", "snapshot.json")},
            "source_pins": {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in (
                "src\\field_agent\\floor_agent.py", "src\\local_runtime\\floor_relevance.py",
                "src\\local_runtime\\console.py", "src\\local_runtime\\floor_speech.py",
                "src\\local_runtime\\floor_speech_native.py", "src\\local_runtime\\voice.py",
                "src\\local_runtime\\static\\floor.js", "scripts\\floor_console.py",
                "scripts\\floor_speech_owner.py", "scripts\\floor_speech_worker.py",
                "scripts\\floor_voice_qualification.py", "scripts\\qualify_floor_voice.py",
                "scripts\\finalize_floor_voice.py")},
            "network_target_file": str(target_file), "wav": str(args.wav),
            "ingestion_target_sha256": hashlib.sha256(prepared.ingestion_host.encode("utf-8")).hexdigest(),
            "wav_sha256": hashlib.sha256(args.wav.read_bytes()).hexdigest(),
            "monitor_token_expiry": prepared.token_expiry, "model_started": False,
            "microphone_opened": False, "adapters_changed_by_script": False,
            "microphone_device": args.microphone_device, "configuration_in_ram_only": True})
        if not args.run:
            print("ONLINE check-only passed: both official variants cached, real SDK lease/write probe and existing monitor credential checked. NO model, microphone or adapter action. Use --run explicitly to arm.", flush=True)
            return 0
        print("Armed with telemetry configuration held only in RAM. Unplug physical Ethernet/dock links and enable airplane mode yourself. Waiting for verified physical-link/probe OFFLINE; no model or microphone has started.", flush=True)
        target = hashlib.sha256(prepared.ingestion_host.encode("utf-8")).hexdigest()
        observation, _ = asyncio.run(wait_state(Components(), prepared.ingestion_host, directory,
                                               "OFFLINE", target, args.wait_seconds))
        write(directory / "before-model-start.json", {"network": observation, "model_started": False,
                                                     "adapters_changed_by_script": False})
        print("Physical OFFLINE verified. Starting cached speech + qualified7B and five WAV cases. No microphone is opened during that batch. The real PTT page starts after the batch passes.", flush=True)
        process = subprocess.Popen(console_command(args, directory, env_file, target_file, storage), cwd=ROOT,
            env={**os.environ, "APPLICATIONINSIGHTS_CONNECTION_STRING": prepared.connection_string,
                 "PYTHONDONTWRITEBYTECODE": "1"})
        return wait_for_console_exit(process)
    except OfflinePreparationError as error:
        write(directory / "preparation-error.json", {"phase": error.phase, "error_type": error.error_type,
                                                      "http_status": error.http_status})
        print("Offline preparation unavailable; no sign-in, identity change or model fallback attempted.", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, ValueError, TimeoutError) as error:
        write(directory / "arm-error.json", {"error_type": type(error).__name__, "detail": str(error)})
        print(str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--run", action="store_true")
    modes.add_argument("--check-only", action="store_true")
    parser.add_argument("--sdk-root", type=Path, default=PROJECT / ".runtime" / "sdk")
    parser.add_argument("--snapshot", type=Path, default=PROJECT / ".runtime" / "snapshot")
    parser.add_argument("--wav", type=Path, default=PROJECT / ".runtime" / "speech" / "scripted-question.wav")
    parser.add_argument("--project-env-file", type=Path)
    parser.add_argument("--microphone-device", type=int)
    parser.add_argument("--wait-seconds", type=int, default=600)
    parser.add_argument("--evidence-root", type=Path, default=PROJECT / ".runtime" / "voice-human")
    try:
        raise SystemExit(execute(parser.parse_args()))
    except KeyboardInterrupt:
        print("Voice preparation stopped. No adapter or microphone privacy setting was changed.", file=sys.stderr)
        raise SystemExit(130) from None
