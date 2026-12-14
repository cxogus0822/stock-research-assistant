"""Research-only comparison; same capital, fees, sizing and entry risk limits."""

import hashlib
import json
from dataclasses import asdict

from backend.app.backtest import run_backtest
from backend.app.research_candidates import CANDIDATES, make_strategy


def reference_benchmarks(bars, config, target_symbol="SOXL"):
    from collections import defaultdict

    from backend.app.domain import timestamp
    from backend.app.execution import ExecutionModel
    from backend.app.market import NY, regular_bar
    from backend.app.risk import RiskManager

    soxl = sorted((b for b in bars if b.symbol == target_symbol and regular_bar(b)), key=lambda b: b.time)
    groups = defaultdict(list)
    for b in soxl:
        groups[timestamp(b.time).astimezone(NY).date()].append(b)
    rows = [{"id": "cash", "label": "현금 유지", "net_pnl": 0, "return_pct": 0, "fees": 0}]
    for key, label, batches in (
        ("week_hold", "구간 첫 시가 매수·마지막 종가 매도 (야간 보유)", [soxl]),
        ("daily_hold", "매일 시가 매수·종가 매도 (손절 없음)", list(groups.values())),
    ):
        cash, fees = config.initial_capital, 0
        for xs in batches:
            if not xs:
                continue
            q = RiskManager(config).quantity(cash, cash, xs[0].open)
            ex = ExecutionModel(config)
            buy = ex.fill("BUY", q, xs[0].open, xs[0].volume)
            if not buy:
                continue
            sell = ex.fill("SELL", buy.quantity, xs[-1].close, xs[-1].volume)
            if not sell or sell.quantity != buy.quantity:
                raise ValueError("BENCHMARK_VOLUME_INSUFFICIENT")
            cash += (sell.price - buy.price) * buy.quantity - buy.fees - sell.fees
            fees += buy.fees + sell.fees
        rows.append(
            {
                "id": key,
                "label": label,
                "net_pnl": cash - config.initial_capital,
                "return_pct": (cash / config.initial_capital - 1) * 100,
                "fees": fees,
            }
        )
    return rows


def compare_strategies(bars, config, threshold=7, progress=None, *,
                       candidates=CANDIDATES, factory=make_strategy, configure=None):
    rows, runs = [], {}
    for candidate in candidates:
        c = configure(candidate, config) if configure else config.model_copy(
            update={
                "data_source": "demo",
                "paper_execution_mode": "MARKET",
                "paper_exit_policy": candidate.exit_policy,
                "paper_reentry_cooldown_minutes": candidate.cooldown,
                "paper_trailing_pct": config.stop_loss_pct,
            }
        )
        r = run_backtest(bars, c, "multifactor", threshold, strategy_impl=factory(candidate, threshold))
        m = r["metrics"]
        rows.append(
            {
                "id": candidate.id,
                "label": candidate.label,
                "net_pnl": m["net_pnl"],
                "return_pct": m["total_return_pct"],
                "max_drawdown_pct": m["max_drawdown_pct"],
                "trades": m["total_trades"],
                "fees": r["total_fees_including_open"],
                "win_rate": m["win_rate"],
                "open_quantity": r["open_position"]["quantity"],
                "daily_pnl": m["daily_pnl"],
            }
        )
        runs[candidate.id] = r
        if progress:
            progress(rows[-1])
    rows.sort(key=lambda x: (-x["net_pnl"], x["id"]))
    winner = rows[0]["id"]
    candidate_manifest = [asdict(x) for x in candidates]
    manifest_json = json.dumps(candidate_manifest, sort_keys=True, ensure_ascii=True)
    comparison = {
        "results": rows,
        "winner_id": winner,
        "winner_label": rows[0]["label"],
        "manifest": candidate_manifest,
        "manifest_sha256": hashlib.sha256(manifest_json.encode()).hexdigest(),
        "selection_basis": f"같은 구간에서 시험한 {len(candidates)}개 중 비용 차감 수익률 1위 · 미사용 기간 검증 아님",
        "benchmarks": reference_benchmarks(bars, config),
        "assumptions": [
            "모든 후보에 같은 총자금·정수 수량·투자 상한·손절·거래비용 적용. 전액 투자로 수익률을 키우지 않음.",
            "완충 청산과 재진입 대기는 보호 손절·일일 손실·장 종료 청산을 지연시키지 않음.",
            "N분마다 판단 후보는 1분 지표를 N분 간격으로 확인. 완료 N분봉 추세 후보는 N분봉 EMA5/13 사용.",
            "추적 청산은 완료 1분봉 종가 최고값에서 기존 손절 비율만큼 하락하면 청산 신호. 고정 익절 대체.",
            "기존 전략은 수정 전 코드 보존본으로 재현. 후보는 일중 지표 계산을 수정한 버전.",
            "보고된 수익률은 이미 관찰한 구간에서 후보를 선택한 결과. 미래 성과나 전역 최적 전략이 아님.",
            "보유 비교 기준은 같은 초기 투자 상한과 비용을 사용하나 손절·일중 노출·야간 위험이 다름. 시가·종가 체결은 가정.",
        ],
    }
    result = runs[winner]
    result["strategy_comparison"] = comparison
    return result, runs


def compare_advanced(bars, config, threshold=7, progress=None):
    from backend.app.advanced_candidates import ADVANCED_CANDIDATES, configure, make_advanced

    result, runs = compare_strategies(bars, config, threshold, progress,
                                     candidates=ADVANCED_CANDIDATES, factory=make_advanced, configure=configure)
    result["strategy_comparison"]["assumptions"] = [
        "확장 후보 14개를 사전 고정. 이미 관찰한 데이터에서 고른 1위이며 실운용 우위가 아님.",
        "총자금·투자 상한 20%·기본 손절 0.8%·정수 수량·거래비용 동일. 신규 후보 진입은 하루 최대 2회(일부 1회).",
        "완료된 5분봉 및 당일 연속 데이터만 사용. 진입·청산 신호 다음 1분봉 시가에 비용을 반영해 체결.",
        "추세 이탈 청산은 고정 익절을 없애고 두 번 연속 이탈을 확인. 보호 손절과 일일 손실·장 마감 청산은 유지.",
        "넓은 추적 청산은 최고 종가가 실제 매수가 대비 0.8% 상승한 뒤 활성화, 최고 종가에서 1.6% 하락 시 청산.",
        "평균가격 회복 후보의 과거 고점까지 0.6% 여유는 가격 거리 필터이며 예상 수익률 추정이 아님.",
        "공개 ORB·장 후반 모멘텀 아이디어를 SOXL 매수 전용으로 변형. 원문 전략의 성과를 재현한 것이 아님.",
        "야간 보유하지 않음. 단순 보유 기준과 보유 시간·손절 조건이 달라 위험이 동일하지 않음.",
    ]
    return result, runs
