from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from scripts.floor_observability import (
    AGENT_ID,
    FloorObservationError,
    build_ledger_query,
    compare_ledger_rows,
    ensure_external_registration,
    project_endpoint,
)


def record():
    return SimpleNamespace(name=AGENT_ID, versions=SimpleNamespace(latest=SimpleNamespace(
        definition=SimpleNamespace(kind="external", otel_agent_id=AGENT_ID))))


def test_registration_creates_only_missing_record_then_verifies():
    from azure.core.exceptions import ResourceNotFoundError

    calls = []

    def get(**kwargs):
        calls.append("get")
        if len(calls) == 1:
            raise ResourceNotFoundError("synthetic missing record")
        return record()

    def create(**kwargs):
        calls.append("create")
        assert kwargs["agent_name"] == AGENT_ID
        assert kwargs["definition"].as_dict() == {"kind": "external", "otel_agent_id": AGENT_ID}

    client = SimpleNamespace(agents=SimpleNamespace(get=get, create_version=create))
    assert ensure_external_registration(client)["created"] is True
    assert calls == ["get", "create", "get"]


def test_existing_conflict_is_never_overwritten():
    value = record()
    value.versions.latest.definition.kind = "hosted"
    client = SimpleNamespace(agents=SimpleNamespace(get=lambda **kwargs: value))
    with pytest.raises(FloorObservationError, match="conflicts"):
        ensure_external_registration(client)


def test_queries_are_ledger_and_time_scoped_and_missing_is_not_success():
    rows = [{"trace_id": "a" * 32, "span_id": "b" * 16}]
    start = datetime(2026, 1, 1, tzinfo=UTC)
    query = build_ledger_query(rows, start, start + timedelta(minutes=5))
    assert 'operation_Id in ("' + "a" * 32 + '")' in query
    assert "union requests, dependencies" in query
    assert compare_ledger_rows(rows, [])["complete"] is False
    arrived = [{**rows[0], "agent_id": AGENT_ID, "runtime": "local", "model": "cached"}]
    assert compare_ledger_rows(rows, arrived)["complete"] is True
    assert compare_ledger_rows(rows, arrived * 2)["duplicate_rows"] == 1
    arrived[0]["model"] = ""
    assert compare_ledger_rows(rows, arrived)["complete"] is False
    with pytest.raises(FloorObservationError, match="empty ledger"):
        compare_ledger_rows([], [])


def test_endpoint_reads_only_registered_key_without_creating_reserved_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("AZURE_AI_PROJECT_ENDPOINT", raising=False)
    path = tmp_path / "synthetic.env"
    path.write_text('UNRELATED="ignore"\nAZURE_AI_PROJECT_ENDPOINT="https://example.invalid/project"\n')
    assert project_endpoint(path) == "https://example.invalid/project"


def test_offline_start_can_use_operator_configuration_held_in_memory(monkeypatch, tmp_path):
    from scripts.floor_observability import connection_string_in_memory

    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "InstrumentationKey=synthetic-fixture")
    assert connection_string_in_memory(tmp_path / "not-read.env") == "InstrumentationKey=synthetic-fixture"


def test_probe_target_cache_contains_no_connection_key_and_can_be_read_offline(monkeypatch, tmp_path):
    import scripts.floor_observability as module

    path = tmp_path / "network-target.json"
    monkeypatch.setattr(module, "connection_string_in_memory", lambda _: (
        "InstrumentationKey=synthetic-private-value;IngestionEndpoint=https://synthetic.invalid/"
    ))
    assert module.load_probe_host(path) == "synthetic.invalid"
    assert "InstrumentationKey" not in path.read_text(encoding="utf-8")
    monkeypatch.setattr(module, "connection_string_in_memory", lambda _: pytest.fail("network metadata lookup"))
    assert module.load_probe_host(path) == "synthetic.invalid"


