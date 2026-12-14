"""Actual PAPER execution costs must fit the account; no external clients or files."""

import pytest

from backend.app.config import Settings
from backend.app.domain import Bar
from backend.app.portfolio import PaperPortfolio


def portfolio(**overrides):
    config = dict(data_source="toss", initial_capital=739.12)
    config.update(overrides)
    return PaperPortfolio(Settings.model_construct(**config), observe_directional=False)


def trade(second=1, *, price=49.2, volume=10000):
    return Bar("SOXL", f"2026-09-23T14:00:{second:02d}+00:00",
               price, price, price, price, volume, "toss_tick")


def buy(p, quantity, price=49.2):
    return p.order("BUY", quantity, price, "2026-09-23T14:00:00+00:00", ["test"], mode="MARKET")


def test_actual_ask_resizes_entry_at_small_account_position_boundary():
    p = portfolio()
    order = buy(p, 3)
    p.execute_pending(trade(), bid=49.19, ask=49.4)
    assert order["filled"] == 2
    fill = p.s["fills"][0]
    assert fill["quantity"] * fill["price"] <= p.equity(49.2) * p.c.max_position_pct
    assert p.s["cash"] == pytest.approx(p.c.initial_capital - 2 * fill["price"] - fill["fees"])


def test_actual_ask_and_fees_cannot_overdraw_cash_or_projected_equity():
    p = portfolio(initial_capital=1000.0, max_position_pct=1.0, max_risk_per_trade=0.1)
    order = buy(p, 9, price=100)
    p.execute_pending(trade(price=100), bid=99.99, ask=250)
    assert 0 < order["filled"] <= 3 and p.s["cash"] >= 0
    fill = p.s["fills"][0]
    assert order["filled"] * fill["price"] <= p.equity(100) * p.c.max_position_pct
    spent = sum(f["quantity"] * f["price"] + f["fees"] for f in p.s["fills"])
    assert p.s["cash"] + spent == pytest.approx(1000)


def test_unaffordable_actual_share_cancels_without_changing_cash_or_position():
    p = portfolio(initial_capital=1000.0)
    order = buy(p, 1, price=100)
    p.execute_pending(trade(price=100), bid=99.99, ask=250)
    assert order["status"] == "CANCELLED" and order["filled"] == 0
    assert not p.s["fills"] and p.s["position"]["quantity"] == 0
    assert p.s["cash"] == 1000


def test_actual_price_rechecks_loss_budget_even_when_cash_and_position_limit_allow():
    p = portfolio(initial_capital=1000.0, max_position_pct=1.0, max_risk_per_trade=0.002)
    order = buy(p, 1, price=100)
    p.execute_pending(trade(price=100), bid=99.99, ask=250)
    assert order["status"] == "CANCELLED" and order["filled"] == 0
    assert p.s["cash"] == 1000 and not p.s["fills"]


def test_partial_entry_reserves_existing_position_and_retains_prior_accounting():
    p = portfolio()
    order = buy(p, 3)
    p.execute_pending(trade(volume=100), bid=49.19, ask=49.2)
    assert order["filled"] == 1
    first = dict(p.s["fills"][0])
    p.execute_pending(trade(2), bid=49.19, ask=49.4)
    assert order["filled"] == 2 and order["status"] == "PARTIALLY_FILLED"
    assert [f["quantity"] for f in p.s["fills"]] == [1, 1]
    cash = p.s["cash"]
    p.execute_pending(trade(3), bid=49.19, ask=49.4)
    assert order["status"] == "CANCELLED" and order["filled"] == 2
    assert p.s["fills"][0] == first and len(p.s["fills"]) == 2
    assert p.s["position"]["quantity"] == 2 and p.s["cash"] == cash
    assert p.s["daily_entries"] == 1
    assert p.s["position"]["entry_fees"] == pytest.approx(sum(f["fees"] for f in p.s["fills"]))
    spent = sum(f["quantity"] * f["price"] + f["fees"] for f in p.s["fills"])
    assert p.s["cash"] + spent == pytest.approx(739.12)


def test_sell_is_not_limited_by_entry_cash_or_loss_budget():
    p = portfolio(initial_capital=500.0)
    p.s["cash"] = 0.0
    p.s["position"].update(quantity=5, average_price=100.0,
                            entry_time="2026-09-23T13:59:00+00:00")
    order = p.order("SELL", 5, 100, "2026-09-23T14:00:00+00:00", ["test"], mode="MARKET")
    p.execute_pending(trade(price=100), bid=99.99, ask=100.01)
    assert order["status"] == "FILLED" and order["filled"] == 5
    assert p.s["position"]["quantity"] == 0
    fill = p.s["fills"][0]
    assert p.s["cash"] == pytest.approx(5 * fill["price"] - fill["fees"])
