"""Read-only live eligibility checks: no broker, authentication, arm or orders."""

from datetime import timedelta

import pytest

import backend.app.live as live_module
from backend.app.config import Settings
from backend.app.domain import iso, timestamp
from backend.app.live import LiveEngine

NOW = timestamp("2026-09-22T14:00:10+00:00")


@pytest.fixture
def readiness(monkeypatch):
    monkeypatch.setattr(live_module, "utcnow", lambda: NOW)
    # market_gate is pure; avoid constructing an execution client altogether.
    engine = object.__new__(LiveEngine)
    engine.c = Settings(_env_file=None)
    engine.market = {
        "source": "toss",
        "kill_level": 0,
        "ws_status": "CONNECTED",
        "reconciled": True,
        "quotes": {
            "SOXL": {
                "price": 100,
                "bid": 110,
                "ask": 110.01,
                "time": iso(NOW - timedelta(seconds=1)),
                "quote_time": iso(NOW),
            }
        },
        "broker_account": {
            "calendar": {
                "today": {
                    "date": "2026-09-22",
                    "regularMarket": {
                        "startTime": "2026-09-22T13:30:00+00:00",
                        "endTime": "2026-09-22T20:00:00+00:00",
                    },
                }
            }
        },
    }
    return engine


def test_quarantine_blocks_fresh_old_trade_and_new_book(readiness):
    assert readiness.market_gate() is None
    readiness.market["price_validation"] = {"SOXL": {"status": "QUARANTINED"}}
    assert readiness.market_gate() == "PRICE_JUMP_QUARANTINED"
    readiness.market["quotes"]["SOXL"].update(time=iso(NOW), price=110)
    assert readiness.market_gate() == "PRICE_JUMP_QUARANTINED"


@pytest.mark.parametrize("status", ["RECOVERED", "CLEARED"])
def test_only_guard_clear_releases_this_gate_but_preserves_other_gates(readiness, status):
    readiness.market["price_validation"] = {"SOXL": {"status": status}}
    assert readiness.market_gate() is None
    readiness.market["quotes"]["SOXL"]["quote_time"] = iso(NOW - timedelta(seconds=31))
    assert readiness.market_gate() == "STALE_ORDERBOOK"
    readiness.market["kill_level"] = 1
    assert readiness.market_gate() == "KILL_SWITCH"


def test_other_symbol_quarantine_does_not_mislabel_soxl_gate(readiness):
    readiness.market["price_validation"] = {"QQQ": {"status": "QUARANTINED"}}
    assert readiness.market_gate() is None
