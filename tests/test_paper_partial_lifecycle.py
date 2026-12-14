"""Synthetic multi-share PAPER lifecycle checks; no external clients or DB files."""

import json
import socket
import sqlite3
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

import backend.app.engine as engine_module
import backend.app.portfolio as portfolio_module
from backend.app.config import Settings
from backend.app.domain import iso, timestamp
from backend.app.engine import TradingEngine
from backend.app.orders import ACTIVE, transition

T = timestamp("2026-09-23T14:00:00+00:00")
INITIAL_QUANTITY = 10
INITIAL_CASH = 8999.0  # Hypothetical 10 shares at $100 with $1 already-paid entry fees.


class MemorySnapshots:
    """JSON snapshot boundary, not a substitute test for SQLite durability."""

    def __init__(self):
        self.saved = None

    def load(self):
        return deepcopy(self.saved)

    def save(self, state, rows, command=None):
        self.saved = json.loads(json.dumps(state, allow_nan=False))


class Lifecycle:
    def __init__(self, config, clock):
        self.c, self.clock = config, clock
        self.db = MemorySnapshots()
        self.e = TradingEngine(config, self.db)
        self.e.s.update(ws_status="CONNECTED", reconciled=True, running=True, paused=True,
                        day="2026-09-23", cash=INITIAL_CASH, fees=1.0)
        self.e.s["broker_account"] = {"calendar": {"today": {
            "date": "2026-09-23", "regularMarket": {
                "startTime": "2026-09-23T13:30:00+00:00", "endTime": "2026-09-23T20:00:00+00:00",
            },
        }}}
        self.e.s["position"].update(quantity=INITIAL_QUANTITY, average_price=100, entry_fees=1.0,
                                    entry_slippage=.2, entry_time=iso(T - timedelta(minutes=1)),
                                    strategy="synthetic_partial_lifecycle")

    def at(self, seconds):
        self.clock[0] = T + timedelta(seconds=seconds)
        return self.clock[0]

    def quote(self, seconds, *, exchange=None, price=99, crossed=False):
        self.at(seconds)
        self.e.ws_message({"topic": "orderbook:us:SOXL", "data": {
            "timestamp": iso(T + timedelta(seconds=seconds if exchange is None else exchange)),
            "bids": [{"price": price + .02 if crossed else price - .01, "volume": 10000}],
            "asks": [{"price": price + .01, "volume": 10000}],
        }})
        self.conserved()

    def trade(self, seconds, *, exchange=None, volume=200, price=99):
        self.at(seconds)
        self.e.ws_message({"topic": "trade:us:SOXL", "data": {
            "timestamp": iso(T + timedelta(seconds=seconds if exchange is None else exchange)),
            "price": price, "volume": volume,
        }})
        self.conserved()

    def sweep(self, seconds):
        self.e.paper_safety_sweep(self.at(seconds))
        self.conserved()

    def partial(self, quantity=3):
        self.quote(0)
        self.trade(.1, volume=1000)  # Stop trigger; its new order cannot fill on this event.
        assert not self.e.s["fills"]
        self.trade(.2, volume=quantity * 100)
        assert self.e.s["orders"][0]["status"] == "PARTIALLY_FILLED"
        assert self.e.s["orders"][0]["filled"] == quantity
        assert self.db.saved["position"]["quantity"] == INITIAL_QUANTITY - quantity
        return deepcopy(self.e.s["paper_exit_intent"])

    def disconnect(self, seconds):
        # Compose the actual status branch operations; never run the worker loop.
        self.at(seconds)
        self.e.s.update(ws_status="DISCONNECTED", reconciled=False)
        self.e.micro.reset()
        self.e.s["microstructure"] = self.e.micro.snapshot(self.clock[0])
        self.e.paper_safety_sweep(self.clock[0])
        self.e.p.cancel()
        self.e.persist()
        self.conserved()

    def restart(self, seconds):
        self.at(seconds)
        self.e = TradingEngine(self.c, self.db)
        self.conserved()

    def conserved(self):
        state = self.e.s
        fills = state["fills"]
        sold = sum(f["quantity"] for f in fills)
        assert all(f["side"] == "SELL" for f in fills)
        assert sold + state["position"]["quantity"] == INITIAL_QUANTITY
        assert 0 <= sold <= INITIAL_QUANTITY
        assert sum(o["filled"] for o in state["orders"]) == sold
        assert len([o for o in state["orders"] if o["status"] in ACTIVE]) <= 1
        assert state["cash"] == pytest.approx(INITIAL_CASH + sum(f["quantity"] * f["price"] - f["fees"] for f in fills))
        assert state["fees"] == pytest.approx(1 + sum(f["fees"] for f in fills))
        allocated_entry_fees = sum(t["fees"] for t in state["trades"]) - sum(f["fees"] for f in fills)
        assert allocated_entry_fees + state["position"]["entry_fees"] == pytest.approx(1)
        for order in state["orders"]:
            assert 0 <= order["filled"] <= order["quantity"]
        for fill in fills:
            order = next(o for o in state["orders"] if o["id"] == fill["order_id"])
            assert timestamp(fill["time"]) > timestamp(order["created"])


