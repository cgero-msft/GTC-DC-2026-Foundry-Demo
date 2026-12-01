"""Explicit online model preparation in the SDK environment; never starts inference."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from scripts.local_sdk_config import (
    CHAT_VARIANT,
    SDK_ROOT,
    SPEECH_VARIANT,
    isolated_config,
    model_row,
)


def prepare(*, download=False, accept_terms=False, voice=False, sdk=None):
    if download and not accept_terms:
        raise ValueError("Read the official catalog model licenses and pass --accept-model-terms before downloading.")
    if sdk is None:
        import foundry_local_sdk as sdk
    sdk.FoundryLocalManager.initialize(isolated_config(sdk))
    manager = sdk.FoundryLocalManager.instance
    try:
        if manager.catalog.get_loaded_models():
            raise RuntimeError("Private preparation manager unexpectedly has loaded models; no changes made.")
        providers = [dataclasses.asdict(ep) for ep in manager.discover_eps()]
        if download:
            webgpu = [ep for ep in providers if ep["name"].casefold() == "webgpuexecutionprovider"]
            if not webgpu:
                raise RuntimeError("This device does not advertise the qualified WebGPU provider; no model substitute was downloaded.")
            missing = [ep["name"] for ep in webgpu if not ep["is_registered"]]
            if missing:
                manager.download_and_register_eps(missing)
        rows = []
        for variant in (CHAT_VARIANT, SPEECH_VARIANT) if voice else (CHAT_VARIANT,):
            model = manager.catalog.get_model_variant(variant)
            if model is None or model.id != variant or model.info.publisher != "Microsoft":
                raise RuntimeError("Exact official catalog variant is unavailable: " + variant)
            if download and not model.is_cached:
                model.download()
            row = model_row(model)
            if download and not row["is_cached"]:
                raise RuntimeError("Model download did not produce a cached model.")
            rows.append(row)
        return {"sdk_root": str(SDK_ROOT), "models": rows, "providers": providers,
                "inference_started": False, "models_loaded": False}
    finally:
        manager.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", action="store_true", help="Download the exact official model/provider assets online.")
    parser.add_argument("--accept-model-terms", action="store_true")
    parser.add_argument("--voice", action="store_true", help="Also prepare Whisper-small CPU speech input.")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(prepare(download=args.prepare, accept_terms=args.accept_model_terms, voice=args.voice), indent=2))
        return 0
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
