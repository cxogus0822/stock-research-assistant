"""Adverse intrabar exit sensitivity, separate from the original close replay."""
from copy import deepcopy
from datetime import timedelta

import pytest

from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp
from backend.app.execution import ExecutionModel
from backend.app.market import calendar
from backend.app.sourced_strategies import prepare, replay


def settings():
    return Settings(_env_file=None, initial_capital=10000, data_source="demo")


def bars(day="2026-08-03"):
    start = calendar().session_open(day).to_pydatetime()
    result = [Bar("SOXL", iso(start + timedelta(minutes=5 * (i + 1))),
                  101., 101., 100., 101., 100000.) for i in range(78)]
    result[0] = Bar("SOXL", result[0].time, 100., 101., 99., 101., 100000.)
    return result


def replace(xs, i, *, opening=101., high=101., low=100., close=101., volume=100000.):
    xs[i] = Bar("SOXL", xs[i].time, opening, high, low, close, volume)


def rows_for(xs, day="2026-08-03"):
    return prepare([(day, xs)], [], {}, 5)[0]


def fills_for(result, side):
    return [f for f in result["fills"] if f["side"] == side]


def test_default_close_mode_keeps_original_results_and_ignores_recovered_low():
    xs = bars()
    replace(xs, 1, low=98.)
    rows = rows_for(xs)
    default = replay(rows, settings(), "opening_bias")
    explicit = replay(rows, settings(), "opening_bias", exit_mode="close")
    touched = replay(rows, settings(), "opening_bias", exit_mode="intrabar")
    assert default == explicit
    assert fills_for(default, "SELL")[0]["reason"] == "session_exit"
    stopped = fills_for(touched, "SELL")[0]
    assert stopped["reason"] == "initial_risk_stop"
    assert stopped["reference_price"] == 99.
    assert stopped["bar_end_time"] == xs[1].time  # Same bar as entry.
    assert stopped["time"] == xs[1].time
    assert stopped["time_precision"] == "bar_end_proxy"
    assert touched["net_pnl"] < default["net_pnl"]


def test_gap_through_stop_uses_open_reference_and_actual_open_timestamp():
    xs = bars()
    replace(xs, 2, opening=95., high=97., low=94., close=96.)
    result = replay(rows_for(xs), settings(), "opening_bias", exit_mode="intrabar")
    sell = fills_for(result, "SELL")[0]
    expected = ExecutionModel(settings()).fill("SELL", sell["quantity"], 95., xs[2].volume)
    assert sell["execution_kind"] == "gap_stop"
    assert sell["reference_price"] == 95.
    assert sell["price"] == expected.price < 95.
    assert sell["time"] == xs[1].time
    assert sell["time_precision"] == "bar_open"
    assert sell["trigger_window_start"] == sell["trigger_window_end"]


def test_ambiguous_high_and_low_in_entry_bar_choose_stop_before_target():
    xs = bars()
    replace(xs, 1, high=140., low=98., close=120.)
    result = replay(rows_for(xs), settings(), "opening_bias", exit_mode="intrabar")
    sell = fills_for(result, "SELL")[0]
    assert sell["execution_kind"] == "intrabar_stop"
    assert sell["reference_price"] == 99.
    assert result["net_pnl"] < 0


def test_target_touch_uses_actual_entry_risk_and_adverse_costs_not_limit_guarantee():
    xs = bars()
    replace(xs, 1, high=140., low=100., close=120.)
    result = replay(rows_for(xs), settings(), "opening_bias", exit_mode="intrabar")
    buy, sell = fills_for(result, "BUY")[0], fills_for(result, "SELL")[0]
    target = buy["price"] + 10 * (buy["price"] - 99.)
    expected = ExecutionModel(settings()).fill("SELL", sell["quantity"], target, xs[1].volume)
    assert sell["execution_kind"] == "intrabar_target"
    assert sell["reference_price"] == pytest.approx(target)
    assert sell["price"] == pytest.approx(expected.price)
    assert sell["price"] < target  # Documented market-on-touch cost sensitivity.
    assert sell["time_precision"] == "bar_end_proxy"
    assert result["net_pnl"] == pytest.approx(result["realized_pnl"])


def test_known_open_above_target_precedes_later_ambiguous_low():
    xs = bars()
    replace(xs, 2, opening=130., high=140., low=95., close=100.)
    result = replay(rows_for(xs), settings(), "opening_bias", exit_mode="intrabar")
    buy, sell = fills_for(result, "BUY")[0], fills_for(result, "SELL")[0]
    target = buy["price"] + 10 * (buy["price"] - 99.)
    assert sell["execution_kind"] == "gap_target"
    assert sell["time_precision"] == "bar_open"
    assert sell["time"] == xs[1].time
    assert sell["reference_price"] == pytest.approx(target)  # No gap windfall.


