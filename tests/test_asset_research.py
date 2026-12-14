from dataclasses import replace

import pytest

from backend.app.asset_research import ASSET_CANDIDATES, CONTEXTS, choose, evaluate, rejection_reasons
from backend.app.asset_study import compare_assets, split_periods
from backend.app.backtest import load_csv
from backend.app.domain import Bar
from backend.app.portfolio import PaperPortfolio
from backend.app.strategies import features
from tests.test_strategy_improvements import history


def asset_bars(config, count=390):
    h = history(config, count)
    for target, source in {"TQQQ": "SOXL", "SPY": "QQQ", "MSFT": "NVDA", "AAPL": "AMD"}.items():
        h[target] = [replace(b, symbol=target) for b in h[source]]
    h["TQQQ"] = [replace(b, open=b.open / 2, high=b.high / 2, low=b.low / 2, close=b.close / 2) for b in h["TQQQ"]]
    return h, sorted([b for xs in h.values() for b in xs], key=lambda b: (b.time, b.symbol))


def test_tqqq_uses_real_symbol_price_and_next_bar(config):
    h, bars = asset_bars(config)
    candidate = next(c for c in ASSET_CANDIDATES if c.id == "early5_signal")
    result = evaluate(bars, config, candidate, "TQQQ")
    assert result["trades"]
    assert all(o["symbol"] == "TQQQ" and o["requested_price"] < 60 for o in result["orders"])
    assert all(f["symbol"] == "TQQQ" for f in result["fills"])
    for fill in result["fills"]:
        order = next(o for o in result["orders"] if o["id"] == fill["order_id"])
        assert fill["time"] > order["created"]
    assert result["metrics"]["net_pnl"] == pytest.approx(sum(t["net_pnl"] for t in result["trades"]))
    # Unused semiconductor prices must not leak into TQQQ's configured signals.
    changed = [replace(b, open=b.open * 10, high=b.high * 10, low=b.low * 10, close=b.close * 10)
               if b.symbol in ("SOXL", "SMH", "AMD", "AVGO") else b for b in bars]
    assert evaluate(changed, config, candidate, "TQQQ")["curve"] == result["curve"]
    f = features(h, "TQQQ", CONTEXTS["TQQQ"])
    assert f["target_symbol"] == "TQQQ" and f["context_symbol_map"]["SMH"] == "SPY"


def test_csv_support_is_explicit_and_target_required():
    header = "symbol,time,open,high,low,close,volume\n"
    row = "TQQQ,2026-09-14T13:31:00+00:00,50,50,50,50,10000\n"
    assert load_csv(header + row, "imported", target_symbol="TQQQ")[0].symbol == "TQQQ"
    with pytest.raises(ValueError, match="SOXL_DATA_REQUIRED"):
        load_csv(header + row, "imported")


def test_non_soxl_research_cannot_attach_to_live_feed(config):
    with pytest.raises(ValueError, match="OFFLINE_RESEARCH_ONLY"):
        PaperPortfolio(config.model_copy(update={"data_source": "toss"}), symbol="TQQQ", observe_directional=False)
    with pytest.raises(ValueError, match="OFFLINE_RESEARCH_ONLY"):
        PaperPortfolio(config, symbol="TQQQ")
    p = PaperPortfolio(config, symbol="TQQQ", observe_directional=False)
    b = Bar("SOXL", "2026-09-14T13:31:00+00:00", 100, 100, 100, 100, 1000)
    with pytest.raises(ValueError, match="SYMBOL_MISMATCH"):
        p.on_bar(b, {})


def test_gate_rejects_lucky_or_under_sampled_profits():
    good = {"id": "good", "net_pnl": 5, "trades": 8, "max_drawdown_pct": -0.4,
            "worst_day_pct": -0.2, "without_best_day": 2}
    assert choose([good], {"good": {"net_pnl": 1}}) == "good"
    for bad in ({"trades": 1}, {"without_best_day": -1}, {"max_drawdown_pct": -1.1},
                {"net_pnl": 0}, {"worst_day_pct": -0.6}):
        assert rejection_reasons({**good, **bad})
        assert choose([{**good, **bad}], {"good": {"net_pnl": 1}}) == "cash"
    assert choose([good], {"good": {"net_pnl": -1}}) == "cash"
    assert choose([good], {}) == "cash"


def test_future_context_excluded(config):
    h, _ = asset_bars(config, 45)
    baseline = features(h, "TQQQ", CONTEXTS["TQQQ"])
    _, future = asset_bars(config, 46)
    h["SPY"].append(next(b for b in reversed(future) if b.symbol == "SPY"))
    assert features(h, "TQQQ", CONTEXTS["TQQQ"]) == baseline
    h["SPY"].pop(-4)
    assert not features(h, "TQQQ", CONTEXTS["TQQQ"])["context_complete"]


def test_period_split_rejects_missing_asset():
    with pytest.raises(ValueError):
        split_periods([])


def test_validation_cannot_reselect_training_cash(config, monkeypatch):
    import backend.app.asset_study as module
    monkeypatch.setattr(module, "split_periods", lambda bars: ({p: [] for p in ("train", "week", "day")}, {}))
    monkeypatch.setattr(module, "reference_benchmarks", lambda *args: [])
    frozen = []
    def batch(period, cases):
        if period != "train":
            assert frozen and all(c == "cash" for c in frozen[0]["selected"].values())
        return [{"symbol": s, "id": cid, "net_pnl": -1 if period == "train" else 100,
                 "trades": 10, "max_drawdown_pct": -0.1, "worst_day_pct": -0.1,
                 "without_best_day": -2 if period == "train" else 90} for s, cid, _ in cases]
    result = compare_assets([], config, batch_runner=batch, freeze=frozen.append)
    assert result["asset_comparison"]["selection"]["joint"] == {"id": "cash"}


def test_api_asset_comparison_dispatch(config, monkeypatch):
    import backend.app.asset_study as module
    from backend.app.main import research_job
    monkeypatch.setattr(module, "compare_assets", lambda *args: {"paired": True})
    assert research_job({"analysis": "asset_comparison"}, config.public(), None) == {"paired": True}
    with pytest.raises(ValueError, match="시장가"):
        research_job({"analysis": "asset_comparison", "execution_mode": "LIMIT_PASSIVE"}, config.public(), None)
