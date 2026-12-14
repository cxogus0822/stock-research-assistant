"""Fixed-candidate offline selection with explicit cash fallback."""

import hashlib
import json
from pathlib import Path

from backend.app.backtest import load_csv
from backend.app.cash_first import (
    CANDIDATES,
    SYMBOLS,
    daily_from_yahoo,
    manifest,
    prepare,
    read_yahoo,
    rejection,
    select,
    simulate,
)
from backend.app.config import Settings
from backend.app.research_runs import ResearchRun, ResearchRunError, atomic_bytes, latest_run

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_NAMES = (
    "scripts/compare_cash_first.py",
    "backend/app/research_runs.py",
    "backend/app/cash_first.py",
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
SOURCE_FILES = {name: PROJECT_ROOT / name for name in SOURCE_NAMES}


def compact(r):
    return {k: v for k, v in r.items() if k not in ("fills", "trades", "curve", "decisions")}


def main():
    folder = Path("data/cash-first")
    # Capture every source exactly once before parsing or performance work.
    # The bytes saved in this run are the same bytes consumed below.
    raw_inputs = {
        f"{symbol}-{interval}.json": (folder / f"{symbol}-{interval}.json").read_bytes()
        for symbol in SYMBOLS
        for interval in ("5m", "1d")
    }
    raw_inputs["combined.csv"] = Path("data/asset-comparison/combined.csv").read_bytes()
    archive = ResearchRun(folder, inputs=raw_inputs, code_files=SOURCE_FILES)

    def save(name, value):
        archive.write_json(f"{name}.json", value)

    c = Settings(_env_file=None, data_source="demo", initial_capital=739.12)
    stress = c.model_copy(
        update=dict(buy_commission=0.002, sell_commission=0.002, slippage_bps=5, spread_bps=8)
    )
    bars, daily = [], {}
    hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in raw_inputs.items()}
    for s in SYMBOLS:
        for interval in ("5m", "1d"):
            obj = json.loads(raw_inputs[f"{s}-{interval}.json"])
            if interval == "5m":
                bars.extend(read_yahoo(obj, s))
            else:
                daily[s] = daily_from_yahoo(obj)
    protocol = dict(
        **manifest(),
        initial_capital_usd=739.12,
        initial_capital_krw=1000000,
        warmup=["2026-07-27", "2026-07-31"],
        train=["2026-08-03", "2026-08-21"],
        validation=["2026-08-24", "2026-09-21"],
        hashes=hashes,
        costs=c.public(),
        stress_costs=stress.public(),
        warning="최근 한 달은 이전 분석에서 관찰한 자료. 새로운 미관찰 검증이나 미래 성과가 아님.",
    )
    protocol["archive"] = {
        "run_id": archive.run_id,
        "path": "runs/" + archive.run_id,
        "policy": "실행별 원본·규칙·선택·결과 보존. 검증을 마친 완료 실행만 latest.json에 반영.",
    }
    save("protocol", protocol)  # Written before any performance computation.
    features = prepare(bars, 5, daily)
    train_rows = [r for r in features if "2026-08-03" <= r["day"] <= "2026-08-21"]
    validation_rows = [r for r in features if "2026-08-24" <= r["day"] <= "2026-09-21"]
    assert len({r["day"] for r in train_rows}) == 15
    assert len({r["day"] for r in validation_rows}) == 20
    train, stressed = {}, {}
    for candidate in CANDIDATES:
        train[candidate.id] = simulate(train_rows, c, candidate)
        stressed[candidate.id] = simulate(train_rows, stress, candidate)
        save(f"train-{candidate.id}", train[candidate.id])
        save(f"stress-train-{candidate.id}", stressed[candidate.id])
    chosen = select(train, stressed)
    lock = dict(
        selected=chosen,
        selection_window=protocol["train"],
        rejected={x.id: rejection(train[x.id], stressed[x.id]) for x in CANDIDATES},
    )
    save("selection-lock", lock)  # Selection persisted before computing validation results.
    print("Frozen selection:", chosen, flush=True)
    # Reconfirm on our exact one-minute source, with earlier public bars used ONLY
    # to warm up completed 15/60-minute indicators before the validation boundary.
    raw = raw_inputs["combined.csv"]
    one_minute = [b for b in load_csv(raw.decode("utf-8"), "toss_rest") if b.symbol in SYMBOLS]
    # Seed only completed pre-validation frames. No 5m candle is expanded into
    # invented 1m data, and no test-period price enters this warmup state.
    before = [b for b in bars if b.time[:10] < "2026-08-24"]
    _, seed = prepare(before, 5, daily, return_state=True)
    exact = prepare(one_minute, 1, daily, seed=seed)
    exact_days = sorted({r["day"] for r in exact})
    check_rows = exact
    report = dict(
        protocol=protocol,
        selection=lock,
        rows=[],
        one_minute_check_period=[exact_days[0], exact_days[-1]],
        one_minute_sha256=hashlib.sha256(raw).hexdigest(),
    )
    for candidate in CANDIDATES:
        v = simulate(validation_rows, c, candidate)
        vs = simulate(validation_rows, stress, candidate)
        check = simulate(check_rows, c, candidate)
        check_stress = simulate(check_rows, stress, candidate)
        save(f"validation-{candidate.id}", v)
        save(f"stress-validation-{candidate.id}", vs)
        save(f"minute-check-{candidate.id}", check)
        save(f"stress-minute-check-{candidate.id}", check_stress)
        row = dict(
            id=candidate.id,
            label=candidate.label,
            train=compact(train[candidate.id]),
            train_stress=compact(stressed[candidate.id]),
            validation=compact(v),
            validation_stress=compact(vs),
            minute_check=compact(check),
            minute_check_stress=compact(check_stress),
            rejected=lock["rejected"][candidate.id],
        )
        report["rows"].append(row)
        print(
            json.dumps(
                {k: row[k] for k in ("id", "train", "validation", "minute_check", "rejected")},
                ensure_ascii=False,
            ),
            flush=True,
        )
    report["benchmarks"] = {}
    for name, dataset in (
        ("train", train_rows),
        ("validation", validation_rows),
        ("minute_check", check_rows),
    ):
        hold, cash = simulate(dataset, c, hold=True), simulate(dataset, c)
        save(f"{name}-hold", hold)
        save(f"{name}-cash", cash)
        report["benchmarks"][name] = dict(hold=compact(hold), cash=compact(cash))
    report["selected_validation"] = (
        report["benchmarks"]["validation"]["cash"]
        if chosen == "cash"
        else next(r["validation"] for r in report["rows"] if r["id"] == chosen)
    )
    report["promoted_to_engine"] = False
    save("result", report)
    archive.commit()  # Verify inputs, code and all artifacts before publishing.
    verified = latest_run(folder)
    if verified is None or verified[0] != archive.path:
        raise ResearchRunError("LATEST_RUN_CHANGED_DURING_EXPORT")
    # The old baseline JSON and its existing HTML report remain untouched.
    # This explicitly named presentation copy contains only a verified result.
    atomic_bytes(Path("../cash-first-results-latest.json"), (verified[0] / "result.json").read_bytes())


if __name__ == "__main__":
    main()
