"""python -m scripts.compare_github -- offline only; no engine state changes."""
import csv
import hashlib
import json
from pathlib import Path

from backend.app.backtest import load_csv, run_backtest
from backend.app.config import Settings
from backend.app.github_study import COMMIT, PARAMETERS, indicators, replay, yahoo_daily
from backend.app.long_horizon import complete_days


def main():
    folder = Path("data/github-comparison")
    raw = Path("data/asset-comparison/combined.csv").read_bytes()
    daily_raw = (folder / "yahoo-daily.json").read_bytes()
    bars = load_csv(raw.decode("utf-8"), "toss_rest")
    days = complete_days(bars, "SOXL")
    for symbol in ("QQQ", "SMH", "NVDA", "AMD", "AVGO"):
        assert [d for d, _ in complete_days(bars, symbol)] == [d for d, _ in days]
    assert days[0][0] == "2026-08-24" and days[-1][0] == "2026-09-21" and len(days) == 20
    daily = yahoo_daily(json.loads(daily_raw))
    warmup = [x for x in daily if x["date"] < days[0][0]]
    lookup = {x["date"]: x for x in daily}
    difference = max(abs(xs[-1].close / lookup[d]["close"] - 1) * 100 for d, xs in days)
    assert difference < .5, "CROSS_SOURCE_PRICE_DISCONTINUITY"
    c = Settings(_env_file=None, data_source="demo", initial_capital=739.12)
    protocol = dict(commit=COMMIT, start=days[0][0], end=days[-1][0], sessions=len(days),
                    initial_usd=c.initial_capital, initial_krw=1000000,
                    fx_scenario_krw_per_usd=1000000 / c.initial_capital,
                    data_sha256=hashlib.sha256(raw).hexdigest(),
                    daily_sha256=hashlib.sha256(daily_raw).hexdigest(),
                    warmup_start=warmup[0]["date"], warmup_end=warmup[-1]["date"],
                    warmup_rows=len(warmup), max_daily_source_close_difference_pct=difference,
                    github_parameters=PARAMETERS, config=c.public())
    # Freeze before reading any performance output. No parameter search.
    (folder / "protocol.json").write_text(json.dumps(protocol, indent=2), encoding="utf-8")
    baseline = run_backtest(bars, c, "multifactor", 7, observe_directional=False)
    m = baseline["metrics"]
    fills = baseline["fills"]
    base = dict(net_pnl=m["net_pnl"], return_pct=m["total_return_pct"],
                max_drawdown_pct=m["max_drawdown_pct"], fees=baseline["total_fees_including_open"],
                buy_count=sum(f["side"] == "BUY" for f in fills),
                sell_count=sum(f["side"] == "SELL" for f in fills), fill_count=len(fills),
                open_quantity=baseline["open_position"]["quantity"], curve=baseline["curve"], fills=fills)
    variants = [("existing", "우리 기존 방식 · 한도 20%", base),
                ("github20", "깃허브 기본 규칙 · 한도 20%", replay(days, warmup, c)),
                ("github35", "깃허브 기본 규칙 · 한도 35%", replay(days, warmup, c, cap=.35)),
                ("github_risk", "깃허브 · 거래당 위험 0.5% 제한", replay(days, warmup, c, risk_match=True)),
                ("hold20", "첫날 매수 후 보유 · 한도 20%", replay(days, warmup, c, hold=True))]
    rows = []
    daily_returns = {}
    for key, label, result in variants:
        result.update(id=key, label=label)
        (folder / f"{key}.json").write_text(json.dumps(result, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        rows.append({k: v for k, v in result.items() if k not in ("curve", "fills")})
        day_equity = {}
        for point in result["curve"]:
            day_equity[point["time"][:10]] = point["equity"]
        daily_returns[key] = {d: (v / c.initial_capital - 1) * 100 for d, v in day_equity.items()}
        with (folder / f"{key}-fills.csv").open("w", newline="", encoding="utf-8-sig") as f:
            fields = ["time", "side", "quantity", "price", "fees", "reason"]
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(result["fills"])
        print(json.dumps(rows[-1], ensure_ascii=False), flush=True)
    output = dict(protocol=protocol, rows=rows, cumulative_daily_return_pct=daily_returns,
                  soxl_gross_price_return_pct=(days[-1][1][-1].close / days[0][1][0].open - 1) * 100,
                  first_open=days[0][1][0].open, last_close=days[-1][1][-1].close)
    h = list(warmup)
    diagnostics = []
    for day, xs in days:
        d = dict(date=day, open=xs[0].open, high=xs[0].open, low=xs[0].open, close=xs[0].open)
        passes, largest_gap = 0, float("-inf")
        for b in xs:
            d.update(high=max(d["high"], b.high), low=min(d["low"], b.low), close=b.close)
            m = indicators(h + [d])
            passes += m["fast"] > m["slow"]
            largest_gap = max(largest_gap, m["fast"] - m["slow"])
        diagnostics.append(dict(date=day, close=d["close"], **m,
                                fast_above_slow_minutes=passes, max_fast_minus_slow=largest_gap))
        h.append(dict(d))
    output["daily_signal_diagnostics"] = diagnostics
    text = json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False)
    (folder / "result.json").write_text(text, encoding="utf-8")
    Path("../soxl-month-comparison-results.json").write_text(text, encoding="utf-8")
    with Path("../soxl-month-comparison-trades.csv").open("w", newline="", encoding="utf-8-sig") as f:
        fields = ["strategy", "time", "side", "quantity", "price", "fees", "reason"]
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for _, label, r in variants:
            w.writerows(dict(x, strategy=label) for x in r["fills"])


if __name__ == "__main__":
    main()
