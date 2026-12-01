import pytest

from scripts.floor_sdk_server import registration_names


def test_sdk_provider_spelling_is_matched_but_actual_registration_name_is_preserved():
    providers = [{"name": "WebGpuExecutionProvider", "is_registered": False},
                 {"name": "CUDAExecutionProvider", "is_registered": False}]
    assert registration_names(providers, "WebGPUExecutionProvider") == ["WebGpuExecutionProvider"]
    providers[0]["is_registered"] = True
    assert registration_names(providers, "WebGPUExecutionProvider") == []


def test_missing_provider_still_reports_unavailable_without_an_alternate_provider():
    with pytest.raises(RuntimeError, match="unavailable"):
        registration_names([{"name": "CPUExecutionProvider", "is_registered": True}],
                           "WebGPUExecutionProvider")
def test_shutdown_counter_error_is_recorded_but_not_a_false_runtime_safety_stop(monkeypatch, tmp_path):
    import scripts.floor_proof as module

    monkeypatch.setattr(module, "read_memory", lambda **kwargs: {
        "committed_bytes": None, "commit_limit_bytes": None, "gpu_free_bytes": None,
        "errors": ["injected shutdown counter interruption"],
    })
    server = module.OwnedServer(tmp_path, tmp_path, "synthetic")
    sent = []
    monkeypatch.setattr(server, "send", sent.append)
    server.done.set()
    server.sample()
    assert server.unsafe == [] and sent == []
    assert server.samples[-1]["errors"]
    server.done.clear()
    server.sample()
    assert "actual_commit_unavailable" in server.unsafe
    assert sent == [{"action": "stop"}]
