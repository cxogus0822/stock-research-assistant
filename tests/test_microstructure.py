from datetime import timedelta

import pytest

from backend.app.config import Settings
from backend.app.directional import DirectionalModel, symbol_features
from backend.app.domain import Bar, iso, timestamp
from backend.app.engine import TradingEngine
from backend.app.execution import ExecutionPolicy
from backend.app.live import LiveLimits
from backend.app.microstructure import Microstructure
from backend.app.orders import transition
from backend.app.portfolio import PaperPortfolio
from backend.app.replay import compare_execution, replay_events
from backend.app.risk import projected_exposure

T = timestamp("2026-08-03T14:00:00+00:00")


def quote(t=T, n=1):
    return {
        "timestamp": iso(t),
        "bids": [{"price": 100 - i * 0.01, "volume": 300} for i in range(n)],
        "asks": [{"price": 100.02 + i * 0.01, "volume": 100} for i in range(n)],
    }


def history(config, growth=0.002, count=24):
    out = {s: [] for s in config.symbols}
    for i in range(count):
        for s in out:
            px = 100 * (1 + growth) ** i
            out[s].append(
                Bar(s, iso(T + timedelta(minutes=i)), px, px + 0.02, px - 0.02, px, 10000, "synthetic")
            )
    return out


def test_observed_depth_never_invented(config):
    m = Microstructure(config)
    assert m.on_quote(quote(), T)
    s = m.snapshot(T)
    assert s["book_imbalance"] == 0.5
    assert s["spread_bps"] == pytest.approx(0.02 / 100.01 * 10000)
    assert s["depth"]["1"]["available"]
    assert not s["depth"]["3"]["available"]
    assert s["depth"]["3"]["bid"] is None
    assert m.on_quote(quote(n=5), T)
    assert m.snapshot(T)["depth"]["5"]["imbalance"] == 0.5


@pytest.mark.parametrize("kind", ["crossed", "nan", "negative", "missing_time", "stale", "future"])
def test_invalid_quote(config, kind):
    m = Microstructure(config)
    q = quote()
    if kind == "crossed":
        q["asks"][0]["price"] = 99
    if kind == "nan":
        q["bids"][0]["volume"] = float("nan")
    if kind == "negative":
        q["bids"][0]["volume"] = -1
    if kind == "missing_time":
        q["timestamp"] = None
    if kind == "stale":
        q["timestamp"] = iso(T - timedelta(seconds=60))
    if kind == "future":
        q["timestamp"] = iso(T + timedelta(seconds=10))
    assert not m.on_quote(q, T)
    assert not m.snapshot(T)["quote_valid"]


def test_estimated_flow_quote_tick_unknown_duplicate_and_expiry(config):
    m = Microstructure(config)
    m.on_trade(100, 10, T)
    assert m.snapshot(T)["estimated_cvd"] is None
    m.on_quote(quote(), T)
    m.on_trade(100.02, 200, T + timedelta(milliseconds=500))
    assert not m.on_trade(100.02, 200, T + timedelta(milliseconds=500))
    m.on_trade(100, 50, T + timedelta(seconds=1))
    s = m.snapshot(T + timedelta(seconds=1))
    assert s["estimated_cvd"] == 150
    assert s["unknown_volume"] == 10
    assert s["flow_is_estimated"]
    assert s["flow_coverage"] == pytest.approx(250 / 260)
    m.on_trade(100.03, 20, T + timedelta(seconds=4))
    assert m.snapshot(T + timedelta(seconds=4))["recent_trades"][-1]["method"] == "TICK_RULE_ESTIMATE"
    assert m.snapshot(T + timedelta(seconds=70))["estimated_cvd"] is None
    assert not m.snapshot(T + timedelta(seconds=4))["quote_valid"]


def test_future_quote_not_used_for_past_trade(config):
    m = Microstructure(config)
    m.on_quote(quote(T + timedelta(seconds=1)), T + timedelta(seconds=1))
    m.on_trade(101, 100, T)
    assert m.snapshot(T)["estimated_cvd"] is None
    m.reset()
    assert m.snapshot(T)["estimated_cvd"] is None


