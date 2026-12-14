"""Observed-print risk regressions; no credentials, network, or real orders."""

from copy import deepcopy
from datetime import timedelta

import pytest

import backend.app.engine as engine_module
from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp
from backend.app.engine import TradingEngine
from backend.app.paper_price_risk import observe_paper_closed_bar, observe_paper_trade
from backend.app.storage import Store

T = timestamp("2026-08-03T14:00:00+00:00")


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setattr(engine_module, "TossClient", lambda config: None)
    engine = TradingEngine(Settings(_env_file=None, data_source="toss"), Store("sqlite:///:memory:"))
    engine.s.update(ws_status="CONNECTED", reconciled=True, day="2026-08-03", running=True, paused=False)
    engine.s["broker_account"] = {"calendar": {"today": {
        "date": "2026-08-03", "regularMarket": {
            "startTime": "2026-08-03T13:30:00+00:00", "endTime": "2026-08-03T20:00:00+00:00",
        },
    }}}
    engine.s["cash"] = 9000
    engine.s["position"].update(
        quantity=10, average_price=100, entry_time=iso(T - timedelta(minutes=1)),
        peak_close=100, strategy="multifactor",
    )
    return engine


def book(engine, when, price):
    engine.ws_message({"topic": "orderbook:us:SOXL", "data": {
        "timestamp": iso(when), "bids": [{"price": price - .01, "volume": 10000}],
        "asks": [{"price": price + .01, "volume": 10000}],
    }})


def tick(engine, when, price, volume=10000):
    engine.ws_message({"topic": "trade:us:SOXL", "data": {
        "price": price, "volume": volume, "timestamp": iso(when),
    }})


