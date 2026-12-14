"""Frozen public-rule adaptations; offline only, no broker credentials required."""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from backend.app.backtest import load_csv
from backend.app.config import Settings
from backend.app.market import NY
from backend.app.research_runs import ResearchRun, atomic_bytes
from backend.app.sourced_strategies import (
    RULES,
    STRATEGIES,
    prepare,
    read_daily,
    read_intraday,
    replay,
    sessions,
)

FOLDER = Path("data/sourced-study")
TRAIN = ["2024-10-15", "2025-09-30"]
VALIDATION = ["2025-10-01", "2026-09-21"]
RECENT = ["2026-08-24", "2026-09-21"]
LONG_IDS = ["noise_area", "k_breakout", "noise_filtered"]
GATES = dict(
    min_trades=20,
    min_profit_factor=1.2,
    max_drawdown_pct=5,
    positive_net=True,
    positive_stress=True,
    best_day_removed_nonnegative=True,
)


def compact(value):
    return {k: v for k, v in value.items() if k not in ("curve", "fills", "trades", "blocks")}


def rejection(result, stress):
    reasons = []
    if result["trade_count"] < GATES["min_trades"]:
        reasons.append("완료 거래 20회 미만")
    if result["net_pnl"] <= 0:
        reasons.append("비용 차감 손익 0 이하")
    if result["profit_factor"] is None or result["profit_factor"] < GATES["min_profit_factor"]:
        reasons.append("총이익/총손실 1.2 미만 또는 산출 불가")
    if result["max_drawdown_pct"] < -GATES["max_drawdown_pct"]:
        reasons.append("최대 낙폭 5% 초과")
    if stress["net_pnl"] <= 0:
        reasons.append("비용 악화 시 손익 0 이하")
    if result["pnl_without_best_day"] < 0:
        reasons.append("최고 수익일 제외 시 손실")
    if result["overnight_incidents"] or result["open_quantity"]:
        reasons.append("당일 청산 미완료")
    return reasons


def subset(rows, window):
    return [r for r in rows if window[0] <= r["day"] <= window[1]]


def hourly_quality(raw_inputs):
    """Common coverage excludes suspect volume independent of strategy outcomes."""
    clean, missing, zero = {}, {}, {}
    for symbol in ("SOXL", "TQQQ"):
        raw = json.loads(raw_inputs[f"{symbol}-60m.json"])
        clean[symbol], missing[symbol] = sessions(read_intraday(raw, symbol, 60), 60)
        zero[symbol] = [d for d, bars in clean[symbol] if any(b.volume <= 0 for b in bars)]
    excluded = sorted(set().union(*missing.values(), *zero.values()))
    clean = {s: [x for x in days if x[0] not in excluded] for s, days in clean.items()}
    return clean, missing, zero, excluded


