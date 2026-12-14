"""Explain zero-entry rebound runs without changing or selecting their trading rules."""
import json
from collections import Counter, defaultdict
from pathlib import Path

from backend.app.backtest import load_csv
from backend.app.config import Settings
from backend.app.domain import timestamp
from backend.app.market import NY
from backend.app.portfolio import PaperPortfolio
from backend.app.rebound_lab import CONTEXTS, ReboundV1, read_daily
from backend.app.research_runs import ResearchRun, latest_run


def main():
    path, manifest = latest_run(Path("data/rebound-lab"))
    raw = (path / "result.json").read_bytes()
    report = json.loads(raw)
    inputs = {"parent-result.json": raw, "parent-manifest.json": (path / "manifest.json").read_bytes()}
    inputs.update({name: (path / "inputs" / name).read_bytes() for name in manifest["inputs"]})
    names = ["scripts/audit_rebound.py", "backend/app/backtest.py", "backend/app/rebound_lab.py",
             "backend/app/strategies.py", "backend/app/config.py", "backend/app/risk.py",
             "backend/app/portfolio.py", "backend/app/domain.py", "backend/app/market.py",
             "backend/app/execution.py", "backend/app/orders.py", "backend/app/research_runs.py",
             "backend/app/directional.py", "backend/app/microstructure.py", "requirements-lock.txt"]
    archive = ResearchRun(Path("data/rebound-lab/entry-audit"), inputs=inputs,
                          code_files={n: Path(n) for n in names})
    archive.write_json("protocol.json", {"parent_run": report["run_id"],
                       "purpose": "거래 0건인 새 반등 조합의 후보 가격·주문 차단 이유만 확인. 전략·성과 수정 없음."})
    archive.write_json("selection-lock.json", {"selected": None})
    bars = load_csv(inputs["minutes.csv"].decode("utf-8-sig"), "toss_rest")
    groups = defaultdict(list)
    for b in bars:
        groups[b.time].append(b)
    output = {}
    for row in report["rows"]:
        if not row["id"].startswith("rebound") or row["total_trades"] or row["open_quantity"]:
            continue
        symbol, cid = row["symbol"], row["id"]
        original = json.loads((path / f"{symbol}-{cid}.json").read_bytes())
        if original["orders"] or original["fills"]:
            continue  # No-position audit is invalid once an order was submitted.
        cfg = Settings(_env_file=None, **original["config"])
        p = PaperPortfolio(cfg, symbol=symbol, observe_directional=False)
        strategy = ReboundV1(symbol, read_daily(json.loads(inputs[f"{symbol}-1d.json"]), symbol))
        history = {s: [] for s in (symbol, *CONTEXTS[symbol])}
        counts, prices, quantities = Counter(), [], []
        for t, batch in sorted(groups.items()):
            for b in batch:
                if b.symbol in history:
                    history[b.symbol] = (history[b.symbol] + [b])[-900:]
            b = next(x for x in batch if x.symbol == symbol)
            day = timestamp(t).astimezone(NY).date().isoformat()
            if not strategy.daily_gate(day)["eligible"]:
                continue
            signal = strategy.generate_signal(history)
            if signal.signal != "BUY":
                continue
            p.roll_day(timestamp(t), b.open)
            q = p.risk.quantity(cfg.initial_capital, cfg.initial_capital, b.close, 0)
            block = p.risk.check(p.s, b.close, timestamp(t), t, True, q, False)
            if block is None:
                raise ValueError("ZERO_ENTRY_AUDIT_DISAGREES_WITH_REPLAY")
            counts["ZERO_RISK_OR_CASH_QUANTITY" if q == 0 else block] += 1
            prices.append(b.close)
            quantities.append(q)
        if len(prices) != original["audit"]["candidate_bars"]:
            raise ValueError("AUDIT_CANDIDATE_COUNT_MISMATCH")
        output[f"{symbol}/{cid}"] = {
            "candidate_bars": len(prices), "blocks": dict(counts),
            "min_candidate_price": min(prices) if prices else None,
            "max_candidate_price": max(prices) if prices else None,
            "max_quantity": max(quantities) if quantities else 0,
            "risk_budget_usd": cfg.initial_capital * cfg.max_risk_per_trade,
        }
    result = {"parent_run": report["run_id"], "zero_entry_audit": output}
    archive.write_json("result.json", result)
    archive.commit()
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
