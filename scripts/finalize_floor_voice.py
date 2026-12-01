"""Revalidate existing physical voice evidence; never record, load or infer."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from local_runtime.floor_acceptance import evaluate_floor_turn
from scripts.floor_qualification import fresh_directory, now
from scripts.floor_qualification_evidence import read, require
from scripts.floor_sdk_server import write
from scripts.floor_voice_qualification import native_question, verified_offline


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def offline_turn(raw, text, before, after, snapshot, target):
    require(verified_offline(before, target) and verified_offline(after, target), "Raw physical/probe evidence is not OFFLINE.")
    require(raw.get("error") is None and raw.get("requests") and raw.get("native_tool_calls"), "No complete native agent/tool turn.")
    require(raw["question"] == text == native_question(raw), "Transcript was not passed unchanged to the native agent.")
    require(bool(re.search(r"\bpump\s+3\b", text, re.IGNORECASE) and re.search(r"\bE42\b", text, re.IGNORECASE)), "Uncorrected transcript lacks stage identifiers.")
    assessment = evaluate_floor_turn(raw, cold_started=False, adapters_before=before, adapters_after=after, snapshot=snapshot)
    require(all(assessment["gates"][key]["status"] == "pass" for key in ("F2a", "F2b")), "Raw current-turn F2a/F2b failed.")
    return {"F2a": "pass", "F2b": "pass", "unchanged_transcript": True, "physical_offline": True}


def clean_processes(cleanup):
    require(cleanup.get("returncode") == 0 and cleanup.get("forced_termination") is False
            and cleanup.get("safety_stop") == [], "Owned model cleanup was unsafe or forced.")
    require(cleanup.get("owned_processes") and all(process.get("exited") is True and
            process.get("created", 0) > 0 for process in cleanup["owned_processes"]), "Creation-bound owned process exit is unverified.")


def arrival(directory, proof_file):
    proof = read(proof_file)
    require(Path(proof["source_directory"]).resolve() == directory.resolve()
            and proof["ledger_sha256"] == sha(directory / "span-ledger.jsonl"), "Arrival proof does not bind to this final ledger.")
    result = proof["arrival"]
    require(result.get("complete") is True and result.get("recorded_spans", 0) > 0
            and result["arrived_spans"] == result["recorded_spans"] and result["missing_spans"] == result["attribute_failures"] == 0,
            "All final voice/floor spans are not independently verified arrived.")
    return result


def assess(directory, arrival_file, regression):
    arm = directory.parent.parent
    prepared = read(arm / "pre-arm.json")
    for name, expected in prepared["source_pins"].items():
        require(sha(ROOT / name) == expected, "Pinned voice/floor implementation changed: " + name)
    snapshot = Path(prepared["snapshot"])
    for name, expected in prepared["snapshot_hashes"].items():
        require(sha(snapshot / name) == expected, "Frozen snapshot changed: " + name)
    target = prepared["ingestion_target_sha256"]
    fixture = Path(prepared["wav"]).resolve()
    require(sha(fixture) == prepared["wav_sha256"], "Generated source WAV changed.")
    coload = read(directory / "voice-coload.json")
    require(coload["speech"]["model"]["id"] == prepared["speech_variant"]
            and coload["speech"]["is_cached"] is True and coload["speech"]["is_loaded"] is True
            and coload["chat"]["model"]["id"] == prepared["chat_variant"]
            and coload["chat"]["health"] == {"responsive": True, "model_verified": True},
            "Genuine speech/chat co-load identity/health is unverified.")
    speech_provider = coload["speech"]["model"]["runtime"]["execution_provider"]
    results = []
    for index in range(1, 6):
        case = read(directory / "voice-wav" / f"case-{index}.json")
        require(case["index"] == index and case["asr"]["model_id"] == prepared["speech_variant"]
                and case["asr"]["unchanged_sdk_result"] is True, "Wrong or substituted WAV/ASR identity.")
        require(Path(case["asr"]["wav"]).resolve() == fixture and case["asr"]["provider"] == speech_provider,
                "WAV input or actual speech provider changed.")
        require(read(directory / "speech" / ("reply-" + case["asr"]["request_id"] + ".json")) == case["asr"],
                "WAV transcript does not match the actual native worker reply.")
        require(case["raw_result"]["model"] == prepared["chat_variant"], "Chat model changed.")
        results.append(offline_turn(case["raw_result"], case["asr"]["text"], case["network_before"],
                                    case["network_after"], snapshot, target))
    receipts = [json.loads(line) for line in (directory / "floor-speech-receipts.jsonl").read_text("utf-8").splitlines()]
    previews = {event["voice_transcript_id"]: event for event in receipts if event.get("event") == "speech_preview"}
    submissions = [event for event in receipts if event.get("event") == "speech_submitted"]
    require(bool(submissions), "No real PTT transcript was submitted with its server-bound receipt.")
    storage = read(directory / "speech-storage.json")
    require(storage["capture_source"] == "sounddevice.RawInputStream_server_side_explicit_ptt", "Not a real server-side microphone path.")
    audio_root = Path(storage["audio_directory"]).resolve()
    microphones = []
    for submitted in submissions:
        preview = previews.get(submitted["voice_transcript_id"])
        require(preview is not None and preview.get("unchanged_sdk_result") is True, "Speech preview receipt missing or substituted.")
        identity = preview.get("asr_request_id", "")
        require(bool(re.fullmatch(r"[0-9a-f]{32}", identity)), "Real native ASR request identity is missing.")
        asr = read(directory / "speech" / ("reply-" + identity + ".json"))
        require(asr.get("ok") is True and asr.get("unchanged_sdk_result") is True
                and asr["model_id"] == prepared["speech_variant"], "Native microphone ASR failed or used a different model.")
        require(preview["model"] == asr["model_id"] and preview["provider"] == asr["provider"] == speech_provider,
                "Microphone preview/provider metadata is not the native result.")
        audio_file = Path(asr["wav"]).resolve()
        require(audio_file.is_relative_to(audio_root) and audio_file.name.startswith("capture-"), "ASR input is not the owned PTT recording.")
        with wave.open(str(audio_file), "rb") as audio:
            require((audio.getframerate(), audio.getnchannels(), audio.getsampwidth(), audio.getcomptype()) == (16000, 1, 2, "NONE")
                    and 0 < audio.getnframes() <= 16000 * 30, "Microphone audio is not bounded PCM16.")
        text = asr["text"]
        require(text == preview["text"] == submitted["question"], "Preview or submitted speech text changed.")
        raw = read(directory / f"floor-turn-{submitted['floor_turn_index']}.json")
        require(raw["model"] == prepared["chat_variant"], "Live microphone answer used a different chat model.")
        verdict = offline_turn(raw, text, raw["network_before"], raw["network_after"], snapshot, target)
        microphones.append({"voice_transcript_id": submitted["voice_transcript_id"], "asr_request_id": identity,
                            "text": text, "audio_sha256": sha(audio_file), **verdict})
    for path in (directory / "cleanup.json", directory / "speech-cleanup.json"):
        clean_processes(read(path))
    require(read(directory / "cleanup.json").get("endpoint_closed") is True, "Owned chat endpoint did not close.")
    require(read(directory / "worker-cleanup.json").get("manager_closed") is True
            and read(directory / "worker-cleanup.json").get("loaded_after_unload") == [], "Chat SDK unload is unverified.")
    require(read(directory / "speech" / "worker-cleanup.json").get("manager_closed") is True
            and read(directory / "speech" / "worker-cleanup.json").get("loaded_after") == [], "Speech SDK unload is unverified.")
    samples = read(directory / "memory.json") + read(directory / "speech" / "memory.json")
    from scripts.floor_proof import safety_reasons

    require(samples and not any(safety_reasons(sample) for sample in samples), "A critical memory observation was unavailable or unsafe.")
    delivery = arrival(directory, arrival_file)
    require(read(regression / "browser.json")["voice_on"] is False, "Voice OFF regression was not exercised.")
    require(all(read(regression / "assessment.json")["gates"][key]["status"] == "pass" for key in ("F2a", "F2b")), "Default-OFF floor F2 regression failed.")
    arrival(regression, regression / "arrival-query.json")
    clean_processes(read(regression / "chat-cleanup.json"))
    return {"five_wav_cases": results, "microphone_turns": microphones,
            "delivery": delivery, "default_off_regression": str(regression),
            "peak_actual_commit_ratio": max(sample["committed_bytes"] / sample["commit_limit_bytes"] for sample in samples),
            "minimum_gpu_free_bytes": min(sample["gpu_free_bytes"] for sample in samples),
            "minimum_windows_available_bytes_record_only": min(sample["windows_available_bytes"] for sample in samples),
            "human_stage_set_confirmation_still_required": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--arrival-proof", type=Path, required=True)
    parser.add_argument("--regression", type=Path, required=True)
    parser.add_argument("--human-microphone-confirmed", action="store_true")
    parser.add_argument("--human-detail", default="")
    args = parser.parse_args()
    output = fresh_directory(ROOT / ".runtime" / "delivery", "voice-input-verification")
    try:
        value = assess(args.evidence, args.arrival_proof, args.regression)
        qualified = args.human_microphone_confirmed is True and bool(args.human_detail.strip())
        value.update(at=now(), item="C_voice_input", qualified=qualified,
                     human_stage_set_confirmation_still_required=not qualified,
                     scope="No voice-output, G2-video or overall Phase8 acceptance award.",
                     human_confirmation={"confirmed": args.human_microphone_confirmed, "detail": args.human_detail})
        write(output / "verification.json", value)
        print(json.dumps({"verification_directory": str(output), "qualified": qualified,
                          "five_offline_wav_cases": 5, "real_microphone_turns": len(value["microphone_turns"])}))
        raise SystemExit(0 if qualified else 2)
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        write(output / "verification-error.json", {"error_type": type(error).__name__, "detail": str(error)})
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
