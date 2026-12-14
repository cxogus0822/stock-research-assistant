from dataclasses import replace

import pytest

from backend.app.backtest import load_csv, metrics, run_backtest, walk_forward
from backend.app.market import synthetic_bars
from backend.app.strategies import STRATEGIES


@pytest.fixture(scope="module")
def bars():
    return synthetic_bars(2)


def test_no_future_information(bars, config):
    cutoff = sorted({b.time for b in bars})[160]
    base = run_backtest(bars, config)
    altered = [
        replace(b, open=b.open * 1.1, high=b.high * 1.1, low=b.low * 1.1, close=b.close * 1.1)
        if b.time > cutoff
        else b
        for b in bars
    ]
    other = run_backtest(altered, config)
    assert [x for x in base["curve"] if x["time"] <= cutoff] == [
        x for x in other["curve"] if x["time"] <= cutoff
    ]
    assert [(o["created"], o["side"], o["quantity"]) for o in base["orders"] if o["created"] <= cutoff] == [
        (o["created"], o["side"], o["quantity"]) for o in other["orders"] if o["created"] <= cutoff
    ]


def test_missing_context_does_not_buy(bars):
    history = {"SOXL": [b for b in bars if b.symbol == "SOXL"][:40]}
    for strategy in STRATEGIES.values():
        assert strategy.generate_signal(history).signal == "WAIT"


def test_synthetic_never_claims_edge(bars, config):
    result = run_backtest(bars, config)
    assert result["source"] == "synthetic" and "SYNTHETIC" in result["metrics"]["edge_conclusion"]
    assert result["metrics"]["cagr"] is None
    assert result["metrics"]["fees"] > 0
    assert all(
        o["created"] < t["entry_time"]
        for t in result["trades"]
        for o in result["orders"]
        if o["side"] == "BUY" and o["created"] < t["entry_time"]
    )


def test_csv_invalid_timezone_duplicate_and_ohlc():
    header = "symbol,time,open,high,low,close,volume\n"
    good = "SOXL,2026-08-03T14:00:00Z,42,43,41,42,1000\n"
    assert len(load_csv(header + good, "fixture")) == 1
    with pytest.raises(ValueError, match="DUPLICATE"):
        load_csv(header + good + good, "fixture")
    with pytest.raises(ValueError, match="Timezone"):
        load_csv(header + good.replace("00Z", "00"), "fixture")
    with pytest.raises(ValueError, match="INVALID_OHLC"):
        load_csv(header + good.replace("42,43,41", "42,40,41"), "fixture")


def test_empty_metric_is_not_zero_expectancy():
    m = metrics([], [], 10000, "imported")
    assert m["expectancy"] is None and m["profit_factor"] is None
    assert m["edge_conclusion"] == "통계적 근거 부족"


def test_synthetic_csv_preserves_provenance():
    data = "symbol,time,open,high,low,close,volume,source\nSOXL,2026-08-03T14:00:00Z,42,43,41,42,1000,synthetic\n"
    assert load_csv(data, "imported")[0].source == "synthetic"


def test_holdout_separation(config):
    bars = synthetic_bars(8)
    r = walk_forward(bars, config, "momentum")
    assert r["folds"]
    for fold in r["folds"]:
        assert max(fold["train_dates"]) < min(fold["test_dates"]) < min(r["holdout_dates"])
        assert not set(fold["train_dates"]) & set(r["holdout_dates"])
