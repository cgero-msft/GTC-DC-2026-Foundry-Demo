import json
from types import SimpleNamespace

import pytest
from azure.core.exceptions import ServiceRequestError

from local_runtime.floor_transport import ObservedIngestionTransport


@pytest.mark.parametrize("status", [200, 403])
def test_response_evidence_redacts_private_values_and_denial_stops_network(tmp_path, status):
    sent = []

    def send(request, **kwargs):
        sent.append(True)
        return SimpleNamespace(status_code=status, text=lambda: 'Service body secret-value 11111111-2222-3333-4444-555555555555')

    transport = ObservedIngestionTransport(tmp_path / "http.jsonl", private_values=("secret-value",),
                                           inner=SimpleNamespace(send=send))
    request = SimpleNamespace(url="https://synthetic.invalid/v2.1/track")
    assert transport.send(request).status_code == status
    row = json.loads(transport.path.read_text())
    assert row["status"] == status and row["body_complete"]
    assert row["body"] == "Service body [REDACTED] [GUID]"
    if status == 403:
        transport.set_phase("cache_replay", blocked=False)
        with pytest.raises(ServiceRequestError):
            transport.send(request)
        assert len(sent) == 1


def test_process_scoped_outage_never_sends_and_can_reconnect(tmp_path):
    sent = []
    inner = SimpleNamespace(send=lambda *args, **kwargs: sent.append(True) or SimpleNamespace(status_code=200, text=lambda: "{}"))
    transport = ObservedIngestionTransport(tmp_path / "http.jsonl", inner=inner)
    transport.set_phase("outage_1", blocked=True)
    request = SimpleNamespace(url="https://synthetic.invalid/v2.1/track")
    with pytest.raises(ServiceRequestError):
        transport.send(request)
    assert sent == []
    transport.set_phase("reconnect_1", blocked=False)
    transport.send(request)
    assert sent == [True]
