from datetime import datetime, timedelta, timezone

import pytest

from backend.app.config import Settings
from backend.app.domain import Bar
from backend.app.long_horizon import (
    Hold,
    InfiniteV4,
    Ledger,
    Order,
    ValueRebalancing,
    cents,
    complete_days,
    simulate,
)


def config(**kwargs):
    return Settings(_env_file=None, initial_capital=10000, **kwargs)


def owned(symbol="TQQQ", cash=5000, qty=100, price=50):
    ledger = Ledger(config(), symbol)
    ledger.cash, ledger.quantity, ledger.basis = cash, qty, qty * price
    return ledger


def days(prices):
    out = []
    for i, price in enumerate(prices):
        t = datetime(2026, 9, 14, 13, 31, tzinfo=timezone.utc) + timedelta(days=i)
        out.append((t.date().isoformat(), [Bar("TQQQ", (t + timedelta(minutes=m)).isoformat(),
                    price, price, price, price, 1000000) for m in range(390)]))
    return out


def test_rounding_and_star_formulas_and_strict_reverse_boundary():
    assert cents(1.005) == 1.01
    for symbol, expected in (("TQQQ", 51.50), ("SOXL", 52.00)):
        s, ledger = InfiniteV4(20), owned(symbol)
        s.turn = 8
        orders = s.plan(ledger, [50] * 5, "2026-09-14")
        assert orders[0].limit == expected
        s.turn = 19
        s.plan(ledger, [50] * 5, "2026-09-14")
        assert s.mode == "NORMAL"
        s.turn = 19.01
        orders = s.plan(ledger, [50] * 5, "2026-09-14")
        assert s.mode == "REVERSE" and orders[0].kind == "MOC"
        assert len(orders) == 1


def test_reverse_cash_rule_uses_five_previous_closes_and_can_buy_above_turn_limit():
    s, ledger = InfiniteV4(40), owned(cash=1000, qty=80)
    s.mode, s.turn = "REVERSE", 39.5
    orders = s.plan(ledger, [999, 40, 42, 44, 46, 48], "2026-09-14")
    assert orders[0].limit == 44
    assert any(o.side == "BUY" for o in orders)
    ledger.cash = 100
    orders = s.plan(ledger, [50] * 5, "2026-09-15")
    assert len(orders) == 1 and orders[0].kind == "MOC" and orders[0].quantity == 4


def test_reverse_fraction_and_next_day_recovery():
    s, ledger = InfiniteV4(40), owned()
    s.mode = s.plan_mode = "REVERSE"
    s.turn = 39.5
    s.finish(ledger, [{"side": "SELL"}, {"side": "BUY"}], 40)
    assert s.turn == pytest.approx(39.5 * .95 + (40 - 39.5 * .95) / 4)
    assert s.mode == "REVERSE"
    s.finish(ledger, [], 43)
    assert s.mode == "NORMAL"


def test_integer_underfunding_does_not_invent_fractional_shares():
    result = simulate(days([100, 100, 100]), config().model_copy(update={"initial_capital": 739.12}), "TQQQ", InfiniteV4(40))
    assert result["fill_count"] == 0 and result["net_pnl"] == 0
    assert result["states"][-1]["block"]


def test_vr_pool_resets_once_per_calendar_fortnight_not_each_day():
    ledger, s = Ledger(config(), "TQQQ"), ValueRebalancing()
    s.plan(ledger, [50], "2026-09-01")
    ledger.cash, ledger.quantity, ledger.basis = 1000, 180, 9000
    s.finish(ledger, [], 50)
    assert s.remaining == 500
    s.remaining = 123
    s.plan(ledger, [50], "2026-09-14")
    s.finish(ledger, [], 50)
    assert s.remaining == 123 and s.cycle == 0
    s.plan(ledger, [50], "2026-09-15")
    assert s.remaining == 500 and s.value == 9100 and s.cycle == 1


def test_vr_can_lower_value_and_trades_only_to_band():
    ledger, s = owned(cash=100, qty=100, price=100), ValueRebalancing()
    s.plan(ledger, [100], "2026-09-01")
    s.value = 10000
    s.initializing = False
    orders = s.plan(ledger, [50], "2026-09-15")
    assert s.value < 10000
    assert orders[0].limit == pytest.approx(__import__("math").ceil(s.value * 1.15 / 100 * 100) / 100)
    assert sum(o.quantity * o.limit * 1.001 for o in orders if o.side == "BUY") <= 50


def test_overnight_gap_loss_reconciliation_and_prefix_invariance():
    xs = days([100, 100, 70, 80])
    result = simulate(xs, config(), "TQQQ", Hold())
    short = simulate(xs[:3], config(), "TQQQ", Hold())
    assert result["fills"] == short["fills"]
    assert result["states"][:3] == short["states"]
    assert result["net_pnl"] < 0 and result["open_quantity"] > 0
    assert result["max_drawdown_pct"] < -25
    assert result["net_pnl"] == pytest.approx(result["realized_pnl"] + result["unrealized_pnl"])
    assert result["liquidation_net_pnl"] < result["net_pnl"]
    assert all(f["planned_at"] < f["time"] for f in result["fills"])


def test_ledger_limit_no_borrowing_and_no_short_sale():
    ledger = Ledger(config(), "TQQQ")
    assert ledger.fill(Order("BUY", 100000, "LOC", 100, "test"), 100, "x", 1000000, "a") == 0
    ledger.fill(Order("BUY", 100000, "LOC", 101, "test"), 100, "x", 1000000, "a")
    assert ledger.cash >= 0 and ledger.quantity == 99
    ledger.fill(Order("SELL", 100000, "MOC", None, "test"), 90, "x", 1000000, "a")
    assert ledger.quantity == 0 and ledger.cash >= 0


def test_incomplete_or_duplicate_session_rejected():
    bars = days([50])[0][1]
    assert len(complete_days(bars, "TQQQ")) == 1
    for bad in (bars[:-1], bars + bars[:1]):
        with pytest.raises(ValueError, match="INCOMPLETE_REGULAR_SESSION"):
            complete_days(bad, "TQQQ")


def test_vr_synthetic_drawdown_and_rebound_execute_both_sides_with_pool_limit():
    result = simulate(days([100, 100, 80, 120]), config(), "TQQQ", ValueRebalancing())
    rebalances = [f for f in result["fills"] if f["reason"].startswith("VR")]
    assert {f["side"] for f in rebalances} == {"BUY", "SELL"}
    bought = sum(f["quantity"] * f["price"] + f["fees"] for f in rebalances if f["side"] == "BUY")
    assert bought <= result["states"][1]["cash"] * .5
    assert all(f["cash"] >= 0 for f in result["fills"])


def test_research_route_isolated_from_intraday_runner(monkeypatch):
    import backend.app.laoer_study as study
    import backend.app.main as main

    monkeypatch.setattr(study, "compare_laoer", lambda bars, c: {"offline": c.data_source, "count": len(bars)})
    monkeypatch.setattr(main, "run_backtest", lambda *a, **kw: pytest.fail("intraday path"))
    result = main.research_job({"analysis": "laoer_comparison"}, config().model_dump(), None)
    assert result["offline"] == "demo" and result["count"] > 0