def main():
    c = Settings(
        _env_file=None,
        data_source="demo",
        dry_run=True,
        initial_capital=739.12,
        buy_commission=0.001,
        sell_commission=0.001,
        spread_bps=4,
        slippage_bps=2,
        participation_rate=0.01,
        sec_fee=0.0000206,
        other_fees_per_share=0.000195,
    )
    stress = c.model_copy(
        update=dict(buy_commission=0.002, sell_commission=0.002, spread_bps=8, slippage_bps=5)
    )
    # Capture once: the exact archived bytes below are also the bytes consumed by this run.
    raw_inputs = {
        f"{symbol}-{interval}.json": (FOLDER / f"{symbol}-{interval}.json").read_bytes()
        for symbol in ("SOXL", "TQQQ")
        for interval in ("60m", "5m", "1d")
    }
    raw_inputs["combined.csv"] = Path("data/asset-comparison/combined.csv").read_bytes()
    raw_inputs["existing.json"] = Path("data/github-comparison/existing.json").read_bytes()
    source_names = (
        "scripts/compare_sourced.py",
        "backend/app/research_runs.py",
        "backend/app/sourced_strategies.py",
        "backend/app/backtest.py",
        "backend/app/config.py",
        "backend/app/domain.py",
        "backend/app/market.py",
        "backend/app/portfolio.py",
        "backend/app/execution.py",
        "backend/app/orders.py",
        "backend/app/strategies.py",
        "backend/app/risk.py",
        "backend/app/directional.py",
        "backend/app/microstructure.py",
        "requirements-lock.txt",
    )
    archive = ResearchRun(FOLDER, inputs=raw_inputs, code_files={name: Path(name) for name in source_names})

    def save(name, value):
        archive.write_json(f"{name}.json", value)

    hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in raw_inputs.items()}
    minute_raw = raw_inputs["combined.csv"]
    hourly, missing_hours, zero_hours, excluded_hours = hourly_quality(raw_inputs)
    protocol = dict(
        created_at=datetime.now(timezone.utc).isoformat(),
        strategies=STRATEGIES,
        rules=RULES,
        initial_capital_usd=739.12,
        reference_capital_krw=1000000,
        reference_usdkrw=1352.95,
        train=TRAIN,
        validation=VALIDATION,
        recent=RECENT,
        gates=GATES,
        long_candidates=LONG_IDS,
        hashes=hashes,
        costs=c.public(),
        stress_costs=stress.public(),
        selection="훈련 구간의 고정 기준을 통과한 종목·전략 중 순손익 최대. 없으면 현금. 검증 결과로 재선택하지 않음.",
        execution="완성 봉 종가에서 신호·손절 판단, 다음 봉 시가에 비용 포함 체결. 장중 저가 접촉 스톱 주문은 재현하지 않음.",
        quality_rule="60분은 누락 봉 또는 0 이하 거래량이 있는 날을 두 종목 공통으로 제외. 초기 감사에서 추가로 발견된 11개 무거래량 날짜도 같은 원칙 적용; 매매 조건 조정 없음.",
        long_resolution="60분 표본의 마지막 봉은 30분. Noise 판단도 60분, 정규장 마지막 봉 시가 15:30 청산. 원문 30분 전략의 정확한 재현 아님.",
        limitations=[
            "최근 한 달은 기존 연구에서 이미 관찰한 기간이며 미관측 표본이 아님.",
            "앞/뒤 기간 분리는 과거 자료 안의 시간 분리다. 실시간 선행 검증·실계좌 성과가 아니다.",
            "각 종목은 독립된 100만원 기준 계좌이며 두 종목 동시 운용 합산 수익률이 아니다.",
            "20%는 진입 시 비중 한도. 매일 종가 위험 판단은 갭이나 급변 손실 상한을 보장하지 않는다.",
            "환전은 실행하지 않음. 고정 환율 환산이며 세금·환전비용 제외, 수수료는 계좌 청구 검증 전 가정.",
            "봉 거래량의 1% 참여 한도는 체결 근사이며 실제 호가·주문 대기열·지연을 재현하지 않는다.",
            "불완전한 날짜는 비교 대상에서 제외하므로 해당 날의 매매 기회와 위험을 평가하지 못한다. 보유 기준선의 누락일 배당은 다음 관측일에 반영하며 누락일 장중 낙폭은 측정할 수 없다.",
            "장 마감 청산은 마지막 봉 시가. 1분/5분/60분 결과는 판단 간격과 청산 시점이 달라 직접 우열 확정 불가.",
        ],
    )
    protocol["archive"] = {
        "run_id": archive.run_id,
        "path": "runs/" + archive.run_id,
        "policy": "실행별 원본·설정·결과 보존. 완료된 실행만 latest.json에 반영.",
    }
    save("protocol", protocol)  # Before computing any candidate performance.
    all_minutes = load_csv(minute_raw.decode("utf-8"), "toss_rest")
    datasets, quality = {}, {}
    for symbol in ("SOXL", "TQQQ"):
        daily_raw = json.loads(raw_inputs[f"{symbol}-1d.json"])
        daily, dividends = read_daily(daily_raw)
        events = daily_raw["chart"]["result"][0].get("events", {})
        splits = {
            datetime.fromtimestamp(e["date"], timezone.utc).astimezone(NY).date().isoformat(): e["numerator"]
            / e["denominator"]
            for e in events.get("splits", {}).values()
        }
        groups, dropped = {}, {}
        groups[60], dropped["60"] = hourly[symbol], excluded_hours
        for interval in (5,):
            raw = json.loads(raw_inputs[f"{symbol}-{interval}m.json"])
            groups[interval], dropped[str(interval)] = sessions(
                read_intraday(raw, symbol, interval), interval
            )
        groups[1], dropped["1"] = sessions([b for b in all_minutes if b.symbol == symbol], 1)
        long_rows, _ = prepare(groups[60], daily, dividends, 60, splits=splits)
        short_rows, _ = prepare(groups[5], daily, dividends, 5, splits=splits)
        _, seed = prepare([d for d in groups[5] if d[0] < RECENT[0]], daily, dividends, 5, splits=splits)
        minute_rows, _ = prepare(groups[1], daily, dividends, 1, seed=seed, splits=splits)
        datasets[symbol] = dict(
            train=subset(long_rows, TRAIN),
            validation=subset(long_rows, VALIDATION),
            recent_5m=subset(short_rows, RECENT),
            recent_1m=subset(minute_rows, RECENT),
        )
        quality[symbol] = dict(
            excluded_sessions=dropped,
            missing_hourly_dates=missing_hours[symbol],
            zero_volume_hourly_dates=zero_hours[symbol],
            split_factors=splits,
            sessions={str(k): len(v) for k, v in groups.items()},
            windows={
                k: dict(sessions=len({r["day"] for r in v}), first=v[0]["day"], last=v[-1]["day"])
                for k, v in datasets[symbol].items()
            },
        )
        assert len({r["day"] for r in datasets[symbol]["recent_1m"]}) == 20
        assert len({r["day"] for r in datasets[symbol]["recent_5m"]}) == 20
    train_results, rejected = {}, {}

    def run(symbol, strategy, window, stress_case=False, hold=False):
        value = replay(datasets[symbol][window], stress if stress_case else c, strategy, hold=hold)
        name = f"{symbol}-{strategy}-{'stress-' if stress_case else ''}{window}"
        save(name, value)
        return value

    for symbol in datasets:
        for strategy in LONG_IDS:
            key = f"{symbol}:{strategy}"
            normal = run(symbol, strategy, "train")
            severe = run(symbol, strategy, "train", True)
            train_results[key] = (normal, severe)
            rejected[key] = rejection(normal, severe)
    eligible = [k for k in train_results if not rejected[k]]
    chosen = max(eligible, key=lambda k: train_results[k][0]["net_pnl"]) if eligible else "cash"
    selection = dict(selected=chosen, rejected=rejected, selection_window=TRAIN)
    save("selection-lock", selection)  # Frozen before validation computations.
    print("Frozen selection:", chosen, flush=True)
    report = dict(
        protocol=protocol,
        quality=quality,
        selection=selection,
        rows=[],
        benchmarks={},
        promoted_to_engine=False,
    )
    for symbol in datasets:
        for strategy, meta in STRATEGIES.items():
            row = dict(symbol=symbol, id=strategy, **meta)
            if strategy in LONG_IDS:
                key = f"{symbol}:{strategy}"
                row.update(
                    train=compact(train_results[key][0]),
                    train_stress=compact(train_results[key][1]),
                    rejected=rejected[key],
                )
                for window in ("validation",):
                    row[window] = compact(run(symbol, strategy, window))
                    row[window + "_stress"] = compact(run(symbol, strategy, window, True))
            for window in ("recent_5m", "recent_1m"):
                row[window] = compact(run(symbol, strategy, window))
                row[window + "_stress"] = compact(run(symbol, strategy, window, True))
            report["rows"].append(row)
            print(
                json.dumps(
                    dict(
                        symbol=symbol,
                        strategy=strategy,
                        returns={
                            w: round(row[w]["return_pct"], 3)
                            for w in ("train", "validation", "recent_5m", "recent_1m")
                            if w in row
                        },
                    ),
                    ensure_ascii=False,
                ),
                flush=True,
            )
        report["benchmarks"][symbol] = {}
        for window in datasets[symbol]:
            report["benchmarks"][symbol][window] = dict(
                cash=compact(run(symbol, "cash", window)),
                hold=compact(run(symbol, "hold", window, hold=True)),
            )
    baseline = json.loads(raw_inputs["existing.json"])
    report["existing_soxl_recent"] = {
        k: baseline[k] for k in ("return_pct", "max_drawdown_pct", "fees", "buy_count", "net_pnl")
    }
    report["selected_validation"] = (
        report["benchmarks"]["SOXL"]["validation"]["cash"]
        if chosen == "cash"
        else next(r["validation"] for r in report["rows"] if f"{r['symbol']}:{r['id']}" == chosen)
    )
    save("result", report)
    archive.commit()
    # This is a presentation export; archived runs and old flat baseline files remain untouched.
    atomic_bytes(Path("../sourced-strategies-results.json"), (archive.path / "result.json").read_bytes())
    print("Completed immutable run:", archive.run_id, flush=True)


if __name__ == "__main__":
    main()
