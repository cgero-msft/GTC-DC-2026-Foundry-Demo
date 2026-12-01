"""Small guarded native speech rung. Default checks cached metadata; --run loads."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from scripts.floor_qualification import PROJECT, append, fresh_directory
from scripts.floor_sdk_server import write


def worker(args):
    if json.loads(sys.stdin.readline()) != {"action": "start"}:
        raise ValueError("An owned coordinator must start the speech worker.")
    import foundry_local_sdk as sdk

    from local_runtime.floor_speech_native import transcribe_file, transcribe_pcm, wave_chunks

    stop = threading.Event()

    def control():
        for line in sys.stdin:
            command = json.loads(line)
            if command.get("action") == "stop":
                break
        stop.set()

    threading.Thread(target=control, daemon=True).start()
    from scripts import local_sdk_config as helpers
    manager = model = None
    phase = "initialize"
    try:
        sdk.FoundryLocalManager.initialize(helpers.isolated_config(sdk, sdk_root=args.sdk_root))
        manager = sdk.FoundryLocalManager.instance
        if manager.catalog.get_loaded_models():
            raise RuntimeError("Private speech manager already has loaded models.")
        phase = "catalog"
        model = manager.catalog.get_model_variant(args.variant)
        if model is None or model.id != args.variant:
            raise RuntimeError("Requested exact official catalog variant is unavailable.")
        info = dataclasses.asdict(model.info)
        if info["publisher"] != "Microsoft" or (args.run or args.download) and info["task"] != "automatic-speech-recognition":
            raise RuntimeError("This probe requires the observed official speech catalog entry.")
        write(args.directory / "model-metadata.json", {"info": info, "cached_before": model.is_cached})
        if args.download and not model.is_cached:
            phase = "official_catalog_download"
            model.download(cancel_event=stop)
        if args.run:
            if stop.is_set() or not model.is_cached:
                raise RuntimeError("Speech assets must already be cached before load.")
            phase = "speech_model_load"
            began = perf_counter()
            model.load()
            write(args.directory / "loaded.json", {"id": model.id, "alias": model.alias,
                "provider": model.info.runtime.execution_provider, "load_seconds": perf_counter() - began,
                "loaded_models": [item.id for item in manager.catalog.get_loaded_models()]})
            phase = "native_" + args.audio_mode + "_transcription"
            began = perf_counter()
            emit = lambda event: append(args.directory / "transcript-events.jsonl", event)
            if args.audio_mode == "file":
                text = transcribe_file(model, args.wav, emit, cancel=stop, sdk=sdk)
            else:
                text = transcribe_pcm(model, wave_chunks(args.wav, realtime=True), emit, cancel=stop, sdk=sdk)
            write(args.directory / "transcription.json", {"text": text, "unchanged_sdk_result": True,
                "seconds_including_realtime_pcm": perf_counter() - began,
                "audio_mode": args.audio_mode,
                "stage_words": {"pump_3": bool(re.search(r"\bpump\s+3\b", text, re.IGNORECASE)),
                                "E42": bool(re.search(r"\bE42\b", text, re.IGNORECASE))},
                "wav": str(args.wav), "model_id": model.id, "provider": model.info.runtime.execution_provider})
        write(args.directory / "result.json", {"id": model.id, "alias": model.alias,
            "is_cached": model.is_cached, "model_path": model.get_path() if model.is_cached else None,
            "catalog_size_mb": model.info.file_size_mb, "loaded_for_run": args.run,
            "provider": model.info.runtime.execution_provider})
    except Exception as error:  # noqa: BLE001 - owned native worker receipt, no credential-bearing URL queries.
        detail = re.sub(r"(https?://[^\s?]+)\?[^\s]+", r"\1?[redacted]", str(error))
        write(args.directory / "worker-error.json", {"phase": phase, "error_type": type(error).__name__, "detail": detail})
        raise SystemExit(1) from None
    finally:
        cleanup = {"pid": os.getpid()}
        if manager is not None:
            if model is not None and model.is_loaded:
                model.unload()
            cleanup["loaded_after"] = [item.id for item in manager.catalog.get_loaded_models()]
            manager.close()
            cleanup["manager_closed"] = True
        write(args.directory / "worker-cleanup.json", cleanup)


def execute(args):
    from scripts.floor_proof import OwnedServer

    directory = fresh_directory(args.evidence_root, "speech-probe")
    print(json.dumps({"evidence_directory": str(directory), "audio_mode": args.audio_mode}), flush=True)
    write(directory / "hypothesis.json", {"hypothesis": "Observed catalog speech variant can transcribe the generated stage WAV without post-correction.",
        "prediction": "A real authoritative transcript containing the stage identifiers, with no microphone, hints or correction.",
        "then": "If it succeeds, co-load chat and prove offline; preserve failures and stop this approach after three same-kind faults."})
    owner = OwnedServer(args.sdk_root, directory, args.variant)
    try:
        owner.preload_memory()
        owner.log = (directory / "worker-stdio.log").open("x", encoding="utf-8")
        command = [str(args.sdk_root / ".venv" / "Scripts" / "python.exe"), "-B", str(Path(__file__)),
                   "--worker", "--sdk-root", str(args.sdk_root), "--directory", str(directory), "--variant", args.variant]
        if args.download:
            command.append("--download")
        if args.run:
            command.extend(["--run", "--wav", str(args.wav), "--audio-mode", args.audio_mode])
        owner.process = subprocess.Popen(command, cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            stdin=subprocess.PIPE, stdout=owner.log, stderr=owner.log, text=True, encoding="utf-8")
        owner.track()
        owner.thread = threading.Thread(target=owner.monitor, daemon=True)
        owner.thread.start()
        owner.send({"action": "start"})
        result = owner.process.wait(timeout=900 if args.download else 180)
        if result or owner.unsafe:
            raise RuntimeError("Speech rung failed; preserved worker-error.json and memory identify the cause.")
        print(json.dumps({"evidence_directory": str(directory), "result": json.loads((directory / "result.json").read_text("utf-8")),
            "transcription": json.loads((directory / "transcription.json").read_text("utf-8")) if args.run else None}), flush=True)
    finally:
        cleanup = owner.close()
        print(json.dumps({"owned_cleanup": cleanup}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk-root", type=Path, default=PROJECT / ".runtime" / "sdk")
    parser.add_argument("--variant", required=True)
    parser.add_argument("--evidence-root", type=Path, default=PROJECT / ".runtime" / "speech")
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--wav", type=Path)
    parser.add_argument("--audio-mode", choices=("pcm", "file"), default="pcm")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--directory", type=Path, help=argparse.SUPPRESS)
    arguments = parser.parse_args()
    if arguments.run and arguments.wav is None:
        parser.error("--run requires an actual generated --wav.")
    worker(arguments) if arguments.worker else execute(arguments)