def test_directional_wait_cost_and_determinism(config):
    h = history(config)
    a = DirectionalModel(config).evaluate(h)
    b = DirectionalModel(config).evaluate(h)
    assert a["signal"] == "BUY"
    assert a["buy_score"] == b["buy_score"]
    assert a["edge_bps"] > 0
    assert "book" not in a["contributions"] and "flow" not in a["contributions"]
    c = config.model_copy(update={"buy_commission": 0.01, "sell_commission": 0.01})
    assert DirectionalModel(c).evaluate(h)["signal"] == "WAIT"
    assert DirectionalModel(config).evaluate(history(config, 0))["signal"] == "WAIT"


def test_sell_requires_holding_and_no_cap_flip(config):
    h = history(config, -0.002)
    model = DirectionalModel(config)
    assert model.evaluate(h, holding=True)["signal"] == "SELL"
    assert model.evaluate(h, holding=False)["signal"] == "WAIT"
    p = PaperPortfolio(config)
    p.s["strategy"] = "directional"
    p.s["paused"] = True
    h = history(config)
    p.s["last_tick"] = h["SOXL"][-1].time
    p.on_bar(h["SOXL"][-1], h)
    assert not p.s["orders"]
    assert p.s["decision"]["blocked"] == "ENTRIES_PAUSED"


def test_missing_context_gap_and_future_context(config):
    h = history(config)
    at = h["SOXL"][-1].time
    h["NVDA"] = h["NVDA"][:-2]
    assert DirectionalModel(config).evaluate(h)["signal"] == "WAIT"
    xs = history(config)["SOXL"]
    assert symbol_features(xs[:-2] + xs[-1:], at) is None
    normal = symbol_features(xs, at)
    future = Bar("SOXL", iso(timestamp(at) + timedelta(minutes=1)), 500, 500, 500, 500, 99999)
    assert symbol_features(xs + [future], at) == normal


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_passive_price_never_crosses(config, side):
    c = config.model_copy(update={"passive_inside_ticks": 5})
    p = ExecutionPolicy(c)
    x = p.price("LIMIT_PASSIVE", side, 100.001, 100.009)
    assert x < 100.009 if side == "BUY" else x > 100.001
    assert x * 100 == pytest.approx(round(x * 100))


def test_passive_strict_cross_partial_and_no_same_tick(config):
    p = PaperPortfolio(config.model_copy(update={"paper_execution_mode": "LIMIT_PASSIVE"}))
    p.s["quotes"]["SOXL"] = {"bid": 100, "ask": 100.02}
    o = p.order("BUY", 10, 100.01, iso(T), [])

    def tick(t, price, v):
        return Bar("SOXL", iso(t), price, price, price, price, v, "toss_tick")

    p.execute_pending(tick(T, 99.99, 1000), 99.98, 100.01)
    p.execute_pending(tick(T + timedelta(seconds=1), 100, 1000), 99.98, 100.01)
    assert o["filled"] == 0
    p.execute_pending(tick(T + timedelta(seconds=2), 99.99, 200), 99.98, 100.01)
    assert o["filled"] == 2 and o["status"] == "PARTIALLY_FILLED"
    assert o["average_fill"] == 100
    assert p.s["fills"][0]["fill_delay_ms"] == 2000


def test_refresh_lifetime_partial_remaining_and_unknown(config):
    p = PaperPortfolio(config.model_copy(update={"paper_execution_mode": "LIMIT_PASSIVE"}))
    p.s["quotes"]["SOXL"] = {"bid": 100, "ask": 100.02}
    p.s["last_tick"] = iso(T)
    p.s["signal"] = {"signal": "BUY"}
    o = p.order("BUY", 5, 100, iso(T), [])
    p.refresh_passive(T + timedelta(seconds=1), 100.1, 100.12)
    assert len(p.s["orders"]) == 1
    p.refresh_passive(T + timedelta(seconds=3), 100.1, 100.12)
    assert o["status"] == "CANCELLED"
    new = p.s["orders"][-1]
    assert new["quantity"] == 5 and new["root_id"] == o["id"]
    transition(new, "UNKNOWN")
    p.refresh_passive(T + timedelta(seconds=6), 101, 101.02)
    assert len(p.s["orders"]) == 2
    assert new["status"] == "UNKNOWN"


