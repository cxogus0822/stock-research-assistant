from datetime import timedelta
from math import nan

import pytest

from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp
from backend.app.engine import TradingEngine
from backend.app.market import BarBuilder, aggregate, session
from backend.app.orders import DurableSubmission, transition
from backend.app.portfolio import PaperPortfolio
from backend.app.risk import RiskManager

T = "2026-08-03T14:00:00+00:00"


def bar(time=T, volume=10000, open=42, close=42):
    return Bar("SOXL", time, open, max(open, close) + 0.1, min(open, close) - 0.1, close, volume, "synthetic")


def ready(config):
    p = PaperPortfolio(config)
    p.s["last_tick"] = T
    p.s["reconciled"] = True
    return p


def test_duplicate_order_and_payload_conflict(config):
    p = ready(config)
    one = p.order("BUY", 10, 42, T, ["test"], "same")
    assert p.order("BUY", 10, 42, T, ["test"], "same") is one
    with pytest.raises(ValueError, match="IDEMPOTENCY_CONFLICT"):
        p.order("SELL", 10, 42, T, [], "same")
    with pytest.raises(ValueError, match="PENDING"):
        p.order("BUY", 1, 42, T, [], "new")


def test_partial_fill_cancel_and_accounting(config):
    p = ready(config)
    o = p.order("BUY", 10, 42, T, ["test"])
    p.execute_pending(bar("2026-08-03T14:01:00+00:00", volume=200))
    assert o["status"] == "PARTIALLY_FILLED" and o["filled"] == 2
    assert p.s["position"]["quantity"] == 2
    p.cancel()
    assert o["status"] == "CANCELLED" and o["filled"] == 2
    assert p.s["cash"] < 10000 - 84


def test_same_bar_cannot_fill(config):
    p = ready(config)
    o = p.order("BUY", 10, 42, T, [])
    p.execute_pending(bar())
    assert o["filled"] == 0
    p.execute_pending(bar("2026-08-03T14:01:00+00:00", open=43))
    assert o["average_fill"] > 43  # future open, spread and slippage


def test_gap_position_limit_rechecked(config):
    p = ready(config)
    o = p.order("BUY", 47, 42, T, [])
    p.execute_pending(bar("2026-08-03T14:01:00+00:00", open=60))
    assert o["filled"] <= 33


def test_day_order_expires(config):
    p = ready(config)
    o = p.order("BUY", 10, 42, T, [])
    p.execute_pending(bar("2026-08-04T14:00:00+00:00"))
    assert o["status"] == "CANCELLED"


def test_limit_fill_not_guaranteed(config):
    p = ready(config)
    o = p.order("BUY", 10, 42, T, [], limit=40)
    p.execute_pending(bar("2026-08-03T14:01:00+00:00"))
    assert o["filled"] == 0


def test_round_trip_fee_conservation(config):
    p = ready(config)
    p.order("BUY", 10, 42, T, [])
    p.execute_pending(bar("2026-08-03T14:01:00+00:00"))
    p.order("SELL", 10, 43, "2026-08-03T14:02:00+00:00", [])
    p.execute_pending(bar("2026-08-03T14:03:00+00:00", open=43))
    trade = p.s["trades"][0]
    assert p.s["cash"] - 10000 == pytest.approx(trade["net_pnl"])
    assert trade["net_pnl"] == pytest.approx(trade["gross_pnl"] - trade["fees"])
    assert p.s["position"]["quantity"] == 0


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("kill_level", 2, "KILL_SWITCH"),
        ("paused", True, "ENTRIES_PAUSED"),
        ("daily_entries", 5, "MAX_TRADES_PER_DAY"),
        ("consecutive_losses", 3, "MAX_CONSECUTIVE_LOSSES"),
        ("cash", 9700, "MAX_DAILY_LOSS"),
    ],
)
def test_risk_limits(config, field, value, code):
    p = ready(config)
    p.s[field] = value
    assert p.risk.check(p.s, 42, timestamp(T), T, True, 10) == code


@pytest.mark.parametrize(
    "connected,age,qty,pending,expected",
    [
        (False, 0, 10, False, "WEBSOCKET_DISCONNECTED"),
        (True, 31, 10, False, "STALE_MARKET_DATA"),
        (True, 0, 100, False, "MAX_POSITION_SIZE"),
        (True, 0, 10, True, "PENDING_OR_UNKNOWN_ORDER"),
    ],
)
def test_market_safety(config, connected, age, qty, pending, expected):
    p = ready(config)
    assert (
        p.risk.check(
            p.s, 42, timestamp(T), iso(timestamp(T) - timedelta(seconds=age)), connected, qty, pending
        )
        == expected
    )


def test_market_close_and_cutoff(config):
    p = ready(config)
    for time, code in [
        ("2026-08-03T20:01:00+00:00", "MARKET_CLOSED"),
        ("2026-08-03T19:50:00+00:00", "CLOSE_ENTRY_CUTOFF"),
    ]:
        assert p.risk.check(p.s, 42, timestamp(time), time, True, 10) == code


def test_broker_calendar_required_and_holiday(config):
    p = ready(config)
    p.s["source"] = "toss"
    assert p.risk.check(p.s, 42, timestamp(T), T, True, 10) == "BROKER_CALENDAR_UNAVAILABLE"
    p.s["broker_account"] = {"calendar": {"today": {"date": "2026-08-03", "regularMarket": None}}}
    assert p.risk.check(p.s, 42, timestamp(T), T, True, 10) == "MARKET_CLOSED"