@pytest.mark.parametrize("volume,entry_qty,touch_qty", [(2000., 19, 1), (1000., 10, 0)])
def test_entry_and_stop_share_volume_budget_and_residual_retries(volume, entry_qty, touch_qty):
    xs = bars()
    replace(xs, 1, low=98., volume=volume)
    replace(xs, 2, opening=90., high=92., low=89., close=91.)
    result = replay(rows_for(xs), settings(), "opening_bias", exit_mode="intrabar")
    buy = fills_for(result, "BUY")[0]
    sells = fills_for(result, "SELL")
    assert buy["quantity"] == entry_qty
    same_bar = [f for f in result["fills"] if f["bar_end_time"] == xs[1].time]
    assert sum(f["quantity"] for f in same_bar) == int(volume * settings().participation_rate)
    assert sum(f["quantity"] for f in same_bar if f["side"] == "SELL") == touch_qty
    assert sells[-1]["execution_kind"] == "next_bar_open"
    assert sells[-1]["reference_price"] == 90.
    assert sells[-1]["time"] == xs[1].time
    assert sum(f["quantity"] for f in sells) == buy["quantity"]
    assert all(f["reason"] == "initial_risk_stop" for f in sells)
    assert result["open_quantity"] == 0
    assert result["net_pnl"] == pytest.approx(result["realized_pnl"])
    assert result["fees"] == pytest.approx(sum(f["fees"] for f in result["fills"]))


def test_zero_remaining_capacity_does_not_invent_final_liquidation():
    xs = bars()
    replace(xs, 1, low=98., volume=1000.)
    result = replay(rows_for(xs)[:2], settings(), "opening_bias", exit_mode="intrabar")
    assert len(result["fills"]) == 1
    assert result["open_quantity"] == 10
    assert result["final_liquidation_pending"]
    assert result["net_pnl"] == pytest.approx(result["unrealized_pnl"])
    assert result["realized_pnl"] == 0


def test_zero_volume_touch_persists_sell_after_price_recovers():
    xs = bars()
    replace(xs, 2, low=98., volume=0.)
    replace(xs, 3, opening=103., high=104., low=102., close=103.)
    result = replay(rows_for(xs), settings(), "opening_bias", exit_mode="intrabar")
    sells = fills_for(result, "SELL")
    assert len(sells) == 1
    assert sells[0]["time"] == xs[2].time
    assert sells[0]["reference_price"] == 103.
    assert sells[0]["reason"] == "initial_risk_stop"


def test_failed_end_of_day_liquidation_survives_into_next_session():
    first_day, second_day = "2026-08-03", "2026-08-04"
    first, second = bars(first_day), bars(second_day)
    replace(first, 77, volume=100.)  # One-share final-bar capacity.
    replace(second, 0, volume=100.)
    rows = prepare([(first_day, first), (second_day, second)], [], {}, 5)[0]
    result = replay(rows, settings(), "opening_bias", exit_mode="intrabar")
    buys, sells = fills_for(result, "BUY"), fills_for(result, "SELL")
    assert len(buys) == 1
    assert [f["quantity"] for f in sells[:2]] == [1, 1]
    assert sells[0]["reason"] == "session_exit"
    assert sells[-1]["reason"] == "liquidation_retry"
    assert result["overnight_incidents"] == [second_day]
    assert sum(f["quantity"] for f in sells) == buys[0]["quantity"]
    assert not result["final_liquidation_pending"]
    assert result["net_pnl"] == pytest.approx(result["realized_pnl"])


def test_later_bars_cannot_change_an_already_executed_intrabar_stop():
    xs = bars()
    replace(xs, 1, low=98.)
    first = replay(rows_for(xs), settings(), "opening_bias", exit_mode="intrabar")
    changed = deepcopy(xs)
    for i in range(2, len(changed)):
        replace(changed, i, opening=500., high=600., low=400., close=500.)
    second = replay(rows_for(changed), settings(), "opening_bias", exit_mode="intrabar")
    assert first["fills"] == second["fills"]
    assert first["trades"] == second["trades"]
    assert first["net_pnl"] == second["net_pnl"]


def test_intrabar_stop_cannot_be_assigned_false_exact_minute():
    xs = bars()
    replace(xs, 1, low=98.)
    result = replay(rows_for(xs), settings(), "opening_bias", exit_mode="intrabar")
    sell = fills_for(result, "SELL")[0]
    assert timestamp(sell["trigger_window_end"]) - timestamp(sell["trigger_window_start"]) == timedelta(minutes=5)
    assert sell["time"] == sell["trigger_window_end"]
    assert result["cash_time_is_lower_bound"]
    assert result["cash_time_pct"] == pytest.approx(100 * (1 - 5 / 390))


def test_unknown_exit_mode_fails_before_empty_data_can_hide_it():
    with pytest.raises(ValueError, match="UNKNOWN_EXIT_MODE"):
        replay([], settings(), "cash", exit_mode="typo")


def test_intrabar_hold_does_not_apply_strategy_stop_or_target():
    xs = bars()
    replace(xs, 2, opening=80., high=140., low=50., close=80.)
    rows = rows_for(xs)
    close = replay(rows, settings(), "hold", hold=True)
    intrabar = replay(rows, settings(), "hold", hold=True, exit_mode="intrabar")
    assert intrabar["net_pnl"] == close["net_pnl"]
    assert intrabar["open_quantity"] == close["open_quantity"]
    assert not intrabar["final_liquidation_pending"]
    assert not fills_for(intrabar, "SELL")
