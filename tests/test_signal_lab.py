from copy import deepcopy
from datetime import datetime,timedelta,timezone

import pytest

from backend.app.cash_first import CANDIDATES, SYMBOLS, simulate
from backend.app.config import Settings
from backend.app.domain import Bar
from backend.app.signal_lab import accepted,flags,label_event,profile_admission,select,signal_events,summary


def fixture():
    start = datetime(2026,8,3,14,30,tzinfo=timezone.utc)
    a = dict(price=100,fast=99,slow=98,slow_prior=97,atr=1,efficiency=.6,prior_high=99,pullback=True)
    return [dict(bar=Bar("SOXL",(start+timedelta(minutes=5*i)).isoformat(),100,101,99,100,100000),
                 day="2026-08-03",minute=60+5*i,total_minutes=390,interval=5,
                 m15={s:dict(a) for s in SYMBOLS},m60={s:dict(a) for s in SYMBOLS},
                 daily_ok=True,day_move=0) for i in range(22)]


def config(): return Settings(_env_file=None,initial_capital=739.12)


def test_outcomes_use_next_open_and_exact_horizon():
    rows = fixture()
    e = signal_events(rows,config())[0]
    b = rows[2]["bar"]
    rows[2]["bar"] = Bar("SOXL",b.time,102,103,101,102,100000)
    result = label_event(e,rows,config())
    x = result["outcomes"]["5"]
    assert x["entry_price"] == pytest.approx(100.04)
    assert x["exit_price"] == pytest.approx(101.9592)
    assert x["entry_bar_end"] == rows[1]["bar"].time
    assert x["exit_bar_end"] == rows[2]["bar"].time
    assert x["net_pct"] < x["price_return_pct"]


def test_same_bar_barriers_are_ambiguous_not_a_win():
    rows = fixture()
    b = rows[1]["bar"]
    rows[1]["bar"] = Bar("SOXL",b.time,100,110,90,100,100000)
    result = label_event(signal_events(rows,config())[0],rows,config())
    assert result["outcomes"]["5"]["first_barrier"] == "ambiguous"
    s = summary([result],5)
    assert s["stop_first_lower_pct"] == 0 and s["stop_first_upper_pct"] == 100
    assert s["mean_mfe_pct"] > 9 and s["mean_mae_pct"] < -9


def test_signals_are_causal_and_thinned_before_filtering():
    rows = fixture()
    before = signal_events(rows[:10],config())
    after = signal_events(rows,config())
    assert before == [e for e in after if e["index"] < 10]
    assert [e["index"] for e in after if e["pattern"]=="breakout"] == [0,6,12,18]
    assert label_event(after[-1],rows,config()) is None  # No shortened future window.


def test_one_filter_ablation_does_not_turn_off_other_filters():
    row = fixture()[0]
    row["m60"]["SMH"]["fast"] = 101
    event = dict(flags=flags(row,config()))
    assert not accepted(event,"full")
    assert accepted(event,"without_trend60")
    assert not accepted(event,"without_chop")
    row["day_move"] = -.05
    event["flags"] = flags(row,config())
    assert not accepted(event,"without_trend60")


def test_empty_selection_is_cash_and_fixed_signal_repricing():
    assert select([],[])["action"] == "cash"
    rows = fixture()
    e = signal_events(rows,config())[0]
    ordinary = label_event(e,rows,config())
    expensive = label_event(e,rows,config().model_copy(update={"buy_commission":.002,"sell_commission":.002}))
    assert ordinary["flags"] == expensive["flags"]
    assert expensive["outcomes"]["15"]["net_pct"] < ordinary["outcomes"]["15"]["net_pct"]


def test_time_exit_adapter_uses_no_forward_labels():
    rows = fixture()
    c = config()
    result = simulate(rows,c,CANDIDATES[0],admission_fn=profile_admission("full",c),max_hold_minutes=15)
    assert result["fills"][0]["time"] == rows[1]["bar"].time
    assert result["fills"][1]["time"] == rows[4]["bar"].time
    assert result["trades"][0]["reason"] == "time_exit"
    blocked = simulate(rows,c,CANDIDATES[0],admission_fn=profile_admission("full",c,set()),max_hold_minutes=15)
    assert not blocked["fills"]


def test_bootstrap_clusters_by_day_and_best_day_exclusion():
    rows = fixture()
    event = label_event(signal_events(rows,config())[0],rows,config())
    xs = []
    for day,value in (("2026-08-03",10),("2026-08-04",-1),("2026-08-05",-1)):
        for _ in range(2):
            e = deepcopy(event)
            e["day"] = day
            e["outcomes"]["15"]["net_pct"] = value
            xs.append(e)
    s = summary(xs,bootstrap=True)
    assert s["days"] == 3 and s["n"] == 6
    assert s["mean_without_best_day_pct"] == -1
    assert s["ci_low_pct"] < 0
