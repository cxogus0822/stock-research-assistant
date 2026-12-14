import os
os.environ["DISCORD_APPLICATION_ID"] = "100000000000000001"

import pytest

from backend.app.config import Settings
from backend.app.storage import Store

# Some tests import backend.app.main, whose module-level app creates a Store
# during collection, before fixtures run. Never let .env or the caller's
# DATABASE_URL point that import at an operational ledger. Individual tests
# can still explicitly construct their own isolated temporary SQLite stores.
os.environ["DATABASE_URL"] = "sqlite:///:memory:"


@pytest.fixture
def config():
    return Settings(_env_file=None)


@pytest.fixture
def store(tmp_path):
    return Store("sqlite:///" + str(tmp_path / "test.db"))
