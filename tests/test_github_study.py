from datetime import datetime, timedelta, timezone

import pytest

from backend.app.config import Settings
from backend.app.domain import Bar
from backend.app.github_study import entry_signal, exit_signal, indicators, replay


def data():
    warmup = [dict(date=f"2026-{1 + i // 28:02}-{1 + i % 28:02}", open=80+i*.4,
                   high=82+i*.4, low=78+i*.4, close=80+i*.4 + (1 if i % 2 else -1)) for i in range(100)]
    start = datetime(2026, 9, 14, 13, 31, tzinfo=timezone.utc)
    bars = [Bar("SOXL", (start + timedelta(minutes=i)).isoformat(), 120, 121, 119, 120, 100000) for i in range(8)]
    return warmup, [("2026-09-14", bars)]


def test_wilder_uptrend_and_true_range():
    xs = [dict(close=i+100, high=i+102, low=i+98) for i in range(60)]
    m = indicators(xs)
    assert m["rsi"] == 100
    assert m["fast"] == 149.5 and m["slow"] == 134.5
    assert m["atr_pct"] == pytest.approx(4 / 159 * 100)


def test_exit_priority_and_soft_volatility():
    m = dict(fast=90, slow=80, rsi=60, momentum_pct=2, atr_pct=14)
    assert entry_signal(m, 100, 100) == (True, .5)
    assert not entry_signal(m, 95, 100)[0]
    assert exit_signal(120, 100, 120, 100, m, False)[0] == "SELL"
    assert exit_signal(111, 100, 111, 100, m, False)[0] == "PARTIAL_SELL"


def test_no_same_bar_fill_no_future_daily_and_accounting():
    warmup, days = data()
    c = Settings(_env_file=None, initial_capital=739.12)
    full = replay(days, warmup, c)
    short = replay([(days[0][0], days[0][1][:4])], warmup, c)
    assert full["curve"][:4] == short["curve"]
    assert short["fills"] == [f for f in full["fills"] if f["time"] <= days[0][1][3].time]
    assert full["buy_count"] > 0
    assert all(f["time"] > f["decision_at"] for f in full["fills"])
    assert full["net_pnl"] == pytest.approx(full["realized_pnl"] + full["unrealized_pnl"])


def test_future_warmup_rejected_and_risk_matched_no_forced_share():
    warmup, days = data()
    c = Settings(_env_file=None, initial_capital=739.12)
    with pytest.raises(ValueError, match="WARMUP"):
        replay(days, warmup + [dict(warmup[-1], date=days[0][0])], c)
    r = replay(days, warmup, c, risk_match=True)
    assert r["fill_count"] == 0 and r["net_pnl"] == 0
    assert r["risk_blocked_minutes"] > 0


def test_one_share_partial_does_not_sell_whole_position():
    warmup, days = data()
    xs = days[0][1]
    last = xs[-1]
    xs[-2] = Bar("SOXL", xs[-2].time, 120, 133, 120, 133, 100000)
    xs[-1] = Bar("SOXL", last.time, 133, 133, 133, 133, 100000)
    r = replay(days, warmup, Settings(_env_file=None, initial_capital=739.12))
    assert r["partial_blocked_minutes"] > 0
    assert not any(f["reason"] == "partial_10pct" for f in r["fills"])