def test_engine_stop_touch_latches_before_recovered_completed_bar(runtime, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    book(runtime, T, 99)
    tick(runtime, T, 99)
    assert runtime.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_TRADE"
    assert not runtime.s["fills"]  # The triggering print must not also fill its new order.
    later = T + timedelta(seconds=1)
    monkeypatch.setattr(engine_module, "utcnow", lambda: later)
    book(runtime, later, 100)
    tick(runtime, later, 100)
    assert runtime.s["position"]["quantity"] == 0
    assert runtime.s["fills"][-1]["reason"] == ["STOP_LOSS_ON_TRADE"]


def test_engine_daily_loss_latches_on_trade_before_bar(runtime, monkeypatch):
    runtime.s["day_start_equity"] = 10200
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    book(runtime, T, 99.5)  # No per-position stop: loss comes from existing day-start equity.
    tick(runtime, T, 99.5)
    assert runtime.s["daily_halted"]
    assert runtime.s["paper_exit_intent"]["reason"] == "MAX_DAILY_LOSS_EXIT"
    assert not runtime.s["fills"]


def test_disconnected_completed_bar_stop_survives_recovery(runtime, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    runtime.s.update(ws_status="DISCONNECTED", reconciled=False)
    runtime.ingest([Bar("SOXL", iso(T), 100, 100, 99, 99, 10000)])
    assert runtime.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_CLOSE"
    assert not runtime.s["orders"] and not runtime.s["fills"]


def test_stop_cancels_aggressive_entry_remainder_and_exits_current_quantity(runtime, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    book(runtime, T, 99)
    entry = runtime.p.order("BUY", 20, 100, iso(T - timedelta(seconds=1)), ["entry"],
                            mode="LIMIT_AGGRESSIVE", limit=101)
    entry.update(status="PARTIALLY_FILLED", filled=10)
    runtime.ingest([Bar("SOXL", iso(T), 100, 100, 99, 99, 10000)])
    assert entry["status"] == "CANCELLED"
    assert runtime.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_CLOSE"
    assert not runtime.s["fills"]


def test_a_completed_bar_low_is_not_an_observed_tick(runtime, monkeypatch):
    """A candle cannot locate a stop touch relative to entry or quote events."""
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    runtime.ingest([Bar("SOXL", iso(T), 100, 100, 98, 100, 10000)])
    assert runtime.s["paper_exit_intent"] is None
    assert not runtime.s["orders"] and not runtime.s["fills"]


def test_existing_exit_cannot_fill_using_a_quote_from_after_its_trade(runtime, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T + timedelta(milliseconds=300))
    book(runtime, T + timedelta(milliseconds=200), 99)
    exit_order = runtime.p.order("SELL", 10, 100, iso(T - timedelta(seconds=1)), ["test"])
    tick(runtime, T + timedelta(milliseconds=100), 99)
    assert exit_order["filled"] == 0 and runtime.s["position"]["quantity"] == 10


def observe(engine, price, when=T, *, received=None, volume=10000):
    return observe_paper_trade(engine.p, price=price, volume=volume,
                               event_time=when, received_at=received or when)


def test_observed_stop_is_durable_without_depth_and_does_not_fill(runtime):
    assert observe(runtime, 99)
    intent = deepcopy(runtime.s["paper_exit_intent"])
    assert intent["reason"] == "STOP_LOSS_ON_TRADE"
    assert intent["trigger_time"] == iso(T) and intent["trigger_price"] == 99
    assert intent["risk_version"] == "observed-paper-price-v1"
    observe(runtime, 100, T + timedelta(seconds=1))
    assert runtime.s["paper_exit_intent"] == intent
    assert not runtime.s["orders"] and not runtime.s["fills"]


def test_observed_stop_cancels_entry_remainder_without_erasing_actual_fill(runtime):
    entry = runtime.p.order("BUY", 20, 100, iso(T - timedelta(seconds=1)), ["entry"],
                            mode="LIMIT_AGGRESSIVE", limit=101)
    entry.update(status="PARTIALLY_FILLED", filled=10)
    assert observe(runtime, 99)
    assert entry["status"] == "CANCELLED" and entry["filled"] == 10
    assert runtime.s["position"]["quantity"] == 10 and runtime.s["cash"] == 9000


@pytest.mark.parametrize("mode", ["LIMIT_PASSIVE", "LIMIT_AGGRESSIVE"])
def test_resting_limit_exit_cannot_delay_protective_market_intent(runtime, mode):
    old_exit = runtime.p.order("SELL", 10, 102, iso(T - timedelta(seconds=1)), ["signal"],
                               mode=mode, limit=102)
    observe(runtime, 99)
    assert old_exit["status"] == "CANCELLED"
    assert runtime.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_TRADE"


def test_existing_market_exit_is_preserved_without_duplicate_order(runtime):
    old_exit = runtime.p.order("SELL", 10, 99, iso(T - timedelta(seconds=1)), ["signal"], mode="MARKET")
    observe(runtime, 99)
    assert old_exit["status"] == "SUBMITTED"
    assert len(runtime.s["orders"]) == 1


def test_price_observer_never_mutates_broker_order_or_arms_live(runtime):
    live_order = runtime.p.order("BUY", 1, 100, iso(T - timedelta(seconds=1)), ["test"])
    live_order["mode"] = "LIVE"  # Deliberately injected into wrong ledger to test the boundary.
    before = deepcopy(live_order)
    observe(runtime, 99)
    assert live_order == before
    assert not runtime.live.s["armed"]


@pytest.mark.parametrize("price,volume,offset,received_offset", [
    (float("nan"), 1, 0, 0), (float("inf"), 1, 0, 0), (0, 1, 0, 0),
    (99, 0, 0, 0), (99, -1, 0, 0), (99, float("inf"), 0, 0),
    (99, 1, 0, 31), (99, 1, 1, 0), (99, 1, -61, 0),
])
def test_unobserved_or_invalid_price_cannot_trigger_or_update_peak(
    runtime, price, volume, offset, received_offset,
):
    before = deepcopy(runtime.s)
    assert not observe(runtime, price, T + timedelta(seconds=offset), volume=volume,
                       received=T + timedelta(seconds=received_offset))
    assert runtime.s == before


def test_older_timestamp_ticks_do_not_add_new_risk(runtime):
    observe(runtime, 100, T + timedelta(seconds=1))
    before = deepcopy(runtime.s)
    assert not observe(runtime, 99, T)
    assert runtime.s == before


def test_distinct_accepted_prints_at_same_timestamp_still_observe_stop(runtime):
    observe(runtime, 100, T)
    assert runtime.s["paper_exit_intent"] is None
    assert observe(runtime, 99, T)
    assert runtime.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_TRADE"
    assert runtime.s["paper_exit_intent"]["trigger_time"] == iso(T)
    assert runtime.s["paper_exit_intent"]["trigger_price"] == 99


def test_accepted_post_entry_frame_with_same_exchange_timestamp_observes_stop(runtime):
    # This hook is reached after the previous arrival applied its entry fill;
    # equal exchange timestamps do not imply these are the same received frame.
    runtime.s["position"]["entry_time"] = iso(T)
    assert observe(runtime, 99, T)
    assert runtime.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_TRADE"
    assert not runtime.s["fills"]


def test_engine_filters_actual_duplicate_frame_before_price_observer(runtime, monkeypatch):
    observations = []
    observer = engine_module.observe_paper_trade

    def counted_observer(*args, **kwargs):
        observations.append((kwargs["event_time"], kwargs["price"], kwargs["volume"]))
        return observer(*args, **kwargs)

    monkeypatch.setattr(engine_module, "observe_paper_trade", counted_observer)
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    book(runtime, T, 100)
    tick(runtime, T, 100)
    before = deepcopy(runtime.s)
    prints = list(runtime.micro.prints)
    tick(runtime, T, 100)
    assert runtime.s == before
    assert list(runtime.micro.prints) == prints
    assert len(observations) == 1


def test_engine_distinct_equal_timestamp_low_latches_but_cannot_fill_on_trigger(runtime, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    book(runtime, T, 100)
    tick(runtime, T, 100)
    assert runtime.s["paper_exit_intent"] is None
    book(runtime, T, 99)
    tick(runtime, T, 99)
    assert runtime.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_TRADE"
    assert runtime.s["orders"][-1]["created"] == iso(T)
    assert not runtime.s["fills"]
    later = T + timedelta(seconds=1)
    monkeypatch.setattr(engine_module, "utcnow", lambda: later)
    book(runtime, later, 100)
    tick(runtime, later, 100)
    assert runtime.s["position"]["quantity"] == 0
    assert runtime.s["fills"][-1]["reason"] == ["STOP_LOSS_ON_TRADE"]


def test_engine_accepted_frame_after_entry_with_equal_exchange_time_latches_stop(runtime, monkeypatch):
    runtime.s["position"]["entry_time"] = iso(T)
    monkeypatch.setattr(engine_module, "utcnow", lambda: T + timedelta(milliseconds=200))
    book(runtime, T, 99)
    tick(runtime, T, 99)
    assert runtime.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_TRADE"
    assert runtime.s["paper_exit_intent"]["created"] == iso(T + timedelta(milliseconds=200))
    assert not runtime.s["fills"]


def test_trailing_uses_only_preceding_accepted_print_peak(runtime):
    runtime.c.paper_exit_policy = "trailing"
    runtime.c.paper_trailing_activation_pct = .01
    runtime.s["position"]["peak_close"] = 200  # Must not masquerade as observed trade history.
    observe(runtime, 100)
    assert runtime.s["paper_exit_intent"] is None
    observe(runtime, 101.2, T + timedelta(seconds=1))
    assert runtime.s["paper_exit_intent"] is None
    observe(runtime, 100.3, T + timedelta(seconds=2))
    assert runtime.s["paper_exit_intent"]["reason"] == "TRAILING_STOP_ON_TRADE"
    assert runtime.s["paper_price_risk"]["peak_trade"] == 101.2


def test_flat_and_new_position_clear_previous_observed_peak(runtime):
    runtime.c.paper_exit_policy = "trailing"
    observe(runtime, 101.2)
    runtime.s["position"].update(quantity=0, average_price=0, entry_time=None)
    runtime.s["cash"] = 10000
    assert observe(runtime, 100, T + timedelta(seconds=1))
    assert "paper_price_risk" not in runtime.s
    runtime.s["position"].update(quantity=10, average_price=100, entry_time=iso(T + timedelta(seconds=2)))
    runtime.s["cash"] = 9000
    observe(runtime, 100, T + timedelta(seconds=3))
    assert runtime.s["paper_price_risk"]["peak_trade"] == 100
    assert runtime.s["paper_exit_intent"] is None


def test_daily_halt_uses_known_same_day_basis_and_persists_after_recovery(runtime):
    runtime.s["day_start_equity"] = 10200
    observe(runtime, 99.5)
    assert runtime.s["daily_halted"]
    assert runtime.s["paper_exit_intent"]["reason"] == "MAX_DAILY_LOSS_EXIT"
    observe(runtime, 101, T + timedelta(seconds=1))
    assert runtime.s["daily_halted"]
    assert runtime.s["day_start_equity"] == 10200


def test_trade_does_not_invent_a_new_day_baseline(runtime):
    runtime.s.update(day="2026-07-31", day_start_equity=20000)
    observe(runtime, 100)
    assert runtime.s["day"] == "2026-07-31"
    assert runtime.s["day_start_equity"] == 20000
    assert not runtime.s["daily_halted"] and not runtime.s["paper_exit_intent"]


def test_future_entry_cannot_change_daily_loss_from_an_older_print(runtime):
    runtime.s["day_start_equity"] = 20000
    runtime.s["position"]["entry_time"] = iso(T + timedelta(seconds=1))
    assert not observe(runtime, 99)
    assert not runtime.s["daily_halted"] and not runtime.s["paper_exit_intent"]


@pytest.mark.parametrize("policy,expected", [("fixed", "TAKE_PROFIT_ON_TRADE"), ("signal", None)])
def test_fixed_target_is_observed_but_signal_policy_keeps_its_existing_exit_rule(runtime, policy, expected):
    runtime.c.paper_exit_policy = policy
    observe(runtime, 102)
    assert (runtime.s.get("paper_exit_intent") or {}).get("reason") == expected


def test_fresh_disconnected_close_can_be_latched_without_using_high_low(runtime):
    runtime.s.update(ws_status="DISCONNECTED", reconciled=False)
    bar = Bar("SOXL", iso(T), 100, 104, 90, 99, 10000)
    assert observe_paper_closed_bar(runtime.p, bar, received_at=T)
    assert runtime.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_CLOSE"
    assert runtime.s["paper_exit_intent"]["trigger_price"] == 99
    assert not runtime.s["orders"] and not runtime.s["fills"]


def test_recovered_close_and_stale_historical_close_do_not_invent_a_stop(runtime):
    recovered = Bar("SOXL", iso(T), 100, 104, 90, 100, 10000)
    assert not observe_paper_closed_bar(runtime.p, recovered, received_at=T)
    stale = Bar("SOXL", iso(T), 100, 100, 90, 99, 10000)
    assert not observe_paper_closed_bar(runtime.p, stale, received_at=T + timedelta(seconds=31))
    assert runtime.s["paper_exit_intent"] is None


@pytest.mark.parametrize("condition", ["stopped", "kill", "closed", "no_depth"])
def test_risk_observer_does_not_bypass_execution_controls(runtime, monkeypatch, condition):
    observe(runtime, 99)
    when = T
    if condition == "stopped":
        runtime.s["running"] = False
    elif condition == "kill":
        runtime.s["kill_level"] = 2
    elif condition == "closed":
        when = timestamp("2026-08-03T20:01:00+00:00")
    monkeypatch.setattr(engine_module, "utcnow", lambda: when)
    if condition != "no_depth":
        book(runtime, when, 99)
    runtime.s["last_tick"] = iso(when)
    runtime.s["quotes"].setdefault("SOXL", {}).update(price=99, time=iso(when))
    runtime.paper_safety_sweep(when)
    assert runtime.s["paper_exit_intent"]
    assert not runtime.s["orders"] and not runtime.s["fills"]


def test_demo_portfolio_never_acquires_new_price_observer_behavior(runtime):
    runtime.c.data_source = "demo"
    before = deepcopy(runtime.s)
    assert not observe(runtime, 99)
    assert runtime.s == before


def test_price_intent_and_observed_peak_survive_restart_but_do_not_restart_trading(runtime, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    observe(runtime, 99)
    runtime.persist()
    restored = TradingEngine(runtime.c, runtime.db)
    assert restored.s["paper_exit_intent"] == runtime.s["paper_exit_intent"]
    assert restored.s["paper_price_risk"] == runtime.s["paper_price_risk"]
    observe(restored, 100, T + timedelta(seconds=1))
    assert restored.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_TRADE"
    assert not restored.s["running"] and restored.s["paused"]
    assert not restored.s["orders"] and not restored.s["fills"]


def test_paused_new_entries_do_not_block_protective_exit_intent(runtime, monkeypatch):
    runtime.s["paused"] = True
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    book(runtime, T, 99)
    runtime.s["last_tick"] = iso(T)
    runtime.s["quotes"]["SOXL"].update(price=99, time=iso(T))
    observe(runtime, 99)
    assert runtime.paper_safety_sweep(T)
    assert runtime.s["orders"][-1]["reason"] == ["STOP_LOSS_ON_TRADE"]
    assert not runtime.s["fills"]


def test_flat_cash_loss_halts_without_fabricating_position_exit(runtime):
    runtime.s["position"].update(quantity=0, average_price=0, entry_time=None)
    runtime.s["cash"] = 9700
    assert observe(runtime, 100)
    assert runtime.s["daily_halted"]
    assert runtime.s["paper_exit_intent"] is None
    assert not runtime.s["orders"]


def test_negative_cash_cannot_disable_daily_loss_guard(runtime):
    runtime.s["cash"] = -10
    observe(runtime, 100)
    assert runtime.s["daily_halted"]
    assert runtime.s["paper_exit_intent"]["reason"] == "MAX_DAILY_LOSS_EXIT"


@pytest.mark.parametrize("seconds", [-1900, 21601])
def test_extended_hours_prices_do_not_trigger_regular_session_stop(runtime, seconds):
    when = T + timedelta(seconds=seconds)
    before = deepcopy(runtime.s)
    assert not observe(runtime, 99, when)
    assert runtime.s == before


def test_timestamp_only_observation_does_not_request_full_snapshot(runtime):
    assert observe(runtime, 100, T)
    for seconds in (1, 2, 3):
        assert not observe(runtime, 100, T + timedelta(seconds=seconds))
        assert runtime.s["paper_price_risk"]["last_trade_time"] == iso(T + timedelta(seconds=seconds))
    assert not runtime.s["paper_exit_intent"]


def test_new_peak_and_threshold_at_equal_timestamp_require_immediate_snapshot(runtime):
    assert observe(runtime, 100, T)
    assert observe(runtime, 100.5, T)
    assert runtime.s["paper_price_risk"]["peak_trade"] == 100.5
    assert observe(runtime, 99, T)
    assert runtime.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_TRADE"
    assert not observe(runtime, 99, T + timedelta(seconds=1))


def test_heartbeat_restores_latest_ordering_watermark_without_rewriting_ledger(runtime, monkeypatch):
    from sqlalchemy import text

    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    assert observe(runtime, 100, T)
    runtime.persist()
    with runtime.db.engine.connect() as connection:
        durable_before = connection.execute(text("SELECT payload FROM state WHERE id=1")).scalar()
    latest = T + timedelta(seconds=2)
    assert not observe(runtime, 100, latest)
    runtime.s["heartbeat"] = iso(latest)
    runtime.db.touch(runtime.s)
    with runtime.db.engine.connect() as connection:
        assert connection.execute(text("SELECT payload FROM state WHERE id=1")).scalar() == durable_before
    monkeypatch.setattr(engine_module, "utcnow", lambda: latest)
    restored = TradingEngine(runtime.c, runtime.db)
    assert restored.s["paper_price_risk"]["last_trade_time"] == iso(latest)
    assert restored.s["paper_price_risk"]["peak_trade"] == 100
    assert not observe(restored, 99, T + timedelta(seconds=1), received=latest)
    assert not restored.s["paper_exit_intent"] and not restored.s["running"]


def test_engine_skips_full_saves_for_unchanged_prices_but_persists_new_peak_and_stop(runtime, monkeypatch):
    saves = []
    persist = runtime.persist

    def counted_persist(*args, **kwargs):
        saves.append(runtime.s["last_tick"])
        return persist(*args, **kwargs)

    monkeypatch.setattr(runtime, "persist", counted_persist)
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    book(runtime, T, 100)
    tick(runtime, T, 100)
    assert len(saves) == 1
    for millis in (100, 200, 300):
        now = T + timedelta(milliseconds=millis)
        monkeypatch.setattr(engine_module, "utcnow", lambda now=now: now)
        tick(runtime, now, 100)
    assert len(saves) == 1
    peak_time = T + timedelta(milliseconds=400)
    monkeypatch.setattr(engine_module, "utcnow", lambda: peak_time)
    book(runtime, peak_time, 100.5)
    tick(runtime, peak_time, 100.5)
    assert len(saves) == 2
    assert runtime.db.load()["paper_price_risk"]["peak_trade"] == 100.5
    stop_time = T + timedelta(milliseconds=500)
    monkeypatch.setattr(engine_module, "utcnow", lambda: stop_time)
    book(runtime, stop_time, 99)
    tick(runtime, stop_time, 99)
    assert len(saves) == 3
    assert runtime.db.load()["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_TRADE"
    assert not runtime.s["fills"]