@pytest.fixture
def lifecycle(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("External access forbidden in synthetic lifecycle tests")

    # No Settings constructor means neither OS credential variables nor .env are read.
    defaults = {name: field.get_default(call_default_factory=True)
                for name, field in Settings.model_fields.items()}
    defaults.update(data_source="toss", database_url="sqlite:///:memory:",
                    symbols=("SOXL",), initial_capital=10000.0, dry_run=True)
    config = Settings.model_construct(**defaults)
    clock = [T]
    monkeypatch.setattr(engine_module, "utcnow", lambda: clock[0])
    monkeypatch.setattr(portfolio_module, "utcnow", lambda: clock[0])
    monkeypatch.setattr(engine_module, "TossClient", lambda config: None)
    monkeypatch.setattr(engine_module, "TossStream", forbidden)
    monkeypatch.setattr(engine_module, "LiveEngine", lambda *args: SimpleNamespace(s={"armed": False}))
    monkeypatch.setattr(engine_module, "Store", forbidden)
    monkeypatch.setattr(Settings, "__init__", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(httpx, "Client", forbidden)
    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    return Lifecycle(config, clock)


def test_partial_disconnect_rearm_sells_only_residual_with_later_trade(lifecycle):
    h = lifecycle
    intent = h.partial()
    h.disconnect(.3)
    assert h.e.s["orders"][0]["status"] == "CANCELLED"
    assert h.e.s["paper_exit_intent"] == intent
    h.trade(.4, volume=10000)  # Disconnected prints cannot execute the residual.
    h.e.s["ws_status"] = "CONNECTED"
    h.quote(.5)
    h.trade(.6, volume=10000)
    assert len(h.e.s["fills"]) == 1  # Still not locally reconciled.
    h.e.s["reconciled"] = True
    h.sweep(.7)
    assert [o["quantity"] for o in h.e.s["orders"]] == [10, 7]
    assert h.e.s["orders"][-1]["filled"] == 0
    h.trade(.8, exchange=.6, volume=200)  # Received later, exchanged before submission.
    h.trade(.9, exchange=.7, volume=300)  # Equal exchange timestamp also cannot fill.
    assert len(h.e.s["fills"]) == 1
    h.trade(1, exchange=.71, volume=200)
    h.trade(1.1, volume=1000)
    h.sweep(1.2)
    assert [f["quantity"] for f in h.e.s["fills"]] == [3, 2, 5]
    assert h.e.s["paper_exit_intent"] is None
    assert h.e.s["consecutive_losses"] == 1  # One round trip, not three partial losses.
    h.trade(1.3, volume=10000)
    assert len(h.e.s["orders"]) == 2


@pytest.mark.parametrize("first_fill", [1, 3, 9])
def test_actual_constructor_restart_preserves_partial_snapshot_and_waits_for_start(lifecycle, first_fill):
    h = lifecycle
    intent = h.partial(first_fill)
    old_id = h.e.s["orders"][0]["id"]
    old_cash = h.e.s["cash"]
    h.restart(.3)
    assert not h.e.s["running"] and h.e.s["paused"]
    assert not h.e.s["reconciled"] and h.e.s["ws_status"] == "DISCONNECTED"
    assert h.e.s["orders"][0]["id"] == old_id
    assert h.e.s["orders"][0]["status"] == "CANCELLED"
    assert h.e.s["orders"][0]["filled"] == first_fill
    assert h.e.s["paper_exit_intent"] == intent and h.e.s["cash"] == old_cash
    h.e.s.update(ws_status="CONNECTED", reconciled=True)
    h.quote(.4)
    h.trade(.5, volume=10000)
    assert len(h.e.s["orders"]) == len(h.e.s["fills"]) == 1
    h.e.s["running"] = True  # Explicit hypothetical local start; no command API.
    h.sweep(.6)
    assert h.e.s["paused"]  # Protective SELL remains possible while entries are paused.
    assert h.e.s["orders"][-1]["quantity"] == 10 - first_fill
    h.trade(.7, exchange=.6, volume=10000)
    assert len(h.e.s["fills"]) == 1
    h.trade(.8, volume=10000)
    h.sweep(.9)
    assert h.e.s["position"]["quantity"] == 0 and h.e.s["paper_exit_intent"] is None
    assert h.e.s["consecutive_losses"] == 1
    # Another restart must not resurrect a flat position or old exit order.
    h.e.persist()
    h.restart(1)
    h.e.s.update(ws_status="CONNECTED", reconciled=True, running=True)
    h.quote(1.1)
    h.trade(1.2, volume=10000)
    assert len(h.e.s["orders"]) == len(h.e.s["fills"]) == 2


def test_partial_expiry_and_repeated_rearm_use_current_remaining_quantity(lifecycle):
    h = lifecycle
    intent = h.partial()
    h.quote(119.9)
    h.trade(120.1, volume=1000)  # Exact 120-second expiry cancels/rearms; cannot same-event fill.
    assert [o["quantity"] for o in h.e.s["orders"]] == [10, 7]
    assert [o["filled"] for o in h.e.s["orders"]] == [3, 0]
    assert h.e.s["paper_exit_intent"] == intent
    h.trade(120.2, volume=200)
    h.quote(239.9)
    h.trade(240.1, volume=1000)
    assert [o["quantity"] for o in h.e.s["orders"]] == [10, 7, 5]
    assert [o["filled"] for o in h.e.s["orders"]] == [3, 2, 0]
    h.trade(240.2, volume=10000)
    h.sweep(240.3)
    assert [o["status"] for o in h.e.s["orders"]] == ["CANCELLED", "CANCELLED", "FILLED"]
    assert [f["quantity"] for f in h.e.s["fills"]] == [3, 2, 5]
    assert h.e.s["paper_exit_intent"] is None


def test_partial_expiry_without_fresh_depth_cannot_rearm_or_invent_fill(lifecycle):
    h = lifecycle
    intent = h.partial()
    h.sweep(120.1)
    h.sweep(120.2)
    assert len(h.e.s["orders"]) == 1 and h.e.s["orders"][0]["status"] == "CANCELLED"
    assert h.e.s["paper_exit_intent"] == intent
    h.quote(121)
    h.sweep(121)
    assert len(h.e.s["orders"]) == 1  # Persisted trade is more than 30 seconds old.
    h.trade(121.1, volume=10000)
    assert h.e.s["orders"][-1]["quantity"] == 7 and len(h.e.s["fills"]) == 1
    h.trade(121.2, volume=10000)
    assert h.e.s["position"]["quantity"] == 0


def test_partial_duplicate_and_invalid_book_do_not_reuse_liquidity(lifecycle):
    h = lifecycle
    h.partial()
    old_id = h.e.s["orders"][0]["id"]
    h.trade(.3, exchange=.2, volume=300)  # Same accepted print, different receipt time.
    assert len(h.e.s["fills"]) == 1
    h.quote(.4, crossed=True)
    h.trade(.5, volume=10000)
    assert len(h.e.s["fills"]) == 1 and h.e.s["position"]["quantity"] == 7
    h.quote(.6)
    h.trade(.7, exchange=.55, volume=10000)  # Quote exchanged after the trade.
    assert len(h.e.s["fills"]) == 1
    h.trade(.8, volume=200)
    assert h.e.s["orders"][0]["id"] == old_id and h.e.s["orders"][0]["filled"] == 5
    h.quote(4, exchange=1)
    h.trade(4.1, exchange=1.1, volume=10000)  # Quote precedes trade, but is stale at receipt.
    assert h.e.s["position"]["quantity"] == 5
    h.quote(4.2)
    h.trade(4.3, volume=10000)
    assert h.e.s["position"]["quantity"] == 0 and len(h.e.s["orders"]) == 1


@pytest.mark.parametrize("blocked_status", ["UNKNOWN", "CANCEL_PENDING"])
def test_ambiguous_partial_order_blocks_duplicate_exit_until_locally_terminal(lifecycle, blocked_status):
    h = lifecycle
    intent = h.partial()
    old = h.e.s["orders"][0]
    transition(old, blocked_status)
    h.sweep(.3)
    h.trade(.4, volume=10000)
    h.sweep(.5)
    assert len(h.e.s["orders"]) == 1 and old["filled"] == 3
    assert h.e.s["paper_exit_intent"] == intent
    transition(old, "CANCELLED")  # Synthetic terminal resolution; no broker reconciliation claimed.
    h.sweep(.6)
    assert h.e.s["orders"][-1]["quantity"] == 7
    h.trade(.7, volume=10000)
    assert h.e.s["position"]["quantity"] == 0


def test_repeated_partial_restart_does_not_double_count_fill_or_exit_fees(lifecycle):
    h = lifecycle
    h.partial()
    h.restart(.3)
    h.e.s.update(ws_status="CONNECTED", reconciled=True, running=True)
    h.quote(.4)
    h.sweep(.4)
    h.trade(.5, volume=200)
    assert [f["quantity"] for f in h.e.s["fills"]] == [3, 2]
    assert h.db.saved["position"]["quantity"] == 5
    h.restart(.6)
    h.e.s.update(ws_status="CONNECTED", reconciled=True, running=True)
    h.quote(.7)
    h.sweep(.7)
    assert h.e.s["orders"][-1]["quantity"] == 5
    h.trade(.8, volume=10000)
    h.sweep(.9)
    assert [f["quantity"] for f in h.e.s["fills"]] == [3, 2, 5]
    assert len({f["id"] for f in h.e.s["fills"]}) == 3
    assert h.e.s["position"]["entry_fees"] == 0
    assert h.e.s["consecutive_losses"] == 1
