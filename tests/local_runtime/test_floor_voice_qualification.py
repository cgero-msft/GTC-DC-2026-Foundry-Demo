import asyncio
import json
from types import SimpleNamespace

import pytest

from scripts import floor_voice_qualification as qualification
from scripts.qualify_floor_voice import console_command


def observation(*, state="OFFLINE", up=False, connected=False):
    return {"rule": "physical-link-and-ingestion-probe", "verified": True, "state": state,
        "target_sha256": "a" * 64, "adapters_changed": False,
        "physical": {"complete": True, "adapters": [{"status": "Up" if up else "Disconnected", "admin_status": "Up"}]},
        "probe": {"connected": connected, "payload_sent": False}}


def test_offline_gate_rechecks_raw_link_probe_and_target_not_claimed_label():
    assert qualification.verified_offline(observation(), "a" * 64)
    assert not qualification.verified_offline(observation(up=True), "a" * 64)
    assert not qualification.verified_offline(observation(connected=True), "a" * 64)
    assert not qualification.verified_offline(observation(), "b" * 64)
    assert not qualification.verified_offline({"state": "OFFLINE", "verified": True})


def test_wav_ladder_blocks_before_any_asr_when_physical_observation_is_not_offline(monkeypatch, tmp_path):
    class Speech:
        def transcribe(self, *_):
            pytest.fail("No speech inference allowed before verified OFFLINE.")

    monkeypatch.setattr(qualification, "read_floor_network", lambda *_: observation(up=True))
    wav = tmp_path / "fixture.wav"
    wav.write_bytes(b"not opened as audio because network blocks first")
    with pytest.raises(RuntimeError, match="requires verified physical OFFLINE"):
        asyncio.run(qualification.qualify_loaded_wav(Speech(), {}, tmp_path, wav, tmp_path,
                                                   "registered-host", object(), cases=5))
    assert (tmp_path / "voice-wav" / "case-1-network-blocked.json").is_file()


def test_arm_command_uses_real_ptt_and_five_wav_cases_without_auto_route_or_summary(tmp_path):
    args = SimpleNamespace(sdk_root=tmp_path / "sdk", snapshot=tmp_path / "snapshot", wav=tmp_path / "fixture.wav", microphone_device=0)
    command = console_command(args, tmp_path, tmp_path / "existing.env", tmp_path / "target.json", {"cache_directory": str(tmp_path / "short-cache")})
    assert command[command.index("--voice-input") + 1] == "on"
    assert command[command.index("--qualify-voice-wav") + 1] == str(args.wav)
    assert command[command.index("--voice-cases") + 1] == "5"
    assert command[command.index("--auto-switch") + 1] == "off"
    assert command[command.index("--summary") + 1] == "off"
    assert command[command.index("--microphone-device") + 1] == "0"


def test_arrival_proof_must_bind_the_exact_current_source_and_ledger(tmp_path):
    from scripts.finalize_floor_voice import arrival, sha

    ledger = tmp_path / "span-ledger.jsonl"
    ledger.write_text("actual-final-ledger", "utf-8")
    proof = tmp_path / "arrival-query.json"
    data = {"source_directory": str(tmp_path), "ledger_sha256": sha(ledger),
            "arrival": {"complete": True, "recorded_spans": 1, "arrived_spans": 1, "missing_spans": 0, "attribute_failures": 0}}
    proof.write_text(json.dumps(data), "utf-8")
    assert arrival(tmp_path, proof)["complete"] is True
    ledger.write_text("different-or-extended-ledger", "utf-8")
    with pytest.raises(RuntimeError, match="bind"):
        arrival(tmp_path, proof)
