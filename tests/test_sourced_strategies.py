"""Research replay invariants: causal inputs, executable timing and accounting."""
from copy import deepcopy
from datetime import timedelta

import pytest

from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp
from backend.app.market import calendar
from backend.app.sourced_strategies import entry, prepare, read_intraday, replay, sessions


def config(capital=10000):
    return Settings(_env_file=None, initial_capital=capital, data_source="demo")


def session_bars(day, interval=5, price=100., opening=None, volume=100000.):
    cal = calendar()
    start, end = cal.session_open(day).to_pydatetime(), cal.session_close(day).to_pydatetime()
    bars = []
    while start < end:
        finish = min(start + timedelta(minutes=interval), end)
        o = opening if not bars and opening is not None else price
        bars.append(Bar("SOXL", iso(finish), o, max(o, price), min(o, price), price, volume))
        start = finish
    return bars


def daily_bar(day, opening=100., high=101., low=99., close=100.):
    return dict(date=day, open=opening, high=high, low=low, close=close)


def yahoo_raw(day, interval=60, null_at=None):
    bars = session_bars(day, interval)
    start = calendar().session_open(day).to_pydatetime()
    starts = [start, *[timestamp(b.time) for b in bars[:-1]]]
    # Yahoo can include an extra point exactly at close; it is not a tradable bar.
    starts.append(timestamp(bars[-1].time))
    values = {k: [getattr(b, k) for b in bars] + [getattr(bars[-1], k)]
              for k in ("open", "high", "low", "close", "volume")}
    if null_at is not None:
        for vals in values.values():
            vals[null_at] = None
    return {"chart": {"result": [{"meta": {"symbol": "SOXL"},
            "timestamp": [int(t.timestamp()) for t in starts],
            "indicators": {"quote": [values]}}]}}


@pytest.mark.parametrize("day,expected", [("2026-08-03", 7), ("2025-11-28", 4)])
def test_hourly_last_half_hour_and_early_close_are_real_intervals(day, expected):
    bars = read_intraday(yahoo_raw(day), "SOXL", 60)
    assert len(bars) == expected  # Exact-close marker has been removed.
    good, excluded = sessions(bars, 60)
    assert [d for d, _ in good] == [day] and excluded == []
    rows, _ = prepare(good, [], {}, 60)
    assert rows[-1]["duration"] == 30
    assert sum(r["duration"] for r in rows) == (390 if expected == 7 else 210)
    assert rows[-1]["bar"].time == iso(calendar().session_close(day).to_pydatetime())


def test_null_or_duplicate_bar_excludes_whole_session():
    bars = read_intraday(yahoo_raw("2026-08-03", null_at=2), "SOXL", 60)
    good, excluded = sessions(bars, 60)
    assert not good and excluded == ["2026-08-03"]
    complete = session_bars("2026-08-04", 60)
    assert sessions(complete + [complete[0]], 60) == ([], ["2026-08-04"])
    assert sessions([], 60) == ([], [])
    with pytest.raises(ValueError, match="INVALID_INTERVAL"):
        sessions([], 0)


def test_noise_band_requires_fourteen_completed_same_time_sessions_and_is_causal():
    dates = [str(d.date()) for d in calendar().sessions_in_range("2026-06-01", "2026-06-30")][:16]
    days = [(d, session_bars(d, price=101., opening=100.)) for d in dates]
    daily = [daily_bar(str(d.date()), high=102., low=98.)
             for d in calendar().sessions_in_range("2026-04-01", "2026-06-30")]
    before, archive = prepare(days[:14], daily, {}, 5)
    assert all(r["upper"] is None for r in before)
    seeded, _ = prepare(days[14:], daily, {}, 5, seed=archive)
    full, _ = prepare(days, daily, {}, 5)
    assert seeded == full[14 * 78:]
    assert seeded[5]["upper"] == pytest.approx(101.)
    assert seeded[5]["klevel"] == pytest.approx(102.)
    assert len(archive) == 14  # Caller-owned seed was not extended.
    changed = deepcopy(days)
    old = changed[14][1][-1]
    changed[14][1][-1] = Bar(old.symbol, old.time, 100., 500., 100., 500., old.volume)
    changed_daily = [dict(d, high=999., close=999.) if d["date"] >= dates[14] else d for d in daily]
    other, _ = prepare(changed, changed_daily, {}, 5)
    assert other[:15 * 78 - 1] == full[:15 * 78 - 1]
    with pytest.raises(ValueError, match="FUTURE_SEED"):
        prepare(days[13:], daily, {}, 5, seed=archive)