def test_partial_position_reserves_risk_budget(config):
    c = config.model_copy(update={"max_position_pct": 1, "max_risk_per_trade": 0.001})
    r = RiskManager(c)
    full = r.quantity(10000, 10000, 42)
    assert r.quantity(10000, 10000, 42, invested=full * 42) <= 1


def test_daily_loss_latched_even_after_equity_recovers(config):
    p = ready(config)
    p.s["daily_halted"] = True
    assert p.risk.check(p.s, 42, timestamp(T), T, True, 10) == "MAX_DAILY_LOSS"


def test_pending_order_timeout(config):
    p = ready(config)
    o = p.order("BUY", 10, 42, T, [], limit=40)
    p.execute_pending(bar("2026-08-03T14:03:00+00:00"))
    assert o["status"] == "CANCELLED" and o["filled"] == 0


def test_invalid_bar_quarantined_without_engine_crash(config, store):
    e = TradingEngine(config, store)
    e.ingest([bar(open=-1, close=-1)], simulate=True)
    assert e.s["last_block"] == "INVALID_BAR" and not e.history["SOXL"]


def test_calendar_holiday_early_close_dst():
    assert not session(timestamp("2026-12-25T15:00:00+00:00"))["open"]
    assert not session(timestamp("2026-11-27T18:01:00+00:00"))["open"]
    assert session(timestamp("2026-08-03T13:30:00+00:00"))["open"]
    assert session(timestamp("2026-01-05T14:30:00+00:00"))["open"]


@pytest.mark.parametrize("px", [0, -1, nan, float("inf")])
def test_invalid_ticks_and_price(config, px):
    with pytest.raises(ValueError):
        BarBuilder().tick("SOXL", timestamp(T), px, 10)
    assert RiskManager(config).quantity(10000, 10000, px) == 0


def test_bar_builder_no_fake_gaps():
    bb = BarBuilder()
    bb.tick("SOXL", timestamp(T), 42, 10)
    bb.tick("SOXL", timestamp(T) + timedelta(seconds=5), 43, 5)
    closed = bb.tick("SOXL", timestamp(T) + timedelta(minutes=3), 44, 2)
    assert (closed.open, closed.high, closed.close, closed.volume) == (42, 43, 43, 15)
    assert closed.time == "2026-08-03T14:01:00+00:00"
    with pytest.raises(ValueError, match="OUT_OF_ORDER"):
        bb.tick("SOXL", timestamp(T), 42, 1)


def test_five_minute_only_complete():
    bs = [bar(iso(timestamp(T) + timedelta(minutes=i + 1))) for i in range(5)]
    assert aggregate(bs, 5)[0].volume == 50000
    assert aggregate(bs[:4], 5) == []


def test_kill_levels(config):
    p = ready(config)
    o = p.order("BUY", 10, 42, T, [])
    p.kill(1)
    assert o["status"] == "SUBMITTED"
    p.kill(2)
    assert o["status"] == "CANCELLED"
    with pytest.raises(ValueError, match="LEVEL_3_DISABLED"):
        p.kill(3)


def test_level_three_explicit_and_exit(config):
    c = config.model_copy(update={"allow_kill_liquidation": True})
    p = ready(c)
    p.order("BUY", 10, 42, T, [])
    p.execute_pending(bar("2026-08-03T14:01:00+00:00"))
    p.s["market_time"] = "2026-08-03T14:02:00+00:00"
    p.kill(3)
    assert p.s["orders"][-1]["side"] == "SELL"
    p.execute_pending(bar("2026-08-03T14:03:00+00:00"))
    assert p.s["position"]["quantity"] == 0


def test_restart_persists_kill_position_orders(config, store):
    p = ready(config)
    p.order("BUY", 10, 42, T, [])
    p.execute_pending(bar("2026-08-03T14:01:00+00:00"))
    p.kill(2)
    store.save(p.s)
    engine = TradingEngine(config, store)
    assert engine.s["kill_level"] == 2 and engine.s["position"]["quantity"] == 10
    assert not engine.s["reconciled"]


def test_live_rejected_even_with_keys():
    with pytest.raises(ValueError, match="LIVE_DISABLED"):
        Settings(_env_file=None, dry_run=False, toss_client_id="a", toss_client_secret="b")


def test_order_reject_cancel_failure_state():
    o = {"status": "SUBMITTING"}
    transition(o, "REJECTED")
    with pytest.raises(ValueError):
        transition(o, "SUBMITTED")
    o = {"status": "CANCEL_PENDING"}
    transition(o, "SUBMITTED")
    assert o["status"] == "SUBMITTED"


async def test_timeout_unknown_never_resubmits(store):
    class Broker:
        calls = 0

        async def submit(self, o):
            self.calls += 1
            raise TimeoutError("response lost after accepted")

    b = Broker()
    o = {"status": "CREATED", "client_order_id": "test", "broker_order_id": None}
    manager = DurableSubmission(store)
    assert (await manager.submit(o, b))["status"] == "UNKNOWN"
    manager = DurableSubmission(store)
    assert (await manager.submit(o, b))["status"] == "UNKNOWN" and b.calls == 1
    assert (await manager.reconcile(o, b))["status"] == "UNKNOWN"


async def test_reconciliation_recovers_partial_fill(store):
    class Broker:
        async def order(self, _):
            return {"status": "PARTIAL_FILLED", "execution": {"filledQuantity": "3"}}

    o = {"status": "UNKNOWN", "client_order_id": "x", "broker_order_id": "broker-id"}
    result = await DurableSubmission(store).reconcile(o, Broker())
    assert result["status"] == "PARTIALLY_FILLED" and result["filled"] == 3
