"""Project-owned pre-load retries never start a model or relax active protection."""

import json

import pytest

from scripts import floor_proof


def sample(**changes):
    return {"committed_bytes": 50, "commit_limit_bytes": 100,
            "gpu_free_bytes": 2 * 1024**3, "windows_available_bytes": 1,
            "errors": [], **changes}


def owner(tmp_path, monkeypatch, readings):
    server = floor_proof.OwnedServer(tmp_path, tmp_path, "unused-model")
    values = iter(readings)
    monkeypatch.setattr(floor_proof, "read_memory", lambda **kwargs: next(values))
    waits = []
    monkeypatch.setattr(server.done, "wait", lambda seconds: waits.append(seconds) or False)
    monkeypatch.setattr(floor_proof.subprocess, "Popen", lambda *a, **k: pytest.fail("Model was started"))
    return server, waits


def test_missing_observations_retry_ten_seconds_then_preserve_every_error(tmp_path, monkeypatch):
    error = {"stage": "windows_cim", "error_type": "TimeoutExpired", "message": "counter deadline", "stderr": "provider busy"}
    missing = sample(committed_bytes=None, counter_errors=[error])
    safe = sample()
    server, waits = owner(tmp_path, monkeypatch, [missing, missing, safe])
    assert server.preload_memory() == safe
    assert waits == [10, 10] and server.unsafe == []
    assert server.samples == [safe], "Failed observations are not measurements"
    attempts = json.loads((tmp_path / "preload-observations.json").read_text("utf-8"))
    assert len(attempts) == 3
    assert attempts[0]["reading"]["counter_errors"] == [error]
    assert attempts[1]["reading"]["counter_errors"] == [error]
    assert attempts[-1]["decision"] == "valid_safe"


def test_all_three_missing_reads_stop_without_any_load(tmp_path, monkeypatch):
    missing = sample(committed_bytes=None)
    server, waits = owner(tmp_path, monkeypatch, [missing] * 3)
    with pytest.raises(RuntimeError, match="before model load"):
        server.preload_memory()
    assert waits == [10, 10]
    assert server.unsafe == ["actual_commit_unavailable"] and not server.samples
    assert len(json.loads((tmp_path / "preload-observations.json").read_text("utf-8"))) == 3
    assert server.process is None


@pytest.mark.parametrize("reading,reason", [
    (sample(committed_bytes=96), "actual_commit_over_95_percent"),
    (sample(gpu_free_bytes=1024**3 - 1), "gpu_free_under_1_GiB"),
    (sample(committed_bytes=None, gpu_free_bytes=1024**3 - 1), "gpu_free_under_1_GiB"),
])
def test_a_measured_limit_violation_stops_immediately_without_retry(tmp_path, monkeypatch, reading, reason):
    server, waits = owner(tmp_path, monkeypatch, [reading])
    with pytest.raises(RuntimeError, match="before model load"):
        server.preload_memory()
    assert not waits and reason in server.unsafe
    assert server.samples == [reading]


def test_active_missing_read_keeps_existing_fail_closed_behavior_without_retry(tmp_path, monkeypatch):
    server, waits = owner(tmp_path, monkeypatch, [sample(committed_bytes=None)])
    sent = []
    monkeypatch.setattr(server, "send", sent.append)
    server.sample()
    assert server.unsafe == ["actual_commit_unavailable"] and not waits
    assert sent == [{"action": "stop"}]


def test_operator_stop_interrupts_the_preload_retry_wait(tmp_path, monkeypatch):
    server, _ = owner(tmp_path, monkeypatch, [sample(committed_bytes=None)])
    monkeypatch.setattr(server.done, "wait", lambda seconds: True)
    with pytest.raises(RuntimeError, match="before model load"):
        server.preload_memory()
    assert server.process is None and "operator_cancelled" in server.unsafe
