"""Malformed depth cannot keep an old executable quote; no broker/network access."""

from datetime import timedelta

import pytest

import backend.app.engine as engine_module
from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp
from backend.app.engine import TradingEngine
from backend.app.storage import Store

T = timestamp("2026-08-03T14:00:00+00:00")


def book(at=T):
    return {
        "timestamp": iso(at),
        "bids": [{"price": 41.99, "volume": 1000}],
        "asks": [{"price": 42.01, "volume": 1000}],
    }


@pytest.fixture
def runtime(monkeypatch):
    clock = [T]
    monkeypatch.setattr(engine_module, "TossClient", lambda config: None)
    monkeypatch.setattr(engine_module, "utcnow", lambda: clock[0])
    e = TradingEngine(Settings(_env_file=None, data_source="toss"), Store("sqlite:///:memory:"))
    # User explicitly enables this isolated paper fixture after the fail-closed boot.
    e.s.update(running=True, paused=False, ws_status="CONNECTED", reconciled=True, day="2026-08-03")
    e.s["broker_account"] = {
        "calendar": {
            "today": {
                "date": "2026-08-03",
                "regularMarket": {
                    "startTime": "2026-08-03T13:30:00+00:00",
                    "endTime": "2026-08-03T20:00:00+00:00",
                },
            }
        }
    }
    e.s["last_tick"] = iso(T)
    e.history = {
        symbol: [Bar(symbol, iso(T - timedelta(minutes=30 - minute)), 42, 42, 42, 42, 1000, "toss_rest")
                 for minute in range(1, 31)]
        for symbol in e.c.symbols
    }
    e.update_entry_history(T)
    e.s["quotes"]["SOXL"] = {"price": 42, "time": iso(T)}
    e.micro.on_trade(42, 100, T - timedelta(seconds=1))
    e.ws_message({"topic": "orderbook:us:SOXL", "data": book()})
    e.persist()
    return e, clock


def malformed(case):
    data = book()
    if case == "bad_price":
        data["bids"][0]["price"] = "bad"
    elif case == "missing_price":
        del data["bids"][0]["price"]
    elif case == "missing_timestamp":
        del data["timestamp"]
    elif case == "bad_timestamp":
        data["timestamp"] = "invalid"
    elif case == "missing_volume":
        del data["asks"][0]["volume"]
    elif case == "null_level":
        data["bids"] = [None]
    elif case == "null_payload":
        return None
    elif case == "future":
        data["timestamp"] = iso(T + timedelta(seconds=2))
    elif case == "stale":
        data["timestamp"] = iso(T - timedelta(seconds=31))
    elif case == "empty_bid":
        data["bids"][0]["volume"] = 0
    elif case == "empty_ask":
        data["asks"][0]["volume"] = 0
    return data


@pytest.mark.parametrize(
    "case",
    [
        "bad_price",
        "missing_price",
        "missing_timestamp",
        "bad_timestamp",
        "missing_volume",
        "null_level",
        "null_payload",
        "future",
        "stale",
        "empty_bid",
        "empty_ask",
    ],
)
def test_invalid_depth_cancels_entry_and_cannot_fill_from_prior_book(runtime, case):
    e, clock = runtime
    order = e.p.order("BUY", 10, 42, iso(T - timedelta(seconds=1)), ["test"])
    observed_trades = list(e.micro.prints)
    e.ws_message({"topic": "orderbook:us:SOXL", "data": malformed(case)})
    assert e.micro.book is None
    assert not e.micro.snapshot(T)["quote_valid"]
    assert list(e.micro.prints) == observed_trades
    assert all(k not in e.s["quotes"]["SOXL"] for k in ("bid", "ask", "quote_time"))
    assert order["status"] == "CANCELLED"
    saved = e.db.load()
    assert not saved["microstructure"]["quote_valid"]
    assert saved["orders"][-1]["status"] == "CANCELLED"
    clock[0] = T + timedelta(seconds=1)
    e.ws_message(
        {
            "topic": "trade:us:SOXL",
            "data": {
                "price": 42,
                "volume": 10000,
                "timestamp": iso(clock[0]),
            },
        }
    )
    assert not e.s["fills"] and order["filled"] == 0


def test_quote_invalidation_is_persisted_even_without_an_active_order(runtime):
    e, _ = runtime
    assert e.db.load()["quotes"]["SOXL"]["bid"] > 0
    e.ws_message({"topic": "orderbook:us:SOXL", "data": malformed("bad_price")})
    saved = e.db.load()
    assert "bid" not in saved["quotes"]["SOXL"]
    assert not saved["microstructure"]["quote_valid"]
    assert saved["last_block"] == "INVALID_OR_STALE_ORDERBOOK"


def test_new_valid_book_restores_execution_without_resurrecting_cancelled_order(runtime):
    e, clock = runtime
    old = e.p.order("BUY", 10, 42, iso(T - timedelta(seconds=1)), ["old"])
    e.ws_message({"topic": "orderbook:us:SOXL", "data": malformed("bad_price")})
    clock[0] = T + timedelta(seconds=1)
    e.ws_message({"topic": "orderbook:us:SOXL", "data": book(clock[0])})
    new = e.p.order("BUY", 10, 42, iso(clock[0]), ["new"])
    clock[0] = T + timedelta(seconds=2)
    e.ws_message(
        {
            "topic": "trade:us:SOXL",
            "data": {
                "price": 42,
                "volume": 10000,
                "timestamp": iso(clock[0]),
            },
        }
    )
    assert old["status"] == "CANCELLED" and old["filled"] == 0
    assert new["status"] == "FILLED" and new["filled"] == 10
    assert e.s["position"]["quantity"] == 10


def test_other_symbol_invalid_depth_does_not_invalidate_soxl(runtime):
    e, _ = runtime
    prior = e.micro.book.copy()
    with pytest.raises(ValueError):
        # The outer event loop quarantines a malformed unrelated symbol frame.
        e.ws_message({"topic": "orderbook:us:QQQ", "data": malformed("bad_price")})
    assert e.micro.book == prior
    assert e.micro.snapshot(T)["quote_valid"]
    assert e.s["quotes"]["SOXL"]["bid"] == 41.99


def test_zero_size_best_levels_are_removed_from_both_quote_views(runtime):
    e, _ = runtime
    data = book()
    data["bids"][0]["volume"] = 0
    data["asks"][0]["volume"] = 0
    data["bids"].append({"price": 41.98, "volume": 100})
    data["asks"].append({"price": 42.02, "volume": 100})
    e.ws_message({"topic": "orderbook:us:SOXL", "data": data})
    assert e.micro.snapshot(T)["quote_valid"]
    assert e.micro.book["bid"] == e.s["quotes"]["SOXL"]["bid"] == 41.98
    assert e.micro.book["ask"] == e.s["quotes"]["SOXL"]["ask"] == 42.02
    assert len(e.micro.book["bids"]) == len(e.micro.book["asks"]) == 1


@pytest.mark.parametrize("ahead", [0.001, 1, 4])
def test_future_stamped_trade_cannot_fill_existing_paper_order(runtime, ahead):
    e, _ = runtime
    order = e.p.order("BUY", 10, 42, iso(T - timedelta(seconds=1)), ["test"])
    e.ws_message(
        {
            "topic": "trade:us:SOXL",
            "data": {
                "price": 42,
                "volume": 10000,
                "timestamp": iso(T + timedelta(seconds=ahead)),
            },
        }
    )
    assert not e.s["fills"] and order["filled"] == 0
    assert e.s["last_tick"] == iso(T)
    assert e.s["last_block"] == "INVALID_OR_STALE_TICK"