def test_query_uses_supported_transport_options_and_rejects_partial_result():
    from azure.monitor.query import LogsQueryStatus

    from scripts.floor_observability import query_ledger

    def query(resource_id, text, *, timespan, server_timeout,
              include_statistics, include_visualization):
        return SimpleNamespace(status=LogsQueryStatus.PARTIAL)

    client = SimpleNamespace(query_resource=query)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(FloorObservationError, match="partial"):
        query_ledger(client, "synthetic-resource", [{"trace_id": "a" * 32, "span_id": "b" * 16}],
                     start, start + timedelta(minutes=5))


def test_http_support_spans_still_require_arrival_but_do_not_invent_model_attributes():
    web = {"trace_id": "a" * 32, "span_id": "b" * 16, "name": "GET /floor"}
    agent = {"trace_id": "c" * 32, "span_id": "d" * 16, "name": "chat fixture"}
    arrived = [{**web}, {**agent, "agent_id": AGENT_ID, "runtime": "local", "model": "fixture"}]
    assert compare_ledger_rows([web, agent], arrived)["complete"] is True
    assert compare_ledger_rows([web, agent], arrived[1:])["complete"] is False
    arrived[1]["model"] = ""
    assert compare_ledger_rows([web, agent], arrived)["complete"] is False
    unknown = {**web, "name": "unclassified"}
    assert compare_ledger_rows([unknown], [web])["complete"] is False


def test_offline_preparation_reports_dns_without_dumping_credential_chain(monkeypatch, tmp_path, caplog):
    import logging

    from azure.core.exceptions import ClientAuthenticationError

    import scripts.floor_observability as module

    logger = logging.getLogger("azure.identity")
    previous_handlers, previous_propagate = list(logger.handlers), logger.propagate

    def fail(_):
        logging.getLogger("azure.identity._credentials.chained").warning("Private verbose credential chain")
        raise ClientAuthenticationError("NameResolutionError: getaddrinfo failed; confidential context")

    monkeypatch.setattr(module, "connection_string_in_memory", fail)
    with pytest.raises(module.OfflinePreparationError) as captured:
        module.prepare_offline_configuration(tmp_path / "unused.env", tmp_path / "unused.json")
    assert captured.value.reason == "dns_unavailable"
    assert captured.value.phase == "project_configuration"
    assert "ONLINE" in str(captured.value) and "Armed" in str(captured.value)
    assert "confidential" not in str(captured.value) and "Private" not in caplog.text
    assert logger.handlers == previous_handlers and logger.propagate is previous_propagate
    assert not list(tmp_path.iterdir())


def test_offline_preparation_keeps_secrets_in_memory_and_uses_existing_monitor_scope(monkeypatch, tmp_path):
    import azure.identity

    import scripts.floor_observability as module

    scopes = []

    class Credential:
        def __init__(self, **kwargs):
            assert kwargs["exclude_interactive_browser_credential"] is True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get_token(self, scope):
            scopes.append(scope)
            return SimpleNamespace(expires_on=2_000_000_000)

    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", Credential)
    monkeypatch.setattr(module, "connection_string_in_memory", lambda _: "InstrumentationKey=synthetic-private")
    monkeypatch.setattr(module, "load_probe_host", lambda *args: "synthetic.invalid")
    value = module.prepare_offline_configuration(tmp_path / "unused.env", tmp_path / "unused.json")
    assert scopes == ["https://monitor.azure.com//.default"]
    assert value.connection_string == "InstrumentationKey=synthetic-private"
    assert "synthetic-private" not in repr(value) and "synthetic.invalid" not in repr(value)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("status", [401, 403])
def test_offline_preparation_does_not_treat_access_denial_as_a_network_retry(monkeypatch, tmp_path, status):
    from azure.core.exceptions import HttpResponseError

    import scripts.floor_observability as module

    def fail(_):
        error = HttpResponseError("Private rejected request")
        error.status_code = status
        raise error

    monkeypatch.setattr(module, "connection_string_in_memory", fail)
    with pytest.raises(module.OfflinePreparationError) as captured:
        module.prepare_offline_configuration(tmp_path / "unused.env", tmp_path / "unused.json")
    assert captured.value.reason == "access_denied" and captured.value.http_status == status
    assert "Private" not in str(captured.value)
