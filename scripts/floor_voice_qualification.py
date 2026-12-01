"""Physical-offline WAV ladder using already-owned ASR/chat; microphone is separate."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextlib import nullcontext
from uuid import uuid4

from local_runtime.floor_acceptance import evaluate_floor_turn
from local_runtime.floor_network import classify_network, read_floor_network
from scripts.floor_qualification import joined_thread
from scripts.floor_sdk_server import write


def verified_offline(observation, target=None):
    try:
        actual, _ = classify_network(observation["physical"], observation["probe"])
    except (KeyError, TypeError, AttributeError):
        return False
    return (observation.get("rule") == "physical-link-and-ingestion-probe"
            and observation.get("verified") is True and observation.get("state") == actual == "OFFLINE"
            and observation.get("adapters_changed") is False
            and observation["probe"].get("payload_sent") is False
            and (target is None or observation.get("target_sha256") == target))


def native_question(result):
    value = next(message["content"] for message in result["requests"][0]["messages"] if message["role"] == "user")
    return value if isinstance(value, str) else "".join(item["text"] for item in value if item["type"] == "text")


async def qualify_loaded_wav(speech, ready, snapshot, wav, directory, ingestion_host, telemetry, *, cases=5):
    from opentelemetry import trace

    from field_agent.floor_agent import run_floor

    if speech is None or telemetry is None or cases not in {1, 5}:
        raise ValueError("Owned cached speech, configured telemetry and one/five cases are required.")
    output = directory / "voice-wav"
    output.mkdir(exist_ok=False)
    write(output / "hypothesis.json", {"hypothesis": "Both cached models work together under real physical-link/probe OFFLINE, preserving uncorrected identifiers and F2.",
        "prediction": f"{cases} consecutive real WAV-to-ASR-to-native-agent cases pass; no microphone or text normalization.",
        "wav_sha256": hashlib.sha256(wav.read_bytes()).hexdigest(), "scope": "co-loaded WAV ladder; not five cold starts or a human microphone claim"})
    summary = []
    session = uuid4().hex
    target = hashlib.sha256(ingestion_host.encode("utf-8")).hexdigest()
    for index in range(1, cases + 1):
        before = await joined_thread(lambda: read_floor_network(ingestion_host))
        if not verified_offline(before, target):
            write(output / f"case-{index}-network-blocked.json", before)
            raise RuntimeError("Voice WAV ladder requires verified physical OFFLINE; no ASR/agent turn started.")
        model = speech.observed_status()["model"]
        context = telemetry.turn(session, offline=True, beat="0", model_name=model) if telemetry else nullcontext()
        with context, trace.get_tracer(__name__).start_as_current_span("transcribe_audio " + str(model), attributes={
            "gen_ai.operation.name": "transcription", "gen_ai.provider.name": "foundry_local",
            "contoso.audio.source": "generated_wav_qualification"}):
            asr = await joined_thread(lambda: speech.transcribe(wav))
        text = asr["text"]
        identifiers = bool(re.search(r"\bpump\s+3\b", text, re.IGNORECASE) and re.search(r"\bE42\b", text, re.IGNORECASE))
        if not identifiers:
            write(output / f"case-{index}-asr-failed.json", asr)
            raise RuntimeError("Uncorrected speech transcript lacks pump 3/E42. No correction or agent request attempted.")
        context = telemetry.turn(session, offline=True, beat="0", model_name=ready["model"]["id"]) if telemetry else nullcontext()
        with context:
            result = await run_floor(base_url=ready["endpoint"] + "/v1", model=ready["model"]["id"],
                                     snapshot=snapshot, question=text, summary_enabled=False)
        after = await joined_thread(lambda: read_floor_network(ingestion_host))
        write(output / f"case-{index}-raw-result.json", result)
        assessment = evaluate_floor_turn(result, cold_started=False, adapters_before=before, adapters_after=after, snapshot=snapshot)
        exact = bool(result.get("requests")) and native_question(result) == text
        passed = (exact and verified_offline(after, target) and result.get("error") is None and
                  all(assessment["gates"][key]["status"] == "pass" for key in ("F2a", "F2b")))
        item = {"index": index, "asr": asr, "raw_result": result, "network_before": before, "network_after": after,
                "transcript_exact_in_native_request": exact, "stage_identifiers": identifiers,
                "assessment": assessment, "voice_wav_pass": passed}
        write(output / f"case-{index}.json", item)
        summary.append({"index": index, "pass": passed, "asr_seconds": asr["seconds"],
                        "native_answer_seconds": result["total_seconds"], "raw_transcript": text})
        print(json.dumps({"voice_wav_case": index, "physical_offline": True, "exact_transcript": exact,
                          "F2a": assessment["gates"]["F2a"]["status"], "F2b": assessment["gates"]["F2b"]["status"],
                          "pass": passed}), flush=True)
        if not passed:
            raise RuntimeError("Voice WAV rung failed; exact raw evidence preserved, no automatic retry.")
        if telemetry is not None:
            await telemetry.force_flush()
        await asyncio.sleep(.1)
    write(directory / "voice-wav-qualification.json", {"cases": summary, "consecutive_passes": len(summary),
        "physical_offline": True, "microphone_qualified": False, "source": "generated WAV", "new_F1_F4_award": False})
    print("WAV ladder passed. Open http://127.0.0.1:8765/floor after server startup. Hold the record button (or Space while focused), release, review the exact text, then Ask. Live microphone rung is still unverified. Reconnect while the console stays running for genuine cache replay; Ctrl+C once when finished.", flush=True)
