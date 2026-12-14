"""NoiseArea execution contracts with synthetic market evidence and no broker."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest

from backend.app.config import Settings
from backend.app.domain import Bar, iso
from backend.app.paper_noise_area import NoiseAreaPaper, validate_noise_state
from backend.app.paper_noise_context import NoiseAreaContext
from backend.app.portfolio import PaperPortfolio
from backend.app.runtime_noise_area import NoiseAreaError
from tests.test_paper_noise_context import context_payload


def make_case(*, interval=5, capital=10000, participation=.01, day="2026-08-03", **settings):
    payload, original, clock = context_payload(day=day, interval=interval)
    context = NoiseAreaContext(payload, as_of=clock["as_of"])
    bars = [Bar(b.symbol, b.time, 100. if i == 0 else 103., 104., 99., 103., b.volume, b.source)
            for i, b in enumerate(original)]
    values = {name: field.get_default(call_default_factory=True)
              for name, field in Settings.model_fields.items()}
    values.update(data_source="toss", dry_run=True, initial_capital=capital,
                  participation_rate=participation, paper_execution_mode="MARKET",
                  max_trades_per_day=2)
    values.update(settings)
    config = Settings(_env_file=None, **values)
    portfolio = PaperPortfolio(config, observe_directional=False)
    portfolio.s.update(strategy="noise_area", enabled_strategies=["noise_area"],
                       ws_status="CONNECTED", reconciled=True)
    controller = NoiseAreaPaper(portfolio, context)
    return SimpleNamespace(p=portfolio, c=controller, context=context, bars=bars,
                           clock=clock, interval=interval, config=config)


def signal(case, *, minutes=30, entry_ready=True, received_at=None):
    prefix = case.bars[:minutes // case.interval]
    at = received_at or case.clock["opening"] + timedelta(minutes=minutes)
    return case.c.on_prefix(prefix, received_at=at, entry_ready=entry_ready, interval=case.interval)


def trade(case, *, seconds=1, price=103., volume=100000., quote=True, **changes):
    at = case.clock["as_of"] + timedelta(seconds=seconds)
    args = dict(price=price, volume=volume, event_time=at, received_at=at,
                bid=price - .1 if quote else None, ask=price + .1 if quote else None,
                quote_time=at - timedelta(milliseconds=100) if quote else None,
                connected=True, entry_ready=True)
    args.update(changes)
    return case.c.on_trade(**args)


def buy(case, *, volume=100000.):
    assert signal(case)
    assert len(case.p.s["orders"]) == 1
    assert trade(case, volume=volume)
    assert case.p.s["position"]["quantity"] > 0
    validate_noise_state(case.p, case.context)
    return case.p.s["orders"][0]


def test_one_minute_prefixes_persist_five_minute_wait_and_buy_watermarks_once():
    case = make_case(interval=1)
    assert signal(case, minutes=5)
    assert case.c.n["last_row_at"] == case.bars[4].time
    assert case.p.s["orders"] == []
    assert signal(case)
    assert len(case.p.s["orders"]) == 1
    first = deepcopy(case.p.s["orders"])
    assert signal(case, minutes=31)  # Extended raw prefix also needs a durable hash.
    assert case.c.n["last_row_at"] == case.bars[29].time
    assert case.p.s["orders"] == first
    assert not signal(case, minutes=31)
    validate_noise_state(case.p, case.context)


def test_blocked_entry_cannot_reinterpret_same_five_minute_close_after_readiness_changes():
    case = make_case()
    assert signal(case, entry_ready=False)
    assert case.p.s["orders"] == []
    assert not signal(case, entry_ready=True)
    assert case.p.s["orders"] == []
    validate_noise_state(case.p, case.context)


def test_zero_volume_does_not_consume_attempt_but_positive_zero_capacity_does():
    case = make_case()
    assert signal(case)
    order = case.p.s["orders"][0]
    assert not trade(case, volume=0)
    assert order["noise_attempted_at"] is None and order["status"] == "SUBMITTED"
    assert trade(case, seconds=2, volume=1)
    assert order["status"] == "CANCELLED" and order["filled"] == 0
    assert order["noise_attempted_at"] == iso(case.clock["as_of"] + timedelta(seconds=2))
    assert case.p.s["daily_entries"] == 0
    trade(case, seconds=3)
    assert case.p.s["fills"] == [] and case.p.s["position"]["quantity"] == 0
    validate_noise_state(case.p, case.context)


def test_partial_buy_has_one_fill_then_cancels_all_remaining_shares():
    case = make_case()
    order = buy(case, volume=100)
    assert order["quantity"] > order["filled"] == 1
    assert order["status"] == "CANCELLED"
    assert case.p.s["daily_entries"] == 1
    assert case.c.n["initial_stop"] == order["noise_initial_stop"] == pytest.approx(102.)
    trade(case, seconds=2)
    assert len(case.p.s["fills"]) == 1 and case.p.s["position"]["quantity"] == 1
    validate_noise_state(case.p, case.context)


@pytest.mark.parametrize("price,commission", [(103., .001), (120., .001), (200., .001), (103., .1)])
def test_buy_caps_use_modeled_fill_price_absolute_stop_and_after_cost_equity(price, commission):
    case = make_case(buy_commission=commission)
    assert signal(case)
    order = case.p.s["orders"][0]
    stop = order["noise_initial_stop"]
    assert trade(case, price=price)
    assert order["status"] in {"FILLED", "CANCELLED"}
    assert len(case.p.s["fills"]) <= 1
    if case.p.s["fills"]:
        fill = case.p.s["fills"][0]
        after = case.p.equity(price)
        assert fill["quantity"] * fill["price"] <= after * .20 + 1e-8
        assert fill["quantity"] * (fill["price"] - stop) <= after * .005 + 1e-8
        assert case.p.s["cash"] >= 0
        assert case.c.n["initial_stop"] == stop
    validate_noise_state(case.p, case.context)


def test_gap_below_fixed_initial_stop_cancels_buy_without_repricing_stop():
    case = make_case()
    assert signal(case)
    order = case.p.s["orders"][0]
    assert order["noise_initial_stop"] == pytest.approx(102.)
    assert trade(case, price=100.)
    assert order["status"] == "CANCELLED" and order["filled"] == 0
    assert order["noise_initial_stop"] == pytest.approx(102.)
    assert case.p.s["fills"] == []
    validate_noise_state(case.p, case.context)


@pytest.mark.parametrize("price,expected", [(103., 1), (200., 0)])
def test_million_won_reference_ledger_never_forces_one_share_after_price_gap(price, expected):
    # The frozen reference conversion is739.12USD; this is not a live FX quote.
    case = make_case(capital=739.12)
    assert signal(case)
    assert trade(case, price=price)
    assert case.p.s["position"]["quantity"] == expected
    if expected:
        fill = case.p.s["fills"][0]
        assert fill["quantity"] * fill["price"] <= case.p.equity(price) * .20
        assert fill["quantity"] * (fill["price"] - case.c.n["initial_stop"]) <= case.p.equity(price) * .005
    else:
        assert case.p.s["cash"] == 739.12 and case.p.s["fills"] == []
        assert case.p.s["orders"][0]["status"] == "CANCELLED"
    validate_noise_state(case.p, case.context)


def test_stale_future_and_same_decision_time_prints_cannot_consume_buy_attempt():
    case = make_case()
    assert signal(case)
    order = case.p.s["orders"][0]
    assert trade(case, seconds=0)  # Pending-order dedup evidence is itself durable.
    assert not trade(case, seconds=1, received_at=case.clock["as_of"] + timedelta(seconds=32))
    assert not trade(case, seconds=2, received_at=case.clock["as_of"] + timedelta(seconds=1))
    assert order["noise_attempted_at"] is None and order["filled"] == 0
    assert trade(case, seconds=33)
    assert order["filled"] > 0
    validate_noise_state(case.p, case.context)


def test_stop_without_quote_latches_and_sell_partials_survive_expiry_until_flat():
    case = make_case()
    buy(case)
    held = case.p.s["position"]["quantity"]
    assert held > 2
    assert trade(case, seconds=2, price=101., quote=False)
    assert case.p.s["position"]["quantity"] == held
    assert len(case.p.s["fills"]) == 1
    intent = deepcopy(case.p.s["paper_exit_intent"])
    assert intent["reason"] == "initial_risk_stop"
    assert trade(case, seconds=3, price=101., volume=100)
    assert case.p.s["position"]["quantity"] == held - 1
    assert case.p.s["paper_exit_intent"] == intent
    assert not case.c.sweep(case.clock["as_of"] + timedelta(seconds=130))
    assert case.p.s["paper_exit_intent"] == intent
    assert trade(case, seconds=131, price=101., volume=100000)
    assert case.p.s["position"]["quantity"] == 0
    assert case.p.s["paper_exit_intent"] is None
    assert case.c.n["initial_stop"] is None and case.c.n["entry_order_id"] is None
    assert case.c.n["last_flat_at"] == iso(case.clock["as_of"] + timedelta(seconds=131))
    validate_noise_state(case.p, case.context)


def test_same_tick_cannot_both_latch_protective_sell_and_fill_it():
    case = make_case()
    buy(case)
    held = case.p.s["position"]["quantity"]
    assert trade(case, seconds=2, price=101.)
    assert case.p.s["position"]["quantity"] == held
    assert [fill["side"] for fill in case.p.s["fills"]] == ["BUY"]
    assert trade(case, seconds=3, price=101.)
    assert case.p.s["position"]["quantity"] == 0
    validate_noise_state(case.p, case.context)


def test_equal_timestamp_a_b_a_frames_never_reuse_sell_volume():
    case = make_case()
    buy(case)
    assert trade(case, seconds=2, price=101.)
    assert trade(case, seconds=3, price=101., volume=100)
    trade(case, seconds=3, price=100.9, volume=100)
    before = deepcopy(case.p.s)
    assert not trade(case, seconds=3, price=101., volume=100)
    assert case.p.s == before
    validate_noise_state(case.p, case.context)


def test_nonpositive_modeled_sell_price_never_corrupts_cash_or_discards_exit():
    case = make_case()
    buy(case)
    assert trade(case, seconds=2, price=101.)
    held, cash, fills = case.p.s["position"]["quantity"], case.p.s["cash"], len(case.p.s["fills"])
    trade(case, seconds=3, price=101., bid=.001, ask=.002)
    assert case.p.s["position"]["quantity"] == held
    assert case.p.s["cash"] == cash and len(case.p.s["fills"]) == fills
    assert case.p.s["paper_exit_intent"] is not None
    validate_noise_state(case.p, case.context)


def test_final_thirty_minute_signal_may_fill_before_five_minute_exit_boundary():
    case = make_case()
    minutes = int((case.context.closing - case.context.opening).total_seconds() / 60) - 30
    assert signal(case, minutes=minutes)
    assert len(case.p.s["orders"]) == 1
    at = case.context.closing - timedelta(minutes=30) + timedelta(seconds=1)
    assert trade(case, event_time=at, received_at=at, quote_time=at - timedelta(milliseconds=100))
    assert case.p.s["position"]["quantity"] > 0
    assert case.c.sweep(case.context.closing - timedelta(minutes=5))
    assert case.p.s["paper_exit_intent"]["reason"] == "session_exit"
    validate_noise_state(case.p, case.context)


def test_closed_bar_earlier_than_later_flat_time_is_not_redecided_or_raised():
    case = make_case()
    buy(case)
    assert trade(case, seconds=301, price=101.)
    assert trade(case, seconds=302, price=101.)
    assert case.p.s["position"]["quantity"] == 0
    # A newly received 35m close predates the later flat print and cannot re-decide.
    assert signal(case, minutes=35, received_at=case.clock["as_of"] + timedelta(seconds=303))
    assert len(case.p.s["orders"]) == 2
    validate_noise_state(case.p, case.context)


def test_pending_print_without_quote_is_durable_and_cannot_gain_a_fill_after_restart():
    case = make_case()
    assert signal(case)
    assert trade(case, quote=False)
    assert case.p.s["orders"][0]["noise_attempted_at"] is None
    saved = deepcopy(case.p.s)
    restored = PaperPortfolio(case.config, saved, observe_directional=False)
    case.p, case.c = restored, NoiseAreaPaper(restored, case.context)
    assert not trade(case, quote=True)
    assert case.p.s["fills"] == []
    assert trade(case, seconds=2, quote=True)
    assert len(case.p.s["fills"]) == 1
    validate_noise_state(case.p, case.context)


def test_entry_print_already_touching_stop_latches_without_reusing_entry_volume():
    case = make_case()
    assert signal(case)
    assert trade(case, price=102., bid=101.9, ask=102.1)
    assert case.p.s["position"]["quantity"] > 0
    assert case.p.s["paper_exit_intent"]["reason"] == "initial_risk_stop"
    assert [fill["side"] for fill in case.p.s["fills"]] == ["BUY"]
    assert trade(case, seconds=2, price=102.)
    assert case.p.s["position"]["quantity"] == 0
    validate_noise_state(case.p, case.context)


def test_sell_costs_crossing_daily_limit_latch_halt_in_same_fill_snapshot():
    case = make_case()
    buy(case)
    assert trade(case, seconds=2, price=101.)
    held, cash = case.p.s["position"]["quantity"], case.p.s["cash"]
    threshold = case.p.s["day_start_equity"] * .98
    price = (threshold - cash) / held + .0001
    assert case.p.equity(price) > threshold
    assert trade(case, seconds=3, price=price)
    assert case.p.s["position"]["quantity"] == 0
    assert case.p.s["cash"] < threshold
    assert case.p.s["daily_halted"] is True
    validate_noise_state(case.p, case.context)


def test_cooldown_starts_only_when_flat_and_two_filled_entries_exhaust_day():
    case = make_case()
    buy(case)
    assert trade(case, seconds=2, price=101.)
    assert trade(case, seconds=3, price=101.)
    assert case.p.s["position"]["quantity"] == 0
    assert case.p.s["daily_entries"] == 1
    assert signal(case, minutes=60)  # Only29m57s after complete exit.
    assert len(case.p.s["orders"]) == 2
    assert signal(case, minutes=90)
    assert len(case.p.s["orders"]) == 3
    assert trade(case, seconds=3601)
    assert case.p.s["daily_entries"] == 2
    assert trade(case, seconds=3602, price=101.)
    assert trade(case, seconds=3603, price=101.)
    assert case.p.s["position"]["quantity"] == 0
    assert case.p.s["daily_halted"] is False
    assert signal(case, minutes=150)
    assert len(case.p.s["orders"]) == 4
    assert case.p.s["signal"]["reason"] == "entry_limit"
    validate_noise_state(case.p, case.context)


def test_daily_loss_boundary_is_strict_and_latches_after_recovery():
    case = make_case(capital=1000, buy_commission=0, sell_commission=0, sec_fee=0, slippage_bps=0)
    assert signal(case)
    assert trade(case, bid=103., ask=104.)
    assert case.p.s["position"]["quantity"] == 1 and case.p.s["cash"] == 896.
    assert case.p.equity(84.) == case.p.s["day_start_equity"] * .98
    assert trade(case, seconds=2, price=84., quote=False)
    assert case.p.s["daily_halted"] is False
    assert trade(case, seconds=3, price=83.99, quote=False)
    assert case.p.s["daily_halted"] is True
    assert trade(case, seconds=4, price=103., quote=False)
    assert case.p.s["daily_halted"] is True
    validate_noise_state(case.p, case.context)


def test_early_close_sweep_requires_exit_without_final_candle_or_fabricated_fill():
    case = make_case(day="2026-11-27")
    buy(case)
    assert (case.context.closing - case.context.opening).total_seconds() == 210 * 60
    fills = deepcopy(case.p.s["fills"])
    assert case.c.sweep(case.context.closing - timedelta(minutes=5))
    assert case.p.s["paper_exit_intent"]["reason"] == "session_exit"
    assert case.p.s["fills"] == fills
    assert case.c.n["last_row_at"] == case.bars[5].time
    assert not trade(case, event_time=case.context.closing, received_at=case.context.closing,
                     quote_time=case.context.closing - timedelta(milliseconds=100))
    assert case.p.s["fills"] == fills and case.p.s["position"]["quantity"] > 0
    validate_noise_state(case.p, case.context)


def test_thirty_minute_cooldown_begins_at_final_partial_sell_not_first_sell():
    case = make_case()
    buy(case)
    assert trade(case, seconds=2, price=101.)
    assert trade(case, seconds=3, price=101., volume=100)
    assert case.c.n["last_flat_at"] is None
    assert case.p.s["position"]["quantity"] > 0
    assert trade(case, seconds=1800, price=101.)
    assert case.p.s["position"]["quantity"] == 0
    assert case.c.n["last_flat_at"] == iso(case.clock["opening"] + timedelta(minutes=60))
    assert signal(case, minutes=60, received_at=case.clock["opening"] + timedelta(minutes=60, seconds=1))
    assert len(case.p.s["orders"]) == 2
    assert signal(case, minutes=90)  # Exactly30 minutes after the final partial SELL.
    assert len(case.p.s["orders"]) == 3
    assert case.p.s["orders"][-1]["side"] == "BUY"
    validate_noise_state(case.p, case.context)


def test_midrun_fee_change_is_rejected_before_attempt_or_ledger_mutation():
    case = make_case()
    assert signal(case)
    before = deepcopy(case.p.s)
    case.config.buy_commission += .001
    with pytest.raises(NoiseAreaError, match="BINDING_CHANGED"):
        trade(case)
    assert case.p.s == before


@pytest.mark.parametrize("trigger", ["clock", "repeat_prefix", "trade_unready", "trade_disconnected"])
def test_lost_entry_readiness_cancels_waiting_buy_even_without_a_quote_or_new_signal(trigger):
    case = make_case()
    assert signal(case)
    order = case.p.s["orders"][0]
    if trigger == "clock":
        changed = case.c.sweep(case.clock["as_of"] + timedelta(seconds=1), entry_ready=False)
    elif trigger == "repeat_prefix":
        changed = signal(case, entry_ready=False)
    else:
        changed = trade(case, quote=False, entry_ready=trigger != "trade_unready",
                        connected=trigger != "trade_disconnected")
    assert changed
    assert order["status"] == "CANCELLED" and order["noise_attempted_at"] is None
    trade(case, seconds=2)
    assert not case.p.s["fills"] and case.p.s["daily_entries"] == 0
    validate_noise_state(case.p, case.context)


def test_held_position_cannot_advance_context_or_invent_next_day_basis():
    case = make_case()
    buy(case)
    payload, _, clock = context_payload(day="2026-08-04")
    next_context = NoiseAreaContext(payload, as_of=clock["as_of"])
    before = deepcopy(case.p.s)
    with pytest.raises(NoiseAreaError, match="UNFINISHED_SESSION"):
        case.c.advance_session(next_context)
    assert case.p.s == before and case.c.context is case.context
    validate_noise_state(case.p, case.context)
