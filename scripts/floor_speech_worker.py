"""Private SDK-2.5 ASR worker; cached models only, bounded file requests."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import queue
import re
import sys
import threading
import wave
from functools import partial
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from local_runtime.floor_speech_native import transcribe_file
from scripts.floor_qualification import append


def publish(path, value):
    staging = path.with_suffix(".partial")
    with staging.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2)
    staging.rename(path)


def worker(args):
    if json.loads(sys.stdin.readline()) != {"action": "start"}:
        raise ValueError("An owned coordinator must start the speech worker.")
    import foundry_local_sdk as sdk

    from scripts import local_sdk_config as reference
    commands = queue.Queue(maxsize=4)
    stopping = threading.Event()
    current = {}
    lock = threading.Lock()
    manager = model = None

    def control():
        try:
            for line in sys.stdin:
                command = json.loads(line)
                if command.get("action") in {"cancel", "stop"}:
                    with lock:
                        if current and (command["action"] == "stop" or command.get("request_id") == current["id"]):
                            current["cancel"].set()
                    if command["action"] == "stop":
                        return
                    continue
                commands.put(command, timeout=1)
        finally:
            stopping.set()
            with lock:
                if current:
                    current["cancel"].set()

    threading.Thread(target=control, daemon=True).start()
    try:
        sdk.FoundryLocalManager.initialize(reference.isolated_config(sdk, sdk_root=args.sdk_root))
        manager = sdk.FoundryLocalManager.instance
        if manager.catalog.get_loaded_models():
            raise RuntimeError("Private speech manager already has a loaded model.")
        model = manager.catalog.get_model_variant(args.variant)
        if (model is None or model.id != args.variant or not model.is_cached or
                model.info.publisher != "Microsoft" or model.info.task != "automatic-speech-recognition"):
            raise RuntimeError("Exact official ASR variant must already be cached; no download or fallback.")
        if stopping.is_set():
            raise RuntimeError("Speech startup was cancelled before load.")
        model.load()
        publish(args.directory / "ready.json", {"pid": os.getpid(), "model": dataclasses.asdict(model.info),
            "is_cached": model.is_cached, "is_loaded": model.is_loaded, "model_path": model.get_path()})
        while not stopping.is_set():
            try:
                command = commands.get(timeout=.1)
            except queue.Empty:
                continue
            identity = command.get("request_id")
            if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{32}", identity):
                raise ValueError("Invalid bounded speech request identity.")
            cancel = threading.Event()
            with lock:
                current.update(id=identity, cancel=cancel)
            try:
                if not model.is_loaded:
                    raise RuntimeError("Cached speech model is no longer loaded.")
                if command["action"] == "ping":
                    reply = {"ok": True, "model_id": model.id, "loaded": [m.id for m in manager.catalog.get_loaded_models()]}
                elif command["action"] == "transcribe":
                    path = Path(command["wav"])
                    if not path.is_absolute() or not path.resolve().is_relative_to(ROOT):
                        raise ValueError("Speech WAV must be an absolute repository-local path.")
                    if any(parent.is_symlink() or parent.is_junction() for parent in (path, *path.parents) if parent.is_relative_to(ROOT)):
                        raise ValueError("Speech WAV path cannot traverse links or junctions.")
                    with wave.open(str(path), "rb") as audio:
                        if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth(), audio.getcomptype()) != (16000, 1, 2, "NONE") or not 0 < audio.getnframes() <= 16000 * 30:
                            raise ValueError("Speech WAV must be bounded 16 kHz mono PCM16.")
                    began = perf_counter()
                    text = transcribe_file(model, path,
                        partial(append, args.directory / ("events-" + identity + ".jsonl")), cancel=cancel, sdk=sdk)
                    reply = {"ok": True, "text": text, "model_id": model.id,
                             "provider": model.info.runtime.execution_provider,
                             "seconds": perf_counter() - began, "wav": str(path), "unchanged_sdk_result": True}
                else:
                    raise ValueError("Unsupported speech request action.")
            except Exception as error:  # noqa: BLE001 - reply preserves explicit native failure, never success-shaped.
                reply = {"ok": False, "error_type": type(error).__name__, "detail": str(error)}
            finally:
                with lock:
                    current.clear()
            publish(args.directory / ("reply-" + identity + ".json"), {"request_id": identity, **reply})
    except Exception as error:  # noqa: BLE001 - owned startup/control receipt.
        publish(args.directory / "worker-error.json", {"error_type": type(error).__name__, "detail": str(error)})
        raise SystemExit(1) from None
    finally:
        cleanup = {"pid": os.getpid()}
        if manager is not None:
            if model is not None and model.is_loaded:
                model.unload()
            cleanup["loaded_after"] = [m.id for m in manager.catalog.get_loaded_models()]
            manager.close()
            cleanup["manager_closed"] = True
        publish(args.directory / "worker-cleanup.json", cleanup)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk-root", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--variant", required=True)
    worker(parser.parse_args())
