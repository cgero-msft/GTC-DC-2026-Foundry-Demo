"""SDK-2.5 worker for the floor; stdin EOF always unloads and closes its server.

Run only via ``scripts.floor_proof``. The reference map is imported for its
verified configuration helpers; none of its old authority-latched tasks run.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import socket
import sys
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
# Keep standalone worker imports on this worktree, not another editable checkout.
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]


def write(path, value):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, default=str)


def registration_names(providers, expected):
    selected = [ep for ep in providers if ep["name"].casefold() == expected.casefold()]
    if not selected:
        raise RuntimeError(f"{expected} is unavailable")
    return [ep["name"] for ep in selected if not ep["is_registered"]]


def worker(sdk_root, directory, variant):
    import foundry_local_sdk as sdk

    from scripts import local_sdk_config as helpers
    manager = model = None
    cleanup = {"pid": os.getpid()}
    phase = "coordinator_start"
    try:
        if json.loads(sys.stdin.readline()) != {"action": "start"}:
            raise ValueError("An owned coordinator must start the worker")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        phase = "sdk_initialize"
        sdk.FoundryLocalManager.initialize(
            helpers.isolated_config(sdk, f"http://127.0.0.1:{port}", sdk_root=sdk_root),
        )
        manager = sdk.FoundryLocalManager.instance
        if manager.catalog.get_loaded_models():
            raise RuntimeError("The isolated manager already has a loaded model")
        phase = "provider_discovery"
        providers = [dataclasses.asdict(ep) for ep in manager.discover_eps()]
        write(directory / "providers-before.json", providers)
        registration = None
        if "-gpu:" in variant:
            missing = registration_names(providers, "WebGPUExecutionProvider")
            if missing:
                raise RuntimeError("WebGPU provider is not prepared; run local model preparation ONLINE first. Runtime downloads are disabled.")
        phase = "catalog_variant_validation"
        model = manager.catalog.get_model_variant(variant)
        expected = "WebGPUExecutionProvider" if "-gpu:" in variant else "CPUExecutionProvider"
        if model is None or model.id != variant or model.info.runtime.execution_provider.casefold() != expected.casefold():
            raise RuntimeError("Exact catalog variant/provider is unavailable")
        if not model.is_cached:
            raise RuntimeError("This floor proof only loads already cached model assets")
        started = perf_counter()
        phase = "model_load"
        model.load()
        load_seconds = perf_counter() - started
        phase = "web_service_start"
        manager.start_web_service()
        endpoint = manager.urls[0]
        loaded = [item.id for item in manager.catalog.get_loaded_models()]
        if loaded != [variant] or endpoint != f"http://127.0.0.1:{port}":
            raise RuntimeError("Owned SDK model/server identity changed")
        write(directory / "ready.json", {
            "pid": os.getpid(), "endpoint": endpoint, "model": helpers.model_row(model),
            "model_path": model.get_path(), "providers": providers,
            "providers_after_load": [dataclasses.asdict(ep) for ep in manager.discover_eps()],
            "provider_registration": registration, "load_seconds": load_seconds,
        })
        for line in sys.stdin:
            phase = "coordinator_command"
            command = json.loads(line)
            if command["action"] == "stop":
                break
            if command["action"] == "count":
                try:
                    with sdk.ChatSession(model) as session:
                        session.set_options(sdk.RequestOptions(search=sdk.SearchOptions(
                            temperature=0.0, max_output_tokens=512,
                        )))
                        with sdk.Request() as request:
                            request.add_item(sdk.MessageItem.system(command["instructions"]))
                            count = dataclasses.asdict(session.preflight_request(request))
                    write(directory / "instruction-tokens.json", {
                        "method": "SDK cached model preflight, system-only, including template",
                        "preflight": count,
                    })
                except (sdk.FoundryLocalException, RuntimeError, ValueError, OSError) as exc:
                    write(directory / "instruction-tokens.json", {
                        "unverified": True, "error": str(exc),
                        "estimate": "fewer than 300 tokens estimated, not measured",
                    })
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - owned worker receipt boundary.
        write(directory / "worker-error.json", {"type": type(exc).__name__, "error": str(exc), "phase": phase})
    finally:
        if manager is not None:
            try:
                manager.stop_web_service()
                cleanup["server_stopped"] = True
            except (sdk.FoundryLocalException, RuntimeError, OSError) as exc:
                cleanup["server_stop_error"] = str(exc)
            try:
                if model is not None and model.is_loaded:
                    model.unload()
                cleanup["loaded_after_unload"] = [
                    item.id for item in manager.catalog.get_loaded_models()
                ]
            except (sdk.FoundryLocalException, RuntimeError, OSError) as exc:
                cleanup["unload_error"] = str(exc)
            try:
                manager.close()
                cleanup["manager_closed"] = True
            except (sdk.FoundryLocalException, RuntimeError, OSError) as exc:
                cleanup["close_error"] = str(exc)
        write(directory / "worker-cleanup.json", cleanup)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk-root", required=True, type=Path)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--variant", required=True, help="Exact cached official catalog variant ID")
    args = parser.parse_args()
    worker(args.sdk_root.resolve(), args.directory.resolve(), args.variant)


if __name__ == "__main__":
    main()
