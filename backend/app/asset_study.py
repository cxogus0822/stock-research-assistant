"""Paired-instrument research protocol. Selection reads training results only."""

from backend.app.asset_research import (
    ASSET_CANDIDATES,
    CONTEXTS,
    GATE,
    choose,
    evaluate,
    rejection_reasons,
    summarize,
)
from backend.app.backtest import metrics
from backend.app.domain import timestamp
from backend.app.market import NY, regular_bar
from backend.app.strategy_comparison import reference_benchmarks


def split_periods(bars):
    dates = sorted({timestamp(b.time).astimezone(NY).date().isoformat() for b in bars if regular_bar(b)})
    if len(dates) < 10:
        raise ValueError("자산 비교에는 최소 10거래일의 동시각 데이터가 필요합니다.")
    groups = {"train": dates[:-6], "week": dates[-6:-1], "day": dates[-1:]}
    required = set(CONTEXTS) | {s for xs in CONTEXTS.values() for s in xs}
    timeline = {s: {b.time for b in bars if b.symbol == s and regular_bar(b)} for s in required}
    if not timeline["SOXL"] or any(times != timeline["SOXL"] for times in timeline.values()):
        raise ValueError("두 종목과 보조 종목의 동일 시각 데이터가 모두 필요합니다.")
    return {key: [b for b in bars if timestamp(b.time).astimezone(NY).date().isoformat() in ds]
            for key, ds in groups.items()}, groups


def compare_assets(bars, config, *, batch_runner=None, freeze=None):
    periods, dates = split_periods(bars)
    lookup = {c.id: c for c in ASSET_CANDIDATES}

    def default_batch(period, cases):
        out = []
        for symbol, cid, stress in cases:
            r = evaluate(periods[period], config, lookup[cid], symbol, stress)
            out.append(summarize(r, lookup[cid], symbol))
        return out

    run = batch_runner or default_batch
    cases = [(s, c.id, False) for s in CONTEXTS for c in ASSET_CANDIDATES]
    train = run("train", cases)
    # Stress only admission candidates and the descriptive best per instrument.
    best = {s: sorted([r for r in train if r["symbol"] == s], key=lambda r: (-r["net_pnl"], r["id"]))[0]["id"]
            for s in CONTEXTS}
    stress_cases = [(r["symbol"], r["id"], True) for r in train
                    if not rejection_reasons(r) or best[r["symbol"]] == r["id"]]
    train_stress = run("train", stress_cases)
    stress_map = {(r["symbol"], r["id"]): r for r in train_stress}
    selected = {s: choose([r for r in train if r["symbol"] == s],
                          {r["id"]: r for r in train_stress if r["symbol"] == s}) for s in CONTEXTS}
    for r in train:
        r["rejection_reasons"] = rejection_reasons(r, stress_map.get((r["symbol"], r["id"])))
    eligible = [r for r in train if selected[r["symbol"]] == r["id"]]
    joint = sorted(eligible, key=lambda r: (-r["net_pnl"], r["symbol"], r["id"]))[0] if eligible else None
    lock = {"selected": selected, "joint": {"symbol": joint["symbol"], "id": joint["id"]} if joint else {"id": "cash"}}
    if freeze:
        freeze(lock)  # Persist before any evaluation-window result is computed.
    week, day = run("week", cases), run("day", cases)
    stress_validation_cases = sorted({(s, cid, True) for s, cid in {**best, **{s: v for s, v in selected.items() if v != "cash"}}.items()})
    validation_stress = {p: run(p, stress_validation_cases) for p in ("week", "day")}
    all_rows = {p: {(r["symbol"], r["id"]): r for r in rs} for p, rs in (("train", train), ("week", week), ("day", day))}
    comparison_rows = [{"symbol": s, "id": c.id, "label": c.label,
                        **{p: rs[(s, c.id)] for p, rs in all_rows.items()}}
                       for s in CONTEXTS for c in ASSET_CANDIDATES]
    benchmarks = {p: {s: reference_benchmarks(xs, config, s) for s in CONTEXTS} for p, xs in periods.items()}
    comparison = {
        "dates": dates, "rows": comparison_rows, "selection": lock, "gate": GATE,
        "training_stress": train_stress, "validation_stress": validation_stress,
        "benchmarks": benchmarks, "descriptive_training_best": best,
        "capital_usd": config.initial_capital,
        "context_symbols": {s: list(xs) for s, xs in CONTEXTS.items()},
        "warning": "손실 없는 수익을 보장하지 않습니다. 각 종목에 같은 원금을 따로 적용한 비교이며 두 계좌 수익을 합산하지 않습니다. SOXL 기간은 이전 연구에서 이미 관찰했고, TQQQ도 과거 검증으로 미래 실적이 아닙니다.",
        "selection_rule": "앞선 기간에서 비용 차감 흑자·5거래 이상·최대 하락 1% 이내·하루 손실 0.5% 이내·최고 수익 하루 제외 시 비손실·비용 스트레스 흑자를 모두 만족하는 후보 중 순손익 1위. 없으면 현금.",
        "joint_rule": "동시에 두 종목에 원금을 중복 배정하지 않음. 앞선 기간을 통과한 두 종목 후보 중 하나만 고정 선택하며 총 투자 상한은 유지.",
    }
    # The study has no funded combined strategy until admission; the summary
    # view renders asset_comparison directly rather than a misleading winner PnL.
    curve = [{"time": t, "equity": config.initial_capital, "price": 0}
             for t in sorted({b.time for b in bars if b.symbol == "SOXL" and regular_bar(b)})]
    return {"asset_comparison": comparison, "metrics": metrics([], curve, config.initial_capital, "imported"),
            "curve": curve, "trades": [], "strategy": "research_comparison", "source": "imported",
            "assumptions": [comparison["warning"]], "benchmark_gross_return_pct": {}, "dataset_sha256": ""}
