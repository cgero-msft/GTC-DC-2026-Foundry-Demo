"""Serve the Foundry Local floor inside FieldConsole; no cloud call or export on startup."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from uuid import uuid4


def wait_for_console_exit(process, *, cleanup_timeout=90):
    try:
        return process.wait()
    except KeyboardInterrupt:
        print("Stop requested; waiting for the owned console and model cleanup. Please do not press Ctrl+C again.", flush=True)
        deadline = time.monotonic() + cleanup_timeout
        while True:
            try:
                return process.wait(timeout=max(0, deadline - time.monotonic()))
            except KeyboardInterrupt:
                continue
            except subprocess.TimeoutExpired:
                print(f"Cleanup is still pending for owned console PID {process.pid}; keep this terminal open and report it.", file=sys.stderr)
                return 1


async def stop_delivery(task, stop):
    stop.set()
    if task is None:
        return
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.cancelled():
            await task
        raise


async def maintain_delivery(telemetry, transport, ingestion_host, stop, *, interval_seconds=15):
    from azure.core.exceptions import AzureError

    from field_agent.clients import ConfigurationError
    from local_runtime.floor_network import read_floor_network

    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
            return
        except TimeoutError:
            pass
        if transport.denied:
            return
        observation = await asyncio.to_thread(read_floor_network, ingestion_host)
        if stop.is_set():
            return
        if observation.get("verified") is not True or observation.get("state") != "ONLINE":
            continue
        try:
            await telemetry.force_flush()
        except (AzureError, ConfigurationError, OSError) as error:
            logging.getLogger(__name__).warning("Local telemetry flush unavailable (%s); delivery unverified.", type(error).__name__)


def make_app(ready: dict, snapshot: Path, *, ledger=None, telemetry=None, delivery_note: str = "",
             ingestion_host: str | None = None, capture_directory: Path | None = None,
             summary_enabled: bool | None = None, delivery_transport=None,
             auto_switch: bool = False, cloud_factory=None, runtime_status=None,
             floor_voice_adapter=None):
    from field_agent.floor_agent import run_floor
    from local_runtime.console import build_app
    from local_runtime.floor_network import read_floor_network
    from local_runtime.telemetry import LocalTelemetry

    observation: dict = {}
    observed_at = 0.0
    lock = asyncio.Lock()
    session_id = uuid4().hex
    completed_turns = 0

    def observe_speech(value):
        from scripts.floor_qualification import append

        if value.get("event") == "speech_submitted" and not auto_switch:
            value = {**value, "floor_turn_index": completed_turns + 1}
        append(capture_directory / "floor-speech-receipts.jsonl", {
            "at": datetime.now().astimezone().isoformat(), **value})

    async def status():
        nonlocal observation, observed_at
        async with lock:
            if time.monotonic() - observed_at >= 5:
                observation = await asyncio.to_thread(read_floor_network, ingestion_host)
                observed_at = time.monotonic()
        counts = (telemetry.agent_status if auto_switch else telemetry.status) if telemetry is not None else ledger.status() if ledger is not None else {}
        if delivery_note or telemetry is None:
            counts["reason"] = delivery_note or "Telemetry is not configured in this local-only view."
        if delivery_transport is not None and delivery_transport.denied:
            counts["reason"] = "Ingestion denied. Spans remain pending; further network sends are stopped until access is corrected."
        local = await asyncio.to_thread(runtime_status) if runtime_status is not None else {"readiness": "READY", "reason": ""}
        return {"readiness": local["readiness"], "reason": local.get("reason", ""),
                "local_warning": local.get("reason", "") if local["readiness"] != "READY" else "",
                "model": ready["model"]["id"],
                "provider": ready["model"].get("ep"),
                "network": {"state": observation.get("state", "UNKNOWN"),
                            "verified": observation.get("verified") is True,
                            "reason": observation.get("reason", "Adapter state is unverified.")},
                "telemetry": counts}

    async def runner(question, on_event):
        nonlocal observation, observed_at, completed_turns
        from azure.core.exceptions import AzureError

        from field_agent.clients import ConfigurationError

        if runtime_status is not None:
            from local_runtime.floor_routing import FloorRoutingError

            local = await asyncio.to_thread(runtime_status)
            if local["readiness"] != "READY":
                raise FloorRoutingError(local["reason"])

        before = await asyncio.to_thread(read_floor_network, ingestion_host)
        observation, observed_at = before, time.monotonic()
        offline = before.get("state") == "OFFLINE" if before.get("verified") is True else None
        context = telemetry.turn(session_id, offline=offline, beat="0", model_name=ready["model"]["id"]) if telemetry else nullcontext()
        with context:
            result = await run_floor(base_url=ready["endpoint"] + "/v1", model=ready["model"]["id"],
                                     snapshot=snapshot, question=question, on_event=on_event,
                                     **({"summary_enabled": summary_enabled} if summary_enabled is not None else {}))
        after = await asyncio.to_thread(read_floor_network, ingestion_host)
        observation, observed_at = after, time.monotonic()
        result.update(network_before=before, network_after=after)
        if telemetry is not None and not (delivery_transport is not None and delivery_transport.denied):
            try:
                await telemetry.force_flush()
            except (AzureError, ConfigurationError, OSError):
                on_event({"event": "error", "type": "TelemetryFlushUnavailable"})
        completed_turns += 1
        if capture_directory is not None:
            with (capture_directory / f"floor-turn-{completed_turns}.json").open("x", encoding="utf-8") as stream:
                json.dump(result, stream, indent=2, default=str)
        return result

    if not auto_switch:
        return build_app(floor_runner=runner, floor_status=status, telemetry_factory=LocalTelemetry,
                         floor_voice_adapter=floor_voice_adapter,
                         floor_voice_observer=observe_speech if capture_directory is not None and floor_voice_adapter is not None else None)

    from local_runtime.floor_routing import ObservedFloorRouter

    if cloud_factory is None:
        from field_console.cloud import ConsoleCloud
        from scripts.floor_qualification import append

        def capture_cloud_failure(value):
            if capture_directory is not None:
                append(capture_directory / "cloud-failures.jsonl", {
                    "at": datetime.now().astimezone().isoformat(), **value,
                })

        def cloud_factory():
            return ConsoleCloud(correlate_requests=True, retain_history=False,
                                diagnostic_observer=capture_cloud_failure)

    router = ObservedFloorRouter(runner, status, cloud_factory=cloud_factory)
    cloud_turns = 0

    def capture_cloud(value):
        nonlocal cloud_turns
        if capture_directory is not None and value["raw_result"].get("runtime") == "CLOUD":
            cloud_turns += 1
            with (capture_directory / f"floor-cloud-turn-{cloud_turns}.json").open("x", encoding="utf-8") as stream:
                json.dump(value, stream, indent=2, default=str)

    app = build_app(floor_runner=router, floor_status=router.status, telemetry_factory=LocalTelemetry,
                    floor_capture=capture_cloud if capture_directory is not None else None,
                    floor_voice_adapter=floor_voice_adapter,
                    floor_voice_observer=observe_speech if capture_directory is not None and floor_voice_adapter is not None else None)
    previous_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def routed_lifespan(application):
        await router.prepare()
        try:
            async with previous_lifespan(application):
                yield
        finally:
            await router.close()

    app.router.lifespan_context = routed_lifespan
    return app


async def serve(args):
    import uvicorn
    from azure.core.exceptions import AzureError

    from field_agent.clients import ConfigurationError
    from local_runtime.floor_transport import ObservedIngestionTransport
    from local_runtime.span_ledger import SpanLedger
    from local_runtime.telemetry import configure_local_telemetry
    from local_runtime.telemetry_storage import prepare_telemetry_storage, write_telemetry_location
    from scripts.floor_observability import (
        FloorObservationError,
        connection_string_in_memory,
        load_probe_host,
        project_endpoint,
    )
    from scripts.floor_proof import OwnedServer

    directory = args.evidence_root / (
        "contoso-field-agent_floor-console_v1_" + datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    directory.mkdir(parents=True, exist_ok=False)
    server = OwnedServer(args.sdk_root, directory, args.variant)
    speech = voice = None
    telemetry = None
    delivery_transport = delivery_task = None
    delivery_stop = asyncio.Event()
    try:
        auto_switch = getattr(args, "auto_switch", "off") == "on"
        voice_enabled = getattr(args, "voice_input", "off") == "on"
        if voice_enabled and args.summary == "on":
            raise ConfigurationError("Voice input requires summaries OFF; no silent summary override.")
        if auto_switch and args.project_env_file is None:
            from scripts.floor_qualification import resolve_environment_file

            args.project_env_file = resolve_environment_file()
        storage = None
        if args.enable_telemetry:
            storage = prepare_telemetry_storage(Path(__file__).resolve().parents[1], getattr(args, "telemetry_cache", None))
            write_telemetry_location(directory, storage)
        try:
            ingestion_host = load_probe_host(args.network_target_file, args.project_env_file)
        except (AzureError, FloorObservationError, OSError, ValueError):
            ingestion_host = None
        if voice_enabled:
            from functools import partial

            from local_runtime.floor_speech import floor_voice_adapter
            from local_runtime.voice import capture_microphone
            from scripts.floor_qualification import joined_thread
            from scripts.floor_speech_owner import OwnedSpeech

            speech_directory = directory / "speech"
            speech_directory.mkdir()
            speech = OwnedSpeech(args.sdk_root, speech_directory, args.speech_variant)
            await joined_thread(speech.start, cancel=speech.done.set)
            audio_directory = Path(__file__).resolve().parents[1] / ".runtime" / "audio" / uuid4().hex[:12]
            audio_directory.mkdir(parents=True, exist_ok=False)
            (directory / "speech-storage.json").write_text(json.dumps({
                "audio_directory": str(audio_directory), "scope": "User-initiated PTT audio stays on this laptop; not sent to cloud speech or copied into telemetry.",
                "capture_source": "sounddevice.RawInputStream_server_side_explicit_ptt",
                "model": speech.speech_ready["model"], "interaction": "hold_record_release_transcribe_review_ask"}, indent=2), encoding="utf-8")
            capture = partial(capture_microphone, device=getattr(args, "microphone_device", None))
            ready = await joined_thread(server.start, cancel=server.done.set)
            (directory / "voice-coload.json").write_text(json.dumps({
                "speech": speech.speech_ready, "chat": ready,
                "speech_status": speech.observed_status(), "chat_status": server.observed_status(),
                "scope": "Two separately owned private SDK instances, one speech and one qualified chat model."}, indent=2), encoding="utf-8")
        else:
            ready = await asyncio.to_thread(server.start)
        if args.project_env_file is not None:
            os.environ["AZURE_AI_PROJECT_ENDPOINT"] = project_endpoint(args.project_env_file)
        ledger = SpanLedger(args.trace_ledger, args.trace_cache) if args.trace_ledger else None
        if args.enable_telemetry:
            os.environ.update(LOCAL_TELEMETRY_ENABLED="1", TELEMETRY_DIR=storage["cache_directory"],
                              LOCAL_TELEMETRY_LEDGER=str(directory / "span-ledger.jsonl"))
            try:
                connection = connection_string_in_memory(args.project_env_file)
                private = (connection, *[item.split("=", 1)[1] for item in connection.split(";") if "=" in item])
                delivery_transport = ObservedIngestionTransport(directory / "ingestion-http.jsonl", private_values=private)
                telemetry = configure_local_telemetry(
                    connection_string=connection, transport=delivery_transport,
                )
            except (AzureError, ConfigurationError, FloorObservationError, OSError) as error:
                diagnostic = {"error_type": type(error).__name__,
                              "http_status": getattr(error, "status_code", None)}
                (directory / "telemetry-startup.json").write_text(json.dumps(diagnostic), encoding="utf-8")
                args.delivery_note = "Telemetry startup unavailable; local answers remain available. Delivery is unverified."
        if auto_switch and telemetry is None:
            raise ConfigurationError("Automatic routing requires prepared local telemetry; no fallback.")
        if voice_enabled:
            voice = floor_voice_adapter(speech, audio_directory, capture_factory=capture, telemetry=telemetry)
        if getattr(args, "qualify_voice_wav", None) is not None:
            from scripts.floor_voice_qualification import qualify_loaded_wav

            await qualify_loaded_wav(speech, ready, args.snapshot, args.qualify_voice_wav,
                                    directory, ingestion_host, telemetry, cases=args.voice_cases)
        app = make_app(ready, args.snapshot, ledger=ledger, telemetry=telemetry,
                       delivery_note=args.delivery_note, ingestion_host=ingestion_host,
                       capture_directory=directory,
                       summary_enabled={"on": True, "off": False}.get(args.summary),
                       delivery_transport=delivery_transport, auto_switch=auto_switch,
                       runtime_status=server.observed_status, floor_voice_adapter=voice)
        if telemetry is not None:
            delivery_task = asyncio.create_task(maintain_delivery(telemetry, delivery_transport, ingestion_host, delivery_stop))
        web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8765,
                                            proxy_headers=False, access_log=False))
        await web.serve()
    finally:
        server.done.set()
        try:
            await stop_delivery(delivery_task, delivery_stop)
        finally:
            try:
                cleanup = await asyncio.to_thread(server.close)
                (directory / "cleanup.json").write_text(json.dumps(cleanup, indent=2), encoding="utf-8")
            finally:
                try:
                    if speech is not None:
                        cleanup = await asyncio.to_thread(speech.close)
                        (directory / "speech-cleanup.json").write_text(json.dumps(cleanup, indent=2), encoding="utf-8")
                finally:
                    if telemetry is not None:
                        await telemetry.aclose()


def main(argv=None):
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / "src"), str(root)]
    from local_runtime.telemetry_storage import TelemetryStorageError

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk-root", required=True, type=Path)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--evidence-root", required=True, type=Path)
    parser.add_argument("--variant", default="qwen2.5-7b-instruct-generic-gpu:4",
                        help="Exact catalog variant; defaults to the V33 qualified floor candidate.")
    parser.add_argument("--trace-ledger", type=Path)
    parser.add_argument("--trace-cache", type=Path)
    parser.add_argument("--delivery-note", default="")
    parser.add_argument("--enable-telemetry", action="store_true",
                        help="Enable the authorized synthetic-data exporter; not used while ingestion403 is parked.")
    parser.add_argument("--project-env-file", type=Path)
    parser.add_argument("--network-target-file", type=Path)
    parser.add_argument("--telemetry-cache", type=Path,     help="Prepared short SDK cache path; otherwise allocate one under .runtime\\t.")
    parser.add_argument("--summary", choices=("on", "off"),
                        help="Override the optional validated summary setting; off retains the verified-only path.")
    parser.add_argument("--auto-switch", choices=("on", "off"), default="off",
                        help="Opt in to observed cloud/local routing; model is preloaded and cloud credentials prepared online. Default OFF.")
    parser.add_argument("--voice-input", choices=("on", "off"), default="off",
                        help="Opt in to local hold-record/release-transcribe/review/Ask. Default OFF; no automatic sending or correction.")
    parser.add_argument("--speech-variant", default="openai-whisper-small-generic-cpu:4",
                        choices=("openai-whisper-small-generic-cpu:4",), help="Exact observed cached official ASR variant.")
    parser.add_argument("--microphone-device", type=int, help="Explicit sounddevice input index; otherwise the OS default. Never changed automatically.")
    parser.add_argument("--qualify-voice-wav", type=Path, help="Before serving, run the real physical-OFFLINE co-loaded WAV ladder; never substitutes for the live microphone.")
    parser.add_argument("--voice-cases", type=int, choices=(1, 5), default=5)
    args = parser.parse_args(argv)
    if args.microphone_device is not None and (args.microphone_device < 0 or args.voice_input != "on"):
        parser.error("--microphone-device requires --voice-input on and a nonnegative input index")
    if args.qualify_voice_wav is not None and (args.voice_input != "on" or not args.enable_telemetry or args.auto_switch != "off"):
        parser.error("--qualify-voice-wav requires --voice-input on --enable-telemetry and --auto-switch off")
    if args.voice_input == "on":
        if args.summary == "on":
            parser.error("Voice input keeps optional summaries OFF")
        args.summary = "off"
    if args.auto_switch == "on" and not args.enable_telemetry:
        parser.error("--auto-switch on requires --enable-telemetry")
    if args.auto_switch == "on":
        if args.summary == "on":
            parser.error("Automatic routing keeps optional summaries OFF")
        args.summary = "off"
    if bool(args.trace_ledger) != bool(args.trace_cache):
        parser.error("--trace-ledger and --trace-cache are required together")
    if args.enable_telemetry and args.trace_ledger:
        parser.error("A read-only backlog and a live telemetry writer cannot be combined")
    if args.trace_ledger and (not args.trace_ledger.is_file() or not args.trace_cache.is_dir()):
        parser.error("The read-only ledger and cache must already exist; missing observations are not zero counts")
    try:
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        return 130
    except TelemetryStorageError as error:
        print(str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
