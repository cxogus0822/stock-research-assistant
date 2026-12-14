from datetime import timedelta

import pytest

from backend.app.domain import Bar, iso, timestamp
from backend.app.portfolio import PaperPortfolio
from backend.app.research_candidates import CANDIDATES, BufferedStrategy, Candidate
from backend.app.strategies import Signal, features

T = timestamp("2026-09-14T13:31:00+00:00")


def history(config, count=30, start=T):
    out = {s: [] for s in config.symbols}
    for i in range(count):
        for symbol in out:
            px = 100 + i * 0.03
            out[symbol].append(
                Bar(
                    symbol,
                    iso(start + timedelta(minutes=i)),
                    px,
                    px + 0.01,
                    px - 0.01,
                    px,
                    10000,
                    "synthetic",
                )
            )
    return out


def test_overnight_not_short_momentum(config):
    h = history(config)
    for symbol in h:
        h[symbol].append(Bar(symbol, iso(T + timedelta(days=1)), 120, 120, 120, 120, 10000, "synthetic"))
    assert features(h) == {}


def test_context_gap_or_future_not_allowed(config):
    h = history(config)
    h["QQQ"].pop(-3)
    assert not features(h)["context_complete"]
    h = history(config)
    baseline = features(h)
    h["QQQ"].append(Bar("QQQ", iso(T + timedelta(days=1)), 200, 200, 200, 200, 10000, "synthetic"))
    assert features(h) == baseline


def test_previous_vwap_uses_previous_volume(config):
    h = history(config)
    xs = h["SOXL"]
    previous = features(h)["previous_vwap_distance"]
    b = xs[-1]
    xs[-1] = Bar(b.symbol, b.time, 150, 150, 150, 150, 10000000, b.source)
    assert features(h)["previous_vwap_distance"] == pytest.approx(previous)


def test_sell_confirmation_and_duplicate_bar(config):
    h = history(config)
    model = BufferedStrategy(Candidate("test", "test", "buffer", 1, 3, 0.1, 10))

    def raw(hist, holding):
        return Signal(
            "multifactor",
            "SELL",
            0,
            [],
            {"context_complete": True, "vwap_distance": -0.2},
            hist["SOXL"][-1].time,
        )

    model.base.generate_signal = raw
    assert model.generate_signal(h, True).signal == "WAIT"
    assert model.generate_signal(h, True).signal == "WAIT"
    for expected in ("WAIT", "SELL"):
        b = h["SOXL"][-1]
        h["SOXL"].append(
            Bar("SOXL", iso(timestamp(b.time) + timedelta(minutes=1)), 100, 100, 100, 100, 10000, "synthetic")
        )
        assert model.generate_signal(h, True).signal == expected


def test_incomplete_five_minute_bar_waits(config):
    model = BufferedStrategy(Candidate("test", "test", "trend", 5, 2, 0.1, 10))
    h = history(config, 66)
    assert model.generate_signal(h).signal == "WAIT"
    assert "판단 간격" in model.generate_signal(history(config, 67)).reason[0]


def test_cooldown_blocks_reentry_but_not_stop(config):
    c = config.model_copy(update={"paper_reentry_cooldown_minutes": 10})
    p = PaperPortfolio(c)
    h = history(config)
    b = h["SOXL"][-1]
    p.s["last_tick"] = b.time
    p.s["fills"] = [{"side": "SELL", "time": iso(timestamp(b.time) - timedelta(minutes=2))}]
    buy = Signal("multifactor", "BUY", 10, [], {}, b.time)
    p.on_bar(b, h, signal_override=buy)
    assert not p.s["orders"] and p.s["last_block"] == "REENTRY_COOLDOWN"
    p.s["position"].update(quantity=1, average_price=105, entry_time=b.time)
    p.on_bar(b, h, signal_override=buy)
    assert p.s["orders"][-1]["side"] == "SELL"
    assert p.s["orders"][-1]["reason"] == ["STOP_LOSS_ON_CLOSE"]


def test_trailing_replaces_take_profit_keeps_stop(config):
    p = PaperPortfolio(config.model_copy(update={"paper_exit_policy": "trailing"}))
    h = history(config)
    now = timestamp(h["SOXL"][-1].time)
    p.s["position"].update(quantity=1, average_price=100, entry_time=iso(now))
    for i, px in enumerate((103, 102)):
        b = Bar("SOXL", iso(now + timedelta(minutes=i + 1)), px, px, px, px, 10000, "synthetic")
        p.s["last_tick"] = b.time
        h["SOXL"].append(b)
        p.on_bar(b, h, signal_override=Signal("multifactor", "WAIT", 0, [], {}, b.time))
        if i == 0:
            assert not p.s["orders"]
    assert p.s["orders"][-1]["reason"] == ["TRAILING_STOP_ON_CLOSE"]


def test_candidates_are_fixed_and_research_only():
    from backend.app.strategies import STRATEGIES

    assert len(CANDIDATES) == 12
    assert len({c.id for c in CANDIDATES}) == 12
    assert not set(c.id for c in CANDIDATES).intersection(STRATEGIES)


def test_reference_benchmarks_include_cash_and_costs(config):
    from backend.app.strategy_comparison import reference_benchmarks

    h = history(config)
    rows = reference_benchmarks(h["SOXL"], config)
    assert rows[0]["net_pnl"] == 0
    assert rows[1]["net_pnl"] == pytest.approx(rows[2]["net_pnl"])
    assert rows[1]["fees"] > 0


def test_research_comparison_dispatch_does_not_change_active_strategy(config, monkeypatch):
    import backend.app.strategy_comparison as module
    from backend.app.main import research_job

    monkeypatch.setattr(
        module, "compare_strategies", lambda bars, c, threshold: ({"comparison_test": True}, {})
    )
    assert research_job({"analysis": "strategy_comparison"}, config.public(), None) == {
        "comparison_test": True
    }
    with pytest.raises(ValueError, match="시장가"):
        research_job(
            {"analysis": "strategy_comparison", "execution_mode": "LIMIT_PASSIVE"}, config.public(), None
        )