@pytest.mark.parametrize(
    "status", ["CREATED", "SUBMITTING", "SUBMITTED", "OPEN", "PARTIALLY_FILLED", "CANCEL_PENDING", "UNKNOWN"]
)
def test_inflight_included_without_pending_sell_offset(config, status):
    p = PaperPortfolio(config)
    p.s["position"]["quantity"] = 10
    p.s["orders"] = [
        {"side": "BUY", "quantity": 15, "filled": 2, "status": status},
        {"side": "SELL", "quantity": 10, "filled": 0, "status": "UNKNOWN"},
    ]
    e = projected_exposure(p.s, 100, 1)
    assert e["projected_quantity"] == 24
    assert p.risk.check(p.s, 100, T, iso(T), True, 1) == "MAX_POSITION_SIZE"


def test_new_model_cannot_be_armed_live():
    with pytest.raises(ValueError, match="UNKNOWN_STRATEGY"):
        LiveLimits(budget_usd=1000, max_order_usd=200, max_daily_loss_usd=5, strategy="directional")


def test_modes_comparison_same_tape_reproducible(config):
    h = history(config, count=45)
    bars = sorted([b for xs in h.values() for b in xs], key=lambda b: (b.time, b.symbol))
    a, b = compare_execution(bars, config), compare_execution(bars, config)
    assert a["signal_sha256"] == b["signal_sha256"]
    assert len(a["results"]) == 3 and a["signal_count"] == 45
    assert a["results"] == b["results"]
    assert a["results"][0]["order_intents"] > 0
    assert a["results"][1]["fill_rate_pct"] < a["results"][0]["fill_rate_pct"]
    assert "합성" in a["conclusion"]


def test_event_replay_full_pipeline_no_bar_fill(config):
    h = history(config)
    events = []
    for i, b in enumerate(h["SOXL"]):
        t = timestamp(b.time)
        q = {
            "timestamp": b.time,
            "bids": [{"price": b.close - 0.01, "volume": 500}],
            "asks": [{"price": b.close + 0.01, "volume": 100}],
        }
        events.extend(
            [
                {"time": b.time, "kind": "quote", "data": q},
                {
                    "time": b.time,
                    "kind": "trade",
                    "data": {"timestamp": b.time, "price": b.close + 0.01, "volume": 500},
                },
                {"time": b.time, "kind": "bars", "data": [xs[i].dict() for xs in h.values()]},
            ]
        )
        if i == 20:
            ft = iso(t + timedelta(seconds=1))
            events.append(
                {
                    "time": ft,
                    "kind": "trade",
                    "data": {"timestamp": ft, "price": b.close - 0.02, "volume": 200},
                }
            )
    r = replay_events(events, config)
    assert r["state"]["decision_history"]
    assert r["state"]["orders"]
    assert r["state"]["fills"]
    assert all(f["time"].endswith("01+00:00") for f in r["state"]["fills"])
    assert all(o["mode"] == "PAPER" for o in r["state"]["orders"])
    with pytest.raises(ValueError, match="UNSORTED_EVENTS"):
        replay_events(list(reversed(events)), config)


def test_quote_schema_updates_sizes_and_rejects_duplicate_tick(config, store, monkeypatch):
    monkeypatch.setattr("backend.app.engine.utcnow", lambda: T)
    engine = TradingEngine(config, store)
    engine.ws_message({"topic": "orderbook:us:SOXL", "data": quote()})
    assert engine.s["microstructure"]["bid_size"] == 300
    msg = {"topic": "trade:us:SOXL", "data": {"timestamp": iso(T), "price": 100.02, "volume": 100}}
    engine.ws_message(msg)
    engine.ws_message(msg)
    assert engine.micro.snapshot(T)["estimated_cvd"] == 100


