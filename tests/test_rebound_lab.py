import json
from copy import deepcopy
from datetime import timedelta

import pandas as pd
import pytest

from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp
from backend.app.execution import ExecutionModel
from backend.app.market import calendar
from backend.app.portfolio import PaperPortfolio
from backend.app.rebound_lab import BreakEvenExit, ReboundV1, read_daily
from backend.app.risk import RiskManager
from backend.app.strategies import STRATEGIES, Signal

T = timestamp("2026-08-24T14:00:00+00:00")


def config(**kw):
    return Settings(_env_file=None, stop_loss_pct=.03, take_profit_pct=.05, **kw)


def position():
    return dict(quantity=10, average_price=100., entry_fees=1., entry_time=iso(T))


def wait(t):
    return Signal("rebound_v1", "WAIT", 0, ["WAIT"], {}, t)


def bar(n=0, close=100, opening=None, volume=100000):
    opening = close if opening is None else opening
    return Bar("SOXL", iso(T + timedelta(minutes=n)), opening, max(opening, close),
               min(opening, close), close, volume, "synthetic")


def paper():
    p = PaperPortfolio(config(), observe_directional=False)
    p.s["cash"] -= 1001
    p.s["position"].update(position())
    return p


def step(p, b, rule):
    p.s["last_tick"] = b.time
    p.on_bar(b, {"SOXL": [b]}, signal_override=wait(b.time), research_exit=rule)


def daily_fixture():
    days = [str(d.date()) for d in calendar().sessions_in_range("2026-01-02", "2026-08-21")]
    prices = [100.] * (len(days) - 5) + [80., 70., 73., 78., 90.]
    return [{"day": d, "close": p} for d, p in zip(days, prices)]


def test_rule_not_registered_for_engine():
    assert "rebound_v1" not in STRATEGIES


def test_arm_survives_restart_and_exit_remains_latched():
    p, rule = position(), BreakEvenExit(False)
    assert rule.evaluate(p, 102.99, config()) is None
    assert not p["research_exit"]["armed"]
    assert rule.evaluate(p, 103, config()) is None
    p = json.loads(json.dumps(p))
    assert p["research_exit"]["stop"] == 100
    assert rule.evaluate(p, 100, config()) == "ENTRY_BREAK_EVEN_ON_CLOSE"
    p["quantity"] = 4
    assert rule.evaluate(p, 104, config()) == "ENTRY_BREAK_EVEN_ON_CLOSE"
    p["quantity"] = 0
    assert rule.evaluate(p, 104, config()) is None
    assert "research_exit" not in p


def test_cost_break_even_models_cost_once():
    c, p = config(), position()
    rule = BreakEvenExit(True)
    rule.evaluate(p, 103, c)
    stop = p["research_exit"]["stop"]
    assert 100 < stop < 101
    fill = ExecutionModel(c).fill("SELL", 10, stop, 100000)
    net = (fill.price - 100) * 10 - p["entry_fees"] - fill.fees
    assert abs(net) < .00001
    fill_at_entry = ExecutionModel(c).fill("SELL", 10, 100, 100000)
    assert (fill_at_entry.price - 100) * 10 - 1 - fill_at_entry.fees < 0


def test_both_price_boundaries_and_no_same_bar_fill():
    for close, expected in [(97, "STOP_LOSS_ON_CLOSE"), (105, "TAKE_PROFIT_ON_CLOSE")]:
        p = paper()
        step(p, bar(close=close), BreakEvenExit())
        assert not p.s["fills"]
        assert p.s["orders"][-1]["reason"] == [expected]
        step(p, bar(1, close=95), BreakEvenExit())
        assert p.s["fills"][0]["side"] == "SELL"
        assert p.s["fills"][0]["price"] < 95  # gap may exceed intended stop


def test_intrabar_high_does_not_arm_close_only_exit():
    p = paper()
    b = Bar("SOXL", iso(T), 100, 106, 96, 101, 100000, "synthetic")
    step(p, b, BreakEvenExit())
    assert not p.s["position"]["research_exit"]["armed"]
    assert not p.s["orders"]


def test_arm_cancels_remaining_market_buy():
    p = paper()
    o = p.order("BUY", 10, 100, iso(T), ["ENTRY"])
    step(p, bar(close=103, volume=0), BreakEvenExit())
    assert o["status"] == "CANCELLED"
    assert p.s["position"]["quantity"] == 10


def test_partial_exit_is_reissued_after_expiry_even_if_price_recovers():
    p, rule = paper(), BreakEvenExit(False)
    step(p, bar(close=103), rule)
    step(p, bar(1, close=100), rule)
    step(p, bar(2, close=104, volume=100), rule)
    assert p.s["position"]["quantity"] == 9
    step(p, bar(4, close=104, volume=0), rule)
    assert p.s["orders"][-1]["side"] == "SELL"
    assert p.s["orders"][-1]["quantity"] == 9
    assert p.s["orders"][-1]["reason"] == ["ENTRY_BREAK_EVEN_ON_CLOSE"]
    step(p, bar(5, close=104), rule)
    assert not p.s["position"]["quantity"]


