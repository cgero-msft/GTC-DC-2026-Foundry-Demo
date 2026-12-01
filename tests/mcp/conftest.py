from pathlib import Path

import pytest

from mcp_servers.common.idempotency import WriteStore
from mcp_servers.common.runtime import ServerContext, ServerSettings
from mcp_servers.common.store import SqliteStore

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def context_factory(tmp_path):
    stores = []

    def create(*, write_mode="queue"):
        root = tmp_path / f"case-{len(stores)}"
        store = SqliteStore.from_csv(
            ROOT / "data" / "seed",
            root / "data" / "field.db",
            snapshot_at="2026-10-27T18:14:27Z",
        )
        stores.append(store)
        settings = ServerSettings(
            data=root / "data",
            outbox=root / "outbox",
            write_mode=write_mode,
            api_key="synthetic-test-key",
        )
        return ServerContext(store, WriteStore(settings.outbox / "outbox.db"), settings)

    yield create
    for store in stores:
        store.close()