def test_invalid_weights_rejected():
    with pytest.raises(ValueError, match="INVALID_DIRECTIONAL_WEIGHTS"):
        Settings(_env_file=None, directional_weights={"soxl": float("nan")})


def test_partial_refresh_counts_one_entry_and_preserves_remaining(config):
    p = PaperPortfolio(config.model_copy(update={"paper_execution_mode": "LIMIT_PASSIVE"}))
    p.s["quotes"]["SOXL"] = {"bid": 100, "ask": 100.02}
    p.s["last_tick"] = iso(T)
    p.s["signal"] = {"signal": "BUY"}
    o = p.order("BUY", 5, 100, iso(T), [])
    b = Bar("SOXL", iso(T + timedelta(seconds=1)), 99.99, 99.99, 99.99, 99.99, 200, "toss_tick")
    p.execute_pending(b, 99.98, 100.01)
    assert o["filled"] == 2
    p.refresh_passive(T + timedelta(seconds=3), 100.1, 100.12)
    new = p.s["orders"][-1]
    assert new["quantity"] == 3
    b = Bar("SOXL", iso(T + timedelta(seconds=4)), 100.09, 100.09, 100.09, 100.09, 1000, "toss_tick")
    p.execute_pending(b, 100.08, 100.11)
    assert p.s["position"]["quantity"] == 5
    assert p.s["daily_entries"] == 1


def test_partial_passive_does_not_block_protective_exit(config):
    p = PaperPortfolio(config.model_copy(update={"paper_execution_mode": "LIMIT_PASSIVE"}))
    p.s["quotes"]["SOXL"] = {"bid": 100, "ask": 100.02}
    o = p.order("BUY", 5, 100, iso(T), [])
    b = Bar("SOXL", iso(T + timedelta(seconds=1)), 99.99, 99.99, 99.99, 99.99, 200, "toss_tick")
    p.execute_pending(b, 99.98, 100.01)
    h = history(config, -0.002)
    b = h["SOXL"][-1]
    # Avoid consuming more prints here: simulated clock is explicit, toss mode only affects fills.
    p.c = p.c.model_copy(update={"data_source": "toss"})
    p.on_bar(b, h, decision_time=timestamp(b.time))
    assert o["status"] == "CANCELLED"
    exit_order = p.s["orders"][-1]
    assert exit_order["side"] == "SELL" and exit_order["quantity"] == 2
    assert exit_order["execution_mode"] == "MARKET"


@pytest.mark.parametrize(
    "status", ["CREATED", "SUBMITTING", "SUBMITTED", "OPEN", "PARTIALLY_FILLED", "CANCEL_PENDING", "UNKNOWN"]
)
def test_control_modes_and_unknown_no_switch(config, store, status):
    engine = TradingEngine(config, store)
    from backend.app.domain import utcnow

    cmd = {
        "id": "mode",
        "created": iso(utcnow()),
        "payload": {"action": "execution_mode", "execution_mode": "LIMIT_PASSIVE"},
    }
    engine.command(cmd)
    assert engine.s["execution_mode"] == "LIMIT_PASSIVE"
    engine.s["quotes"]["SOXL"] = {"bid": 100, "ask": 100.02}
    order = engine.p.order("BUY", 1, 100, iso(T), [])
    order["status"] = status
    cmd["payload"]["execution_mode"] = "MARKET"
    engine.command(cmd)
    assert engine.s["execution_mode"] == "LIMIT_PASSIVE"
    previous_strategy = engine.s["strategy"]
    cmd["payload"] = {"action": "strategy", "strategy": "directional"}
    engine.command(cmd)
    assert engine.s["strategy"] == previous_strategy
