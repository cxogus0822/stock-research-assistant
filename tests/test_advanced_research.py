from dataclasses import replace
from datetime import timedelta

import pytest

from backend.app.advanced_candidates import ADVANCED_CANDIDATES, IntradayResearchStrategy, configure
from backend.app.domain import Bar, iso, timestamp
from backend.app.portfolio import PaperPortfolio
from backend.app.strategies import Signal
from tests.test_strategy_improvements import history


def candidate(kind):
    return next(c for c in ADVANCED_CANDIDATES if c.kind == kind)


def test_early_trend_needs_complete_bar_and_no_future_context(config):
    h = history(config, 45)
    model = IntradayResearchStrategy(candidate("early"))
    baseline = model.generate_signal(h)
    assert baseline.signal == "BUY"
    future = history(config, 46)["QQQ"][-1]
    h["QQQ"].append(future)
    assert IntradayResearchStrategy(candidate("early")).generate_signal(h).dict() == baseline.dict()
    h["SMH"].pop(0)
    assert IntradayResearchStrategy(candidate("early")).generate_signal(h).signal == "WAIT"


def test_opening_range_uses_initial_minutes_not_future_high(config):
    c = replace(candidate("orb"), buffer_pct=0)
    assert IntradayResearchStrategy(c).generate_signal(history(config, 15)).signal == "WAIT"
    assert IntradayResearchStrategy(c).generate_signal(history(config, 20)).signal == "BUY"
    h = history(config, 20)
    b = h["SOXL"][0]
    h["SOXL"][0] = Bar(b.symbol, b.time, b.open, 150, b.low, b.close, b.volume, b.source)
    assert IntradayResearchStrategy(c).generate_signal(h).signal == "WAIT"


def test_daily_entry_budget_tracks_fills_and_resets(config):
    c = replace(candidate("early"), max_entries=1)
    model = IntradayResearchStrategy(c)
    assert model.generate_signal(history(config, 45)).signal == "BUY"
    model.generate_signal(history(config, 46), True)
    assert model.generate_signal(history(config, 50), False).signal == "WAIT"
    start = timestamp(history(config, 1)["SOXL"][0].time) + timedelta(days=1)
    assert model.generate_signal(history(config, 45, start)).signal == "BUY"


def test_closing_only_last_thirty_minutes(config):
    model = IntradayResearchStrategy(candidate("closing"))
    assert model.generate_signal(history(config, 355)).signal == "WAIT"
    assert model.generate_signal(history(config, 360)).signal == "BUY"
    assert model.generate_signal(history(config, 360)).signal == "WAIT"
    assert model.generate_signal(history(config, 365)).signal == "WAIT"


@pytest.mark.parametrize("policy", ["signal", "trailing"])
def test_activation_does_not_delay_hard_stop(config, policy):
    c = config.model_copy(update={"paper_exit_policy": policy, "paper_trailing_activation_pct": 0.02})
    p = PaperPortfolio(c)
    h = history(config, 30)
    now = timestamp(h["SOXL"][-1].time)
    p.s["position"].update(quantity=1, average_price=100, peak_close=101, entry_time=iso(now))
    for i, px in enumerate((100.1, 99)):
        b = Bar("SOXL", iso(now + timedelta(minutes=i + 1)), px, px, px, px, 10000, "synthetic")
        h["SOXL"].append(b)
        p.s["last_tick"] = b.time
        p.on_bar(b, h, signal_override=Signal("multifactor", "WAIT", 0, [], {}, b.time))
        if i == 0:
            assert not p.s["orders"]
    assert p.s["orders"][-1]["reason"] == ["STOP_LOSS_ON_CLOSE"]


def test_signal_exit_has_no_fixed_profit_but_forces_session_end(config):
    p = PaperPortfolio(config.model_copy(update={"paper_exit_policy": "signal"}))
    h = history(config, 30)
    p.s["position"].update(quantity=1, average_price=98, entry_time=h["SOXL"][-1].time)
    for count in (30, 385):
        h = history(config, count)
        b = h["SOXL"][-1]
        p.s["last_tick"] = b.time
        p.on_bar(b, h, signal_override=Signal("multifactor", "WAIT", 0, [], {}, b.time))
        if count == 30:
            assert not p.s["orders"]
    assert p.s["orders"][-1]["reason"] == ["SESSION_END_EXIT"]


def test_fixed_candidates_preserve_exposure_and_stop(config):
    from backend.app.strategies import STRATEGIES
    assert len(ADVANCED_CANDIDATES) == 14
    assert len({c.id for c in ADVANCED_CANDIDATES}) == 14
    for c in ADVANCED_CANDIDATES:
        applied = configure(c, config)
        assert applied.max_position_pct == config.max_position_pct
        assert applied.stop_loss_pct == config.stop_loss_pct
        assert applied.max_risk_per_trade == config.max_risk_per_trade
        assert applied.max_trades_per_day <= config.max_trades_per_day
        assert c.id not in STRATEGIES


def test_advanced_api_dispatch(config, monkeypatch):
    import backend.app.strategy_comparison as module
    from backend.app.main import research_job
    monkeypatch.setattr(module, "compare_advanced", lambda bars, c, threshold: ({"advanced": True}, {}))
    assert research_job({"analysis": "advanced_comparison"}, config.public(), None) == {"advanced": True}
    with pytest.raises(ValueError, match="시장가"):
        research_job({"analysis": "advanced_comparison", "execution_mode": "LIMIT_PASSIVE"}, config.public(), None)
