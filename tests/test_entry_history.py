"""Runtime entry completeness; synthetic fixtures and no brokerage network."""

from copy import deepcopy
from datetime import timedelta

import pytest

import backend.app.engine as engine_module
from backend.app.config import Settings
from backend.app.directional import symbol_features
from backend.app.domain import Bar, iso, timestamp
from backend.app.engine import TradingEngine
from backend.app.entry_history import (
    entry_history_block,
    evaluate_entry_history,
    required_inputs,
)
from backend.app.market import calendar
from backend.app.storage import Store
from backend.app.strategies import STRATEGIES, features

SYMBOLS = Settings(_env_file=None).symbols
START = timestamp("2026-08-03T13:30:00+00:00")
NOW = START + timedelta(minutes=50, seconds=2)


def history(count=50, day="2026-08-03"):
    start = calendar().session_open(day).to_pydatetime()
    return {symbol: [
        Bar(symbol, iso(start + timedelta(minutes=i)),
            100 + .03 * i, 100.01 + .03 * i, 99.99 + .03 * i, 100 + .03 * i,
            100000 if i == count else 1000, "toss_rest")
        for i in range(1, count + 1)
    ] for symbol in SYMBOLS}


def assess(rows, now=NOW):
    return evaluate_entry_history(rows, symbols=SYMBOLS, now=now, stale_seconds=30)


@pytest.mark.parametrize("symbol,index", [("SOXL", 9), ("QQQ", 39)])
def test_hole_older_than_strategy_short_window_still_blocks_entry(symbol, index):
    rows = history()
    del rows[symbol][index]
    assert features(rows)["context_complete"]
    assert STRATEGIES["multifactor"].generate_signal(rows).signal == "BUY"
    quality = assess(rows)
    assert quality["block"] == "ENTRY_HISTORY_INCOMPLETE"
    assert quality["symbols"][symbol]["missing_minutes"] == 1


def test_missing_opening_prefix_does_not_become_session_vwap_after_21_minutes():
    rows = {symbol: xs[29:] for symbol, xs in history().items()}
    assert features(rows)
    assert symbol_features(rows["SOXL"], rows["SOXL"][-1].time)
    assert assess(rows)["block"] == "ENTRY_HISTORY_INCOMPLETE"


def test_complete_prefix_restores_gate_without_artificial_100_minute_warmup():
    rows = history(21)
    now = START + timedelta(minutes=21, seconds=2)
    assert assess(rows, now)["status"] == "READY"
    incomplete = deepcopy(rows)
    del incomplete["SOXL"][0]
    assert assess(incomplete, now)["status"] == "BLOCKED"
    assert assess(rows, now)["status"] == "READY"
    assert rows["SOXL"][0].time == iso(START + timedelta(minutes=1))


@pytest.mark.parametrize("case", ["duplicate", "unordered", "future", "not_minute", "wrong_symbol"])
def test_malformed_ordering_and_not_yet_closed_bars_cannot_pass(case):
    rows = history()
    if case == "duplicate":
        rows["SOXL"].insert(10, rows["SOXL"][10])
    elif case == "unordered":
        rows["SOXL"][9], rows["SOXL"][10] = rows["SOXL"][10], rows["SOXL"][9]
    else:
        old = rows["SOXL"][-1]
        changes = {"future": {"time": iso(NOW + timedelta(minutes=1))},
                   "not_minute": {"time": iso(timestamp(old.time) + timedelta(seconds=1))},
                   "wrong_symbol": {"symbol": "QQQ"}}[case]
        rows["SOXL"][-1] = Bar(**{**old.dict(), **changes})
    assert assess(rows)["block"] == "ENTRY_HISTORY_INVALID"


def test_current_complete_prefix_expires_without_new_closed_bars():
    state = {"source": "toss", "entry_history": assess(history())}
    assert entry_history_block(state, NOW, 30) is None
    assert entry_history_block(state, NOW + timedelta(seconds=29), 30) == "ENTRY_HISTORY_STALE"
    assert entry_history_block(state, NOW + timedelta(days=1), 30) == "ENTRY_HISTORY_STALE"


def test_recovered_price_status_alone_does_not_repair_missing_history():
    rows = history()
    del rows["SOXL"][9]
    state = {"source": "toss", "entry_history": assess(rows),
             "price_validation": {"SOXL": {"status": "RECOVERED"}}}
    assert entry_history_block(state, NOW, 30) == "ENTRY_HISTORY_INCOMPLETE"