def test_partial_entry_does_not_lower_stop_and_new_entry_resets_it():
    p, r = position(), BreakEvenExit(False)
    r.evaluate(p, 103, config())
    p["average_price"] = 99
    r.evaluate(p, 102, config())
    assert p["research_exit"]["stop"] == 100
    p["entry_time"] = iso(T + timedelta(days=1))
    r.evaluate(p, 99, config())
    assert p["research_exit"]["stop"] == pytest.approx(99 * .97)
    assert not p["research_exit"]["armed"]


def test_daily_matches_independent_pandas_and_excludes_current_future():
    daily = daily_fixture()
    s = ReboundV1("SOXL", daily)
    gate = s.daily_gate("2026-08-24")
    xs = pd.Series([x["close"] for x in daily])
    macd = xs.ewm(span=5, adjust=False).mean() - xs.ewm(span=20, adjust=False).mean()
    signal = macd.ewm(span=5, adjust=False).mean()
    assert gate["ready"]
    assert gate["cross"] == bool(macd.iloc[-1] > signal.iloc[-1] and macd.iloc[-2] <= signal.iloc[-2])
    assert gate["prior10_min_disparity"] == pytest.approx((xs / xs.rolling(15).mean() * 100).iloc[-11:-1].min())
    future = daily + [{"day": "2026-08-24", "close": 1}, {"day": "2026-08-25", "close": 1000}]
    assert ReboundV1("SOXL", future).daily_gate("2026-08-24") == gate


@pytest.mark.parametrize("missing", [-1, -20])
def test_missing_daily_blocks_entry(missing):
    rows = daily_fixture()
    del rows[missing]
    assert not ReboundV1("SOXL", rows).daily_gate("2026-08-24")["ready"]


def test_new_stop_reduces_quantity_at_same_risk_budget():
    old = Settings(_env_file=None)
    assert RiskManager(config()).quantity(10000, 10000, 100, 0) < RiskManager(old).quantity(10000, 10000, 100, 0)


def test_live_and_default_observer_cannot_use_custom_exit():
    for c, observe in [(Settings(_env_file=None, data_source="toss"), False), (config(), True)]:
        p = PaperPortfolio(c, observe_directional=observe)
        with pytest.raises(ValueError, match="OFFLINE_RESEARCH_ONLY"):
            step(p, bar(), BreakEvenExit())
    with pytest.raises(ValueError, match="RISK_MUST_MATCH"):
        BreakEvenExit().evaluate(position(), 100, Settings(_env_file=None))


def test_default_portfolio_behavior_unchanged_without_custom_rule():
    a = paper()
    b = PaperPortfolio(config(), state=deepcopy(a.s), observe_directional=False)
    signal = wait(iso(T))
    a.on_bar(bar(close=97), {}, signal_override=signal)
    b.on_bar(bar(close=97), {}, signal_override=signal, research_exit=None)
    assert a.s["orders"][-1]["reason"] == b.s["orders"][-1]["reason"] == ["STOP_LOSS_ON_CLOSE"]


def test_daily_parser_rejects_wrong_symbol_and_duplicate_day():
    raw = {"chart": {"result": [{"meta": {"symbol": "SOXL"},
           "timestamp": [T.timestamp(), T.timestamp()],
           "indicators": {"quote": [{"close": [100., 101.]}]}}]}}
    with pytest.raises(ValueError, match="SYMBOL_MISMATCH"):
        read_daily(raw, "TQQQ")
    with pytest.raises(ValueError, match="DUPLICATE"):
        read_daily(raw, "SOXL")


def test_confirmed_rebound_buys_but_missing_context_and_future_day_do_not():
    history = {}
    for symbol in ("SOXL", "QQQ", "SMH", "NVDA", "AMD", "AVGO"):
        history[symbol] = []
        for i in range(31):
            price = 100 + .12 * i + (.08 if i % 2 else 0)
            history[symbol].append(Bar(symbol, iso(T + timedelta(minutes=i)), price, price, price,
                                       price, 2000 if i == 30 else 1000))
    strategy = ReboundV1("SOXL", daily_fixture())
    signal = strategy.generate_signal(history)
    assert signal.signal == "BUY"
    assert signal.indicators["daily"]["asof"] == "2026-08-21"
    assert strategy.generate_signal(history, holding=True).signal == "WAIT"
    assert strategy.generate_signal({**history, "QQQ": []}).signal == "WAIT"
    # Remove the last completed daily recovery; an equivalent current-day close is ineligible.
    future_daily = daily_fixture()[:-1] + [{"day": "2026-08-24", "close": 90}]
    assert ReboundV1("SOXL", future_daily).generate_signal(history).signal == "WAIT"


def test_new_exit_keeps_session_close_and_daily_loss_protection():
    p = paper()
    end = Bar("SOXL", "2026-08-24T19:55:00+00:00", 100, 100, 100, 100, 100000)
    step(p, end, BreakEvenExit())
    assert p.s["orders"][-1]["reason"] == ["SESSION_END_EXIT"]
    p = paper()
    p.roll_day(T, 100)
    p.s["day_start_equity"] = 20000
    step(p, bar(), BreakEvenExit())
    assert p.s["orders"][-1]["reason"] == ["MAX_DAILY_LOSS_EXIT"]
