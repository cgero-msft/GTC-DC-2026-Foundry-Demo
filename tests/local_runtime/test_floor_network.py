import pytest

from local_runtime.floor_network import RULE, classify_network, offline_pair, probe_ingestion


@pytest.mark.parametrize(("rows", "connected", "expected"), [
    ([{"status": "Up", "admin_status": "Up"}], True, "ONLINE"),
    ([{"status": "Disconnected", "admin_status": "Up"}], False, "OFFLINE"),
    ([{"status": "Disabled", "admin_status": "Down"}], False, "OFFLINE"),
    ([{"status": "Up", "admin_status": "Up"}], False, "UNKNOWN"),
    ([], False, "OFFLINE"),
])
def test_floor_uses_physical_links_and_tcp_not_administrative_state(rows, connected, expected):
    state, _ = classify_network({"complete": True, "adapters": rows}, {"connected": connected})
    assert state == expected


def test_incomplete_adapter_read_cannot_turn_failed_probe_into_offline():
    assert classify_network({"complete": False, "adapters": []}, {"connected": False})[0] == "UNKNOWN"
    assert probe_ingestion("")["connected"] is None


def test_old_admin_down_or_mismatched_target_is_not_a_floor_offline_proof():
    assert offline_pair({"ready": True}, {"ready": True}) == (False, False)
    before = {"rule": RULE, "verified": True, "state": "OFFLINE", "target_sha256": "synthetic-one"}
    assert offline_pair(before, before) == (True, True)
    assert offline_pair(before, {**before, "target_sha256": "synthetic-two"}) == (False, False)