def test_quarantined_required_context_blocks_even_with_previous_complete_bar_prefix():
    state = {"source": "toss", "entry_history": assess(history()),
             "price_validation": {"QQQ": {"status": "QUARANTINED"}}}
    assert entry_history_block(state, NOW, 30) == "PRICE_JUMP_QUARANTINED"
    state["price_validation"]["QQQ"]["status"] = "RECOVERED"
    assert entry_history_block(state, NOW, 30) is None


def test_early_close_and_dst_use_exchange_session_minutes():
    rows = history(209, "2026-11-27")
    end = calendar().session_close("2026-11-27").to_pydatetime()
    quality = assess(rows, end - timedelta(seconds=58))
    assert quality["status"] == "READY" and quality["expected_minutes"] == 209
    assert timestamp(rows["SOXL"][0].time).hour == 14
    assert assess(rows, end)["status"] == "BLOCKED"


def test_900_retained_bars_can_include_the_entire_regular_session():
    rows = history(389)
    now = START + timedelta(minutes=389, seconds=2)
    assert assess(rows, now)["status"] == "READY"
    last200 = {symbol: xs[-200:] for symbol, xs in rows.items()}
    assert assess(last200, now)["block"] == "ENTRY_HISTORY_INCOMPLETE"


def test_required_inputs_follow_operational_strategy_contract():
    assert set(required_inputs("multifactor", ("SOXL",))) == set(SYMBOLS)
    assert required_inputs("directional", ("SOXL", "QQQ")) == ("SOXL", "QQQ")
    assert not required_inputs("unknown", SYMBOLS)


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: NOW)
    monkeypatch.setattr(engine_module, "TossClient", lambda config: None)
    result = TradingEngine(Settings(_env_file=None, data_source="toss"), Store("sqlite:///:memory:"))
    result.s.update(ws_status="CONNECTED", reconciled=True, day="2026-08-03", running=True, paused=False)
    result.s["broker_account"] = {"calendar": {"today": {
        "date": "2026-08-03", "regularMarket": {
            "startTime": iso(START), "endTime": iso(START + timedelta(minutes=390)),
        },
    }}}
    result.history = history()
    result.update_entry_history(NOW)
    result.s["last_tick"] = iso(NOW)
    result.ws_message({"topic": "orderbook:us:SOXL", "data": {
        "timestamp": iso(NOW), "bids": [{"price": 101.49, "volume": 10000}],
        "asks": [{"price": 101.51, "volume": 10000}],
    }})
    result.s["quotes"]["SOXL"].update(price=101.5, time=iso(NOW))
    return result


def test_runtime_entry_check_blocks_gap_without_changing_selected_strategy(engine):
    del engine.history["SOXL"][9]
    engine.update_entry_history(NOW)
    assert engine.p.risk.check(engine.s, 101.5, NOW, iso(NOW), True, 1) == "ENTRY_HISTORY_INCOMPLETE"
    engine.history = history()
    engine.update_entry_history(NOW)
    assert engine.p.risk.check(engine.s, 101.5, NOW, iso(NOW), True, 1) is None
    assert engine.s["strategy"] == "multifactor"


def test_new_history_gap_cancels_old_pending_entry_before_trade_can_fill(engine):
    order = engine.p.order("BUY", 1, 101.5, iso(NOW - timedelta(seconds=1)), ["test"])
    del engine.history["QQQ"][39]
    engine.update_entry_history(NOW)
    engine.ws_message({"topic": "trade:us:SOXL", "data": {
        "price": 101.5, "volume": 10000, "timestamp": iso(NOW),
    }})
    assert order["status"] == "CANCELLED"
    assert not engine.s["fills"] and engine.s["position"]["quantity"] == 0


def test_incomplete_entry_history_cannot_block_protective_exit(engine):
    del engine.history["SOXL"][9]
    engine.update_entry_history(NOW)
    engine.s["cash"] = 8980
    engine.s["position"].update(quantity=10, average_price=102, entry_time=iso(NOW - timedelta(minutes=1)))
    engine.s["paper_exit_intent"] = {"reason": "STOP_LOSS_ON_TRADE", "created": iso(NOW)}
    assert engine.paper_safety_sweep(NOW)
    assert engine.s["orders"][-1]["side"] == "SELL"
    assert engine.s["orders"][-1]["quantity"] == 10


def test_live_entry_gate_blocks_buy_but_not_protective_sell_market_gate(engine, monkeypatch):
    monkeypatch.setattr("backend.app.live.utcnow", lambda: NOW)
    del engine.history["SOXL"][9]
    engine.update_entry_history(NOW)
    assert engine.live.entry_gate() == "ENTRY_HISTORY_INCOMPLETE"
    assert engine.live.market_gate() is None


def test_demo_is_not_given_new_runtime_entry_requirements():
    assert entry_history_block({"source": "demo"}, NOW, 30) is None