def test_daily_noise_filter_uses_thirty_prior_days_only():
    prior = [str(d.date()) for d in calendar().sessions_in_range("2026-04-01", "2026-05-29")][-30:]
    daily = [daily_bar(d, opening=100., high=102., low=98., close=102.) for d in prior]
    day = "2026-06-01"
    daily.append(daily_bar(day, opening=100., high=900., low=1., close=100.))
    rows, _ = prepare([(day, session_bars(day, price=104., opening=100.))], daily, {}, 5)
    assert rows[0]["noise30"] == pytest.approx(.5)
    assert entry(rows[0], "noise_filtered")[0] == "BUY"
    daily.pop(0)
    cold, _ = prepare([(day, session_bars(day, price=104., opening=100.))], daily, {}, 5)
    assert entry(cold[0], "noise_filtered")[0] == "daily_noise_high"


@pytest.mark.parametrize("next_open,buys", [(120., 1), (160., 0)])
def test_opening_gap_resizes_actual_risk_and_never_forces_one_share(next_open, buys):
    bars = session_bars("2026-08-03", price=next_open)
    bars[0] = Bar("SOXL", bars[0].time, 100., 101., 99., 101., 100000.)
    rows, _ = prepare([("2026-08-03", bars)], [], {}, 5)
    result = replay(rows, config(), "opening_bias")
    assert result["buy_count"] == buys
    if buys:
        fill = result["fills"][0]
        assert fill["quantity"] == 2
        assert fill["planned_risk"] <= 10000 * .005
        assert fill["time"] == rows[0]["bar"].time
        assert fill["bar_end_time"] == rows[1]["bar"].time
        assert fill["decision_at"] == rows[0]["bar"].time
        assert all(f["time"] >= f["decision_at"] for f in result["fills"])


def test_no_new_position_can_enter_final_half_hour():
    day = "2026-08-03"
    bars = session_bars(day, 60)
    for i in (5, 6):
        bars[i] = Bar("SOXL", bars[i].time, 103., 103., 103., 103., 100000.)
    rows, _ = prepare([(day, bars)], [daily_bar("2026-07-31")], {}, 60)
    assert entry(rows[-2], "k_breakout")[0] == "last_entry_bar"
    assert replay(rows, config(), "k_breakout")["buy_count"] == 0


def test_cooldown_measures_time_from_execution_open_not_bar_close():
    day = "2026-08-03"
    bars = session_bars(day, 60, price=102., opening=100.)
    bars[1] = Bar("SOXL", bars[1].time, 102., 102., 100., 100., 100000.)
    bars[2] = Bar("SOXL", bars[2].time, 100., 102., 100., 102., 100000.)
    rows, _ = prepare([(day, bars)], [], {}, 60)
    for r in rows:
        r.update(upper=101., vwap=101.)
    result = replay(rows, config(), "noise_area")
    buys = [f for f in result["fills"] if f["side"] == "BUY"]
    sells = [f for f in result["fills"] if f["side"] == "SELL"]
    assert len(buys) == 2
    assert sells[0]["time"] == bars[1].time
    assert buys[1]["time"] == bars[2].time
    assert timestamp(buys[1]["decision_at"]) - timestamp(sells[0]["time"]) == timedelta(minutes=60)


