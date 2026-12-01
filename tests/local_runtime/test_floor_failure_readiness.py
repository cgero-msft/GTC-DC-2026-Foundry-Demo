import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from local_runtime import metrics
from local_runtime.console import build_app
from scripts import floor_proof
from scripts.floor_console import make_app


def test_floor_safety_measurement_does_not_depend_on_optional_cim_gpu_queries(monkeypatch):
    monkeypatch.setattr(metrics, "_windows_performance_memory", lambda: {
        "committed_bytes": 50, "commit_limit_bytes": 100, "windows_available_bytes": 1})
    monkeypatch.setattr(metrics.shutil, "which", lambda name: name)
    commands = []

    def command(arguments):
        commands.append(arguments)
        assert arguments[0] == "nvidia-smi.exe", "Optional CIM must not be on the floor safety path"
        return "NVIDIA graphics, 16384, 12288"

    monkeypatch.setattr(metrics, "_command", command)
    reading = metrics.read_floor_memory(pid=123)
    assert reading["committed_bytes"] == 50 and reading["gpu_free_bytes"] == 12 * 1024**3
    assert reading["memory_source"] == "GetPerformanceInfo" and floor_proof.safety_reasons(reading) == []
    assert len(commands) == 1 and reading["gpu_shared_usage_bytes"] is None


def test_a_failed_critical_native_measurement_still_blocks_without_a_cim_fallback(monkeypatch):
    def unavailable():
        raise OSError("Native measurement unavailable")

    monkeypatch.setattr(metrics, "_windows_performance_memory", unavailable)
    monkeypatch.setattr(metrics, "_nvidia_capacity", lambda: {"gpu_total_bytes": 16 * 1024**3, "gpu_free_bytes": 12 * 1024**3})
    reading = metrics.read_floor_memory()
    assert reading["committed_bytes"] is None and reading["commit_limit_bytes"] is None
    assert "actual_commit_unavailable" in floor_proof.safety_reasons(reading)
    assert "Native measurement unavailable" in reading["counter_errors"][0]["message"]


@pytest.mark.parametrize("unsafe,exited", [(["actual_commit_unavailable"], False), ([], True)])
def test_stopped_owned_worker_cannot_advertise_ready(tmp_path, monkeypatch, unsafe, exited):
    owner = floor_proof.OwnedServer(tmp_path, tmp_path, "model")
    owner.unsafe = unsafe
    owner.process = SimpleNamespace(poll=lambda: 0 if exited else None)
    owner.ready = {"endpoint": "http://127.0.0.1:1234"}
    monkeypatch.setattr(floor_proof, "build_opener", lambda *a: pytest.fail("Stopped worker should not be probed"))
    status = owner.observed_status()
    assert status["readiness"] == "BLOCKED" and "restart" in status["reason"]


def test_dead_local_endpoint_blocks_the_floor_api_without_attempting_inference(monkeypatch, tmp_path):
    import field_agent.floor_agent
    import local_runtime.floor_network

    monkeypatch.setattr(local_runtime.floor_network, "read_floor_network", lambda host: {
        "state": "OFFLINE", "verified": True, "reason": "Fixture offline"})

    async def forbidden(**kwargs):
        pytest.fail("A stopped model was called")

    monkeypatch.setattr(field_agent.floor_agent, "run_floor", forbidden)
    app = make_app({"model": {"id": "model"}, "endpoint": "http://127.0.0.1:1234"}, tmp_path,
                   runtime_status=lambda: {"readiness": "BLOCKED", "reason": "Owned model stopped by safety protection"})

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as client:
            status = (await client.get("/api/floor/status")).json()
            assert status["readiness"] == "BLOCKED" and "safety" in status["local_warning"]
            response = await client.post("/api/floor/chat", headers={"Origin": "http://127.0.0.1:8765"}, json={"question": "Read-only question"})
            assert response.status_code == 409

    asyncio.run(check())


@pytest.mark.parametrize("partial", [False, True])
def test_returned_model_error_never_emits_a_complete_answer_or_done(partial):
    async def runner(question, on_event):
        on_event({"event": "error", "type": "ChatClientException"})
        return {"error": {"type": "ChatClientException"}, "answer": "No verified tool result was produced.",
                "verified_visible_lines": ["Verified partial fact"] if partial else [], "mechanics_pass": False}

    app = build_app(floor_runner=runner, floor_status=lambda: {"readiness": "READY"})

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as client:
            response = await client.post("/api/floor/chat", headers={"Origin": "http://127.0.0.1:8765"}, json={"question": "Read-only question"})
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            assert events[-1]["type"] == "error"
            assert not any(e["type"] in {"answer", "done"} for e in events)
            assert any(e["type"] == "verified_answer" for e in events) is partial
            if partial:
                assert next(e for e in events if e["type"] == "verified_answer")["answer"] == "Verified partial fact"

    asyncio.run(check())
