from datetime import datetime, timedelta, timezone
from copy import deepcopy

import pytest

from backend.app.cash_first import (CANDIDATES, SYMBOLS, admission, prepare, rejection,
                                    select, simulate, validate_aligned)
from backend.app.config import Settings
from backend.app.domain import Bar


def c():
    return Settings(_env_file=None, initial_capital=739.12)


def rows():
    start = datetime(2026, 8, 3, 14, 30, tzinfo=timezone.utc)
    indicator = dict(price=100, fast=99, slow=98, slow_prior=97, atr=1,
                     efficiency=.6, prior_high=99, pullback=True)
    out = []
    for i in range(20):
        t = (start+timedelta(minutes=5*i)).isoformat()
        bar = Bar("SOXL", t, 100, 100, 100, 100, 100000)
        out.append(dict(bar=bar, day="2026-08-03", minute=60+i*5, total_minutes=390,
                        interval=5, m15={s:dict(indicator) for s in SYMBOLS},
                        m60={s:dict(indicator) for s in SYMBOLS}, daily_ok=True, day_move=0))
    return out


def test_no_trade_in_downtrend_or_chop():
    r = rows()[0]
    r["m60"]["SMH"]["slow"] = 105
    assert admission(r, CANDIDATES[0], .003)[0] == "hourly_trend"
    r = rows()[0]
    r["m15"]["SOXL"]["efficiency"] = .1
    assert admission(r, CANDIDATES[0], .003)[0] == "choppy"
    r = rows()[0]
    r["daily_ok"] = False
    assert admission(r, CANDIDATES[2], .003)[0] == "daily_trend"


def test_next_bar_execution_gap_loss_and_cooldown():
    xs = rows()
    xs[2]["bar"] = Bar("SOXL", xs[2]["bar"].time, 100, 100, 97, 97, 100000)
    xs[3]["bar"] = Bar("SOXL", xs[3]["bar"].time, 95, 100, 95, 100, 100000)
    result = simulate(xs, c(), CANDIDATES[0])
    assert result["fills"][0]["time"] == xs[1]["bar"].time
    assert result["fills"][1]["price"] < 95
    assert result["trades"][0]["net_pnl"] < -5  # No invented fill at stop price.
    assert result["fills"][0]["planned_risk"] <= 739.12*.005
    assert all(f["time"] > f["decision_at"] for f in result["fills"])
    assert result["blocks"].get("loss_guard", 0) > 0


def test_risk_size_does_not_force_one_share_and_no_future_fills():
    xs = rows()
    for r in xs:
        r["m15"]["SOXL"]["atr"] = 2  # $4 stop > $3.6956 account budget.
    assert simulate(xs, c(), CANDIDATES[0])["buy_count"] == 0
    xs = rows()
    a = simulate(xs[:8], c(), CANDIDATES[0])
    b = simulate(xs, c(), CANDIDATES[0])
    assert a["curve"] == b["curve"][:8]
    assert a["fills"] == [f for f in b["fills"] if f["time"] <= xs[7]["bar"].time]


def test_cash_is_valid_and_selection_rejects_cost_fragility():
    cash = simulate(rows(), c())
    assert cash["cash_time_pct"] == 100 and cash["net_pnl"] == 0 and not cash["fills"]
    good = dict(trade_count=6, net_pnl=10, profit_factor=1.5, max_drawdown_pct=-.5,
                pnl_without_best_day=3)
    assert select({"a":good}, {"a":dict(net_pnl=-1)}) == "cash"
    assert select({"a":good}, {"a":dict(net_pnl=2)}) == "a"
    assert rejection(dict(good, trade_count=1), {"net_pnl":2})


def test_complete_frames_only_and_prefix_invariance():
    seed = {n:{s:[dict(open=80+i, high=82+i, low=79+i, close=81+i, volume=1000)
                     for i in range(30)] for s in SYMBOLS} for n in (15,60)}
    bars = []
    for day in (3,4):
        start = datetime(2026, 8, day, 13, 30, tzinfo=timezone.utc)
        for i in range(78):
            for s in SYMBOLS:
                bars.append(Bar(s, (start+timedelta(minutes=(i+1)*5)).isoformat(),
                                111, 112, 110, 111, 10000))
    daily = {s:[] for s in SYMBOLS}
    first = prepare(bars[:78*3], 5, daily, seed=seed)
    all_rows = prepare(bars, 5, daily, seed=seed)
    assert first == all_rows[:78]
    assert first[0]["m15"] == first[1]["m15"]
    assert first[2]["m15"] != first[1]["m15"]
    assert first[10]["m60"] == first[0]["m60"]
    assert first[11]["m60"] != first[10]["m60"]
    assert len(seed[15]["SOXL"]) == 30  # Caller seed is never mutated.
    with pytest.raises(ValueError, match="INCOMPLETE"):
        validate_aligned(bars[1:], 5)


def test_cost_stress_reduces_identical_hold_returns():
    config = c()
    xs = rows()
    ordinary = simulate(xs, config, hold=True)
    costly = simulate(xs, config.model_copy(update={"buy_commission":.002,"slippage_bps":5}), hold=True)
    assert costly["net_pnl"] < ordinary["net_pnl"]


def test_profit_runs_until_trailing_stop_instead_of_fixed_take_profit():
    xs = rows()[:8]
    for i, price in enumerate((100,100,103,106,110,109,107,107)):
        old = xs[i]["bar"]
        xs[i]["bar"] = Bar("SOXL", old.time, price, price, price, price, 100000)
    r = simulate(xs, c(), CANDIDATES[0])
    assert len(r["trades"]) == 1
    assert r["trades"][0]["reason"] == "volatility_stop"
    assert r["trades"][0]["net_pnl"] > 6
    assert r["fills"][1]["time"] == xs[7]["bar"].time
