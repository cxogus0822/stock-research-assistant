import pytest

from backend.app.config import Settings
from backend.app.domain import iso, utcnow
from backend.app.main import public_state
from backend.app.portfolio import PaperPortfolio
from backend.app.storage import Store


@pytest.mark.parametrize("status,online", [("FAILED", False), ("STOPPED", False), ("RUNNING", True)])
def test_dead_worker_is_not_healthy_even_with_a_fresh_heartbeat(status, online):
    config = Settings(_env_file=None)
    db = Store("sqlite:///:memory:")
    state = PaperPortfolio(config).s
    state.update(heartbeat=iso(utcnow()), worker_status=status)
    db.save(state)
    assert public_state(db)["engine_online"] is online
