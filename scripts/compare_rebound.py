"""Run a fixed offline comparison; no engine, credentials, or broker calls."""
import json
from pathlib import Path

from backend.app.backtest import load_csv, run_backtest
from backend.app.config import Settings
from backend.app.domain import timestamp
from backend.app.market import NY, calendar
from backend.app.rebound_lab import CONTEXTS, BreakEvenExit, ReboundV1, read_daily
from backend.app.research_runs import ResearchRun
from backend.app.strategies import RuleStrategy

ROOT = Path("data/rebound-lab")
CASES = [
    ("existing", "기존 복합 조건 · 기존 청산", False, False, None),
    ("existing_5_3", "기존 매수 · +5% / −3%", False, True, None),
    ("existing_be_entry", "기존 매수 · 매수가로 본전 이동", False, True, False),
    ("existing_be_cost", "기존 매수 · 비용 반영 본전 이동", False, True, True),
    ("rebound_old_exit", "반등 확인 v1 · 기존 청산", True, False, None),
    ("rebound_be_cost", "반등 확인 v1 · 비용 반영 본전 이동", True, True, True),
]


def main():
    inputs = {"minutes.csv": Path("data/asset-comparison/combined.csv").read_bytes()}
    inputs.update({f"{s}-1d.json": Path(f"data/sourced-study/{s}-1d.json").read_bytes()
                   for s in CONTEXTS})
    names = ["scripts/compare_rebound.py", "backend/app/rebound_lab.py", "backend/app/backtest.py",
             "backend/app/portfolio.py", "backend/app/strategies.py", "backend/app/risk.py",
             "backend/app/config.py", "backend/app/domain.py", "backend/app/market.py",
             "backend/app/execution.py", "backend/app/orders.py", "backend/app/research_runs.py",
             "backend/app/directional.py", "backend/app/microstructure.py", "requirements-lock.txt"]
    archive = ResearchRun(ROOT, inputs=inputs, code_files={n: Path(n) for n in names})
    base = Settings(_env_file=None, data_source="demo", dry_run=True, initial_capital=739.12,
                    paper_execution_mode="MARKET", paper_exit_policy="fixed")
    limitations = [
        "2026-08-24~09-21, 이미 여러 번 관찰한 20거래일을 다시 비교한 탐색 결과입니다. 새 검증 성과가 아닙니다.",
        "공개 강의 예제에서 아이디어를 얻은 자체 반등 규칙이며 원본 Y패턴의 재현이 아닙니다.",
        "매일 전 거래일까지의 일봉만 사용합니다. 일봉 MACD 5/20/5 상향 교차와 앞선 10일 이격도 95 이하, 장중 VWAP·EMA·거래량·시장 흐름을 함께 확인합니다. 공개 예제의 85를 95로 바꾼 것은 사전에 정한 자체 가설입니다.",
        "+3%·+5%·−3%는 완성된 1분봉 종가에서 판단하고 다음 봉 시가에 비용을 반영해 체결합니다. 장중 접촉 주문이나 손실 상한을 보장하지 않습니다.",
        "기존 매수 조건의 매도 신호, 장 종료 청산, 일 손실 제한은 그대로 적용됩니다. 따라서 +5% 전에 청산될 수 있습니다.",
        "각 종목은 독립된 $739.12 가상 계좌입니다. 과거 100만원 환산 기준이며 실제 환전·현재 환율·두 종목 합산 운용을 뜻하지 않습니다.",
        "기본 비용은 매수·매도 각 0.1%, 스프레드 4bp, 편도 슬리피지 2bp 및 기존 매도 부대비용입니다. 악화 조건은 각 0.2%, 8bp, 5bp입니다. 실제 청구액·세금·환전비용은 검증하지 않았습니다.",
        "진입 비중 20%, 거래 위험 예산 0.5%, 하루 손실 기준 2%를 유지합니다. −3% 손절은 위험 예산 때문에 매수 수량이 감소합니다.",
        "최종 잔고는 남은 포지션을 종가 평가하며 강제 청산하지 않습니다. 고정 종목 선택·조정 주가·분봉 체결량 추정의 한계가 있습니다.",
        "현재 연구 모드만 구현됐습니다. 승인형 실시간 모의매매와 실제 주문 연결은 아직 적용하지 않았습니다.",
    ]
    protocol = {"version": "rebound_lab_v1", "cases": CASES, "config": base.public(),
                "limitations": limitations, "selection": "결과로 승자 선정·실시간 활성화 없음",
                "daily_source": "저장된 Yahoo 일봉 close, 당일 및 미래 행 제외",
                "minute_source": "저장된 Toss REST 분봉; 실시간 관측과 구분",
                "sources": ["https://www.youtube.com/watch?v=9TD9aFY2SP8",
                            "https://www.youtube.com/watch?v=7VG7ugLu6qs",
                            "https://drive.google.com/drive/folders/1dXBvUIb_LCiiSfiryuIqd08IMiJIpaZh"]}
    archive.write_json("protocol.json", protocol)
    archive.write_json("selection-lock.json", {"selected": None, "cases": [c[0] for c in CASES],
                                               "rule": "조건 고정, 수익률 확인 후 조정 없음"})
    bars = load_csv(inputs["minutes.csv"].decode("utf-8-sig"), "toss_rest")
    # Compare complete identical minute sessions; missing data must fail instead of filling gaps.
    quality = {}
    for symbol in sorted({s for x in CONTEXTS.values() for s in x} | set(CONTEXTS)):
        xs = [b for b in bars if b.symbol == symbol]
        days = {}
        for b in xs:
            days.setdefault(timestamp(b.time).astimezone(NY).date().isoformat(), []).append(b)
        for day, batch in days.items():
            start, end = calendar().session_open(day), calendar().session_close(day)
            actual = [timestamp(b.time).timestamp() for b in batch]
            expected = list(range(int(start.timestamp()) + 60, int(end.timestamp()) + 1, 60))
            if actual != expected or any(b.volume <= 0 for b in batch):
                raise ValueError(f"INCOMPLETE_MINUTE_SESSION:{symbol}:{day}")
        quality[symbol] = sorted(days)
    if any(ds != quality["SOXL"] for ds in quality.values()):
        raise ValueError("UNEQUAL_COMPARISON_SESSIONS")
    rows, details = [], {}
    for symbol in CONTEXTS:
        daily = read_daily(json.loads(inputs[f"{symbol}-1d.json"]), symbol)
        subset = [b for b in bars if b.symbol in (symbol, *CONTEXTS[symbol])]
        for cid, label, rebound, wider, cost_aware in CASES:
            pair = {}
            for stress in (False, True):
                values = base.public()
                # Construct validated settings, never read account .env.
                values.update(stop_loss_pct=.03 if wider else .008,
                              take_profit_pct=.05 if wider else .016)
                if stress:
                    values.update(buy_commission=.002, sell_commission=.002, spread_bps=8, slippage_bps=5)
                cfg = Settings(_env_file=None, **values)
                strategy = ReboundV1(symbol, daily) if rebound else RuleStrategy(
                    "multifactor", target_symbol=symbol, context_symbols=CONTEXTS[symbol])
                result = run_backtest(subset, cfg, strategy_impl=strategy,
                                      target_symbol=symbol, observe_directional=False,
                                      research_exit=BreakEvenExit(cost_aware) if cost_aware is not None else None)
                # strategy_impl is isolated; registry identity is unchanged in shared portfolio.
                result["experiment_id"] = cid
                result["entry_strategy"] = strategy.name
                result["audit"] = strategy.audit if rebound else None
                pair["stress" if stress else "base"] = result
                archive.write_json(f"{symbol}-{cid}{'-stress' if stress else ''}.json", result)
            metrics = pair["base"]["metrics"]
            rows.append({"symbol": symbol, "id": cid, "label": label, **metrics,
                         "stress_return_pct": pair["stress"]["metrics"]["total_return_pct"],
                         "open_quantity": pair["base"]["open_position"]["quantity"],
                         "audit": pair["base"]["audit"]})
            details[f"{symbol}/{cid}"] = {
                "curve": pair["base"]["curve"][::15] + pair["base"]["curve"][-1:],
                "trades": pair["base"]["trades"],
                "fills": pair["base"]["fills"],
                "open_position": pair["base"]["open_position"],
            }
            print(f"{symbol} {cid}: {metrics['total_return_pct']:.4f}% / {metrics['total_trades']} trades", flush=True)
    result = {"run_id": archive.run_id, "protocol": protocol, "dates": quality["SOXL"],
              "rows": rows, "details": details, "status": "EXPLORATORY_NOT_APPROVED"}
    archive.write_json("result.json", result)
    archive.commit()
    print("Completed immutable rebound lab run: " + archive.run_id)


if __name__ == "__main__":
    main()