def test_hold_split_and_dividends_reconcile_without_invented_split_profit():
    days = [("2025-11-19", session_bars("2025-11-19", 60, price=50.)),
            ("2025-11-20", session_bars("2025-11-20", 60, price=50.)),
            ("2025-11-21", session_bars("2025-11-21", 60, price=50.))]
    rows, _ = prepare(days, [], {"2025-11-20": .25, "2025-11-21": .5}, 60,
                      splits={"2025-11-20": 2.})
    result = replay(rows, config(), "hold", hold=True)
    bought = result["fills"][0]["quantity"]
    assert result["fills"][0]["price"] > 100.
    assert result["open_quantity"] == 2 * bought
    assert result["dividend_income"] == 2 * bought * (.25 + .5)
    assert result["net_pnl"] == pytest.approx(result["unrealized_pnl"] + result["dividend_income"])
    assert result["realized_pnl"] == 0
    assert result["curve"][6]["equity"] + 2 * bought * .25 == pytest.approx(result["curve"][7]["equity"])


def test_partial_end_of_day_sell_is_retried_across_days_until_flat():
    first, second = "2026-08-03", "2026-08-04"
    a = session_bars(first, 60, price=102., opening=100.)
    b = session_bars(second, 60, price=102.)
    a[-1] = Bar("SOXL", a[-1].time, 102., 102., 102., 102., 100.)
    b[0] = Bar("SOXL", b[0].time, 102., 102., 102., 102., 100.)
    daily = [daily_bar("2026-07-31"), daily_bar(first, high=103., low=99., close=102.)]
    rows, _ = prepare([(first, a), (second, b)], daily, {}, 60)
    result = replay(rows, config(), "k_breakout")
    buys = [f for f in result["fills"] if f["side"] == "BUY"]
    sells = [f for f in result["fills"] if f["side"] == "SELL"]
    assert len(buys) == 1 and len(sells) == 3
    assert [f["quantity"] for f in sells[:2]] == [1, 1]
    assert sells[-1]["reason"] == "liquidation_retry"
    assert buys[0]["time"] == a[0].time  # Second hourly bar opens when the first closes.
    assert buys[0]["bar_end_time"] == a[1].time
    assert sells[0]["time"] == a[-2].time  # Last bar is only 30 minutes long.
    assert sells[0]["bar_end_time"] == a[-1].time
    assert sells[1]["time"] == iso(calendar().session_open(second).to_pydatetime())
    assert sum(f["quantity"] for f in sells) == buys[0]["quantity"]
    assert result["overnight_incidents"] == [second]
    assert result["open_quantity"] == 0
    assert result["net_pnl"] == pytest.approx(result["realized_pnl"])


def test_missing_dividend_date_carries_credit_across_split_to_next_observed_day():
    days = [("2025-11-19", session_bars("2025-11-19", 60, price=50.)),
            ("2025-11-21", session_bars("2025-11-21", 60, price=50.))]
    dividends = {"2025-11-18": 7., "2025-11-20": .25, "2025-11-21": .5}
    rows, _ = prepare(days, [], dividends, 60, splits={"2025-11-20": 2.})
    assert rows[0]["dividend"] == 0  # No entitlement before the first observation.
    assert rows[7]["dividend"] == .75
    result = replay(rows, config(), "hold", hold=True)
    bought = result["fills"][0]["quantity"]
    assert result["dividend_income"] == 2 * bought * .75
    assert result["net_pnl"] == pytest.approx(result["unrealized_pnl"] + result["dividend_income"])
    assert result["curve"][6]["equity"] + result["dividend_income"] == pytest.approx(result["curve"][7]["equity"])
    # A separate replay can use its prior completed-session seed to preserve
    # the same event timing without counting the earlier, already observed event.
    _, seed = prepare(days[:1], [], dividends, 60, splits={"2025-11-20": 2.})
    seeded, _ = prepare(days[1:], [], dividends, 60, seed=seed, splits={"2025-11-20": 2.})
    assert seeded[0]["dividend"] == .75


def test_cash_empty_inputs_unknown_strategy_and_offline_only():
    result = replay([], config(), "cash")
    assert result["net_pnl"] == 0 and result["cash_time_pct"] == 100
    assert result["curve"] == [] and result["worst_day_pct"] == 0
    assert prepare([], [], {}, 5) == ([], [])
    with pytest.raises(ValueError, match="UNKNOWN_STRATEGY"):
        replay([], config(), "typo")
    with pytest.raises(ValueError, match="OFFLINE_ONLY"):
        replay([], config().model_copy(update={"data_source": "toss"}), "cash")
