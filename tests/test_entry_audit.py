import pytest

from backend.app.entry_audit import RequiredTrend
from backend.app.strategies import Signal


@pytest.mark.parametrize("change", [{"price": 99}, {"ema9": 99}, {"momentum": 0}, {"momentum": -0.1}])
def test_required_conditions_cannot_be_overridden_by_score(change):
    model = RequiredTrend("SOXL", ("QQQ", "SMH", "NVDA", "AMD", "AVGO"))
    f = {"price": 102, "vwap": 100, "ema9": 101, "ema20": 100, "momentum": 1, **change}
    raw = Signal("multifactor", "BUY", 10, ["score"], f, "2026-09-14T15:00:00+00:00")
    model.base.generate_signal = lambda *args: raw
    assert model.generate_signal({}).signal == "WAIT"
    assert raw.signal == "BUY"  # Do not mutate the base strategy's record.


def test_required_trend_never_delays_exit_or_creates_new_buy():
    model = RequiredTrend("TQQQ", ("QQQ", "SPY", "MSFT", "AAPL", "NVDA"))
    for action, holding in (("SELL", True), ("WAIT", False), ("WAIT", True)):
        raw = Signal("multifactor", action, 0, ["unchanged"], {}, "")
        model.base.generate_signal = lambda *args: raw
        assert model.generate_signal({}, holding) is raw


def test_all_required_conditions_preserve_eligible_buy():
    model = RequiredTrend("SOXL", ("QQQ", "SMH", "NVDA", "AMD", "AVGO"))
    raw = Signal("multifactor", "BUY", 8.3, ["eligible"],
                 {"price": 102, "vwap": 100, "ema9": 101, "ema20": 100, "momentum": 0.1}, "")
    model.base.generate_signal = lambda *args: raw
    result = model.generate_signal({})
    assert result.signal == "BUY"
    assert result.reason == raw.reason
