"""Run and save the signal-path lab without changing any operational strategy."""
import csv
import hashlib
import json
from io import StringIO
from pathlib import Path

from backend.app.backtest import load_csv
from backend.app.cash_first import SYMBOLS, Candidate, daily_from_yahoo, prepare, read_yahoo, simulate
from backend.app.config import Settings
from backend.app.domain import timestamp
from backend.app.market import NY
from backend.app.research_runs import ResearchRun, ResearchRunError, atomic_bytes, latest_run
from backend.app.signal_lab import (
    FILTERS,
    GATE,
    HORIZONS,
    PROFILES,
    SELECTABLE,
    accepted,
    label_event,
    profile_admission,
    select,
    signal_events,
    summary,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_NAMES = (
    "scripts/analyze_signals.py", "scripts/render_signal_lab.py", "scripts/signal_lab_page.html",
    "backend/app/research_runs.py", "backend/app/signal_lab.py", "backend/app/cash_first.py",
    "backend/app/backtest.py", "backend/app/config.py", "backend/app/domain.py", "backend/app/market.py",
    "backend/app/portfolio.py", "backend/app/execution.py", "backend/app/orders.py",
    "backend/app/strategies.py", "backend/app/risk.py", "backend/app/directional.py",
    "backend/app/microstructure.py", "requirements-lock.txt",
)
SOURCE_FILES = {name: PROJECT_ROOT / name for name in SOURCE_NAMES}


def event_csv_bytes(all_events):
    stream = StringIO(newline="")
    keys = ["period","time","pattern","horizon","net_pct","net_usd","mfe_pct","mae_pct","first_barrier",*FILTERS]
    writer = csv.DictWriter(stream, fieldnames=keys, extrasaction="ignore")
    writer.writeheader()
    for period, events in all_events.items():
        for event in events:
            for horizon, outcome in event["outcomes"].items():
                writer.writerow(dict(period=period, time=event["time"], pattern=event["pattern"],
                                     horizon=horizon, **outcome, **event["flags"]))
    return stream.getvalue().encode("utf-8-sig")


def matrix(events):
    out = []
    for pattern in ("breakout","pullback"):
        base = [e for e in events if e["pattern"] == pattern]
        for profile in PROFILES:
            kept = [e for e in base if accepted(e,profile)]
            blocked = [e for e in base if not accepted(e,profile)]
            for h in HORIZONS:
                out.append(dict(pattern=pattern,profile=profile,horizon=h,**summary(kept,h),
                                blocked=summary(blocked,h)))
    return out


def labels(rows,config,events=None):
    events = signal_events(rows,config) if events is None else events
    results = [label_event(e,rows,config) for e in events]
    return [x for x in results if x is not None],len(results)-sum(x is not None for x in results)


def main():
    folder = Path("data/signal-lab")
    # Capture all seven sources once, before parsing, features or any labels.
    raw_inputs = {f"{symbol}-{interval}.json": Path(f"data/cash-first/{symbol}-{interval}.json").read_bytes()
                  for symbol in SYMBOLS for interval in ("5m", "1d")}
    raw_inputs["combined.csv"] = Path("data/asset-comparison/combined.csv").read_bytes()
    archive = ResearchRun(folder, inputs=raw_inputs, code_files=SOURCE_FILES)

    def save(name,obj):
        archive.write_json(f"{name}.json", obj)

    config = Settings(_env_file=None,initial_capital=739.12,data_source="demo")
    stress = config.model_copy(update=dict(buy_commission=.002,sell_commission=.002,spread_bps=8,slippage_bps=5))
    bars,daily = [],{}
    hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in raw_inputs.items()}
    for s in SYMBOLS:
        for tf in ("5m","1d"):
            raw = raw_inputs[f"{s}-{tf}.json"]
            if tf == "5m":
                bars.extend(read_yahoo(json.loads(raw),s))
            else:
                daily[s] = daily_from_yahoo(json.loads(raw))
    raw = raw_inputs["combined.csv"]
    minute_bars = [b for b in load_csv(raw.decode("utf-8"), "toss_rest") if b.symbol in SYMBOLS]
    # The warmup below contains pre-validation history. Earlier CSV rows would
    # otherwise consume a seed containing later observations.
    if any(not "2026-08-24" <= timestamp(b.time).astimezone(NY).date().isoformat() <= "2026-09-21"
           for b in minute_bars):
        raise ResearchRunError("SIGNAL_MINUTE_WINDOW_INVALID")
    protocol = dict(horizons=HORIZONS,filters=FILTERS,profiles=PROFILES,selectable=SELECTABLE,gate=GATE,
                    train=["2026-08-03","2026-08-21"],validation=["2026-08-24","2026-09-21"],
                    hashes=hashes,costs=config.public(),stress_costs=stress.public(),
                    dedup_minutes=30,execution_horizon=15,
                    warning="두 구간 모두 이전 연구에서 관찰한 데이터. 미관찰 성과 또는 수익 확정으로 해석하지 않음.")
    protocol["archive"] = {
        "run_id": archive.run_id, "path": "runs/" + archive.run_id,
        "policy": "입력·코드·규칙·선택·결과·CSV를 실행별 보존. 검사를 통과한 완료 실행만 최신 포인터에 반영.",
        "coverage": "coverage.json의 실제 준비된 날짜 목록을 참조. 기간 끝점까지 모든 거래일을 확보했다는 뜻은 아님.",
        "minute_window": "1분 자료는 2026-08-24..2026-09-21 뉴욕 날짜만 허용. 앞 구간은 지표 초기화에만 사용.",
    }
    save("protocol",protocol)
    rows = prepare(bars,5,daily)
    train_rows = [r for r in rows if "2026-08-03" <= r["day"] <= "2026-08-21"]
    valid_rows = [r for r in rows if "2026-08-24" <= r["day"] <= "2026-09-21"]
    train,excluded = labels(train_rows,config)
    # Reprice exactly the same training signals, retaining their original flags.
    train_stress,_ = labels(train_rows,stress,train)
    lock = select(train,train_stress)
    save("selection-lock",lock)  # No validation outcomes computed above this line.
    print("Frozen selection:",lock["action"],lock["selected"],flush=True)
    valid,excluded_v = labels(valid_rows,config)
    before = [b for b in bars if b.time[:10] < "2026-08-24"]
    _,seed = prepare(before,5,daily,return_state=True)
    exact_rows = prepare(minute_bars,1,daily,seed=seed)
    exact,excluded_m = labels(exact_rows,config)
    save("coverage", {name: {"rows": len(dataset), "days": sorted({row["day"] for row in dataset})}
                      for name, dataset in (("train", train_rows), ("validation", valid_rows), ("minute_check", exact_rows))})
    all_events = {"train":train,"validation":valid,"minute_check":exact}
    report = dict(protocol=protocol,selection=lock,matrix={p:matrix(es) for p,es in all_events.items()},
                  excluded_incomplete=dict(train=excluded,validation=excluded_v,minute_check=excluded_m),
                  minute_sha256=hashlib.sha256(raw).hexdigest(),time_buckets={})
    for p,es in all_events.items():
        save(f"events-{p}",es)
        report["time_buckets"][p] = [dict(pattern=pattern,bucket=bucket,**summary([e for e in es if e["pattern"]==pattern and e["time_bucket"]==bucket]))
                                      for pattern in ("breakout","pullback") for bucket in ("early","late")]
    chosen = lock["selected"]
    candidate = Candidate("signal_lab", "신호 분석에서 고정한 후보", chosen["pattern"]) if chosen else None
    for p,dataset in (("train",train_rows),("validation",valid_rows),("minute_check",exact_rows)):
        allowed_times = ({e["time"] for e in signal_events(dataset,config) if e["pattern"]==chosen["pattern"]}
                         if chosen else None)
        outcome = simulate(dataset,config,candidate,
                           admission_fn=profile_admission(chosen["profile"],config,allowed_times) if chosen else None,
                           max_hold_minutes=15 if chosen else None)
        save(f"account-{p}",outcome)
        report.setdefault("account",{})[p] = {k:v for k,v in outcome.items() if k not in ("curve","fills","trades","decisions")}
    report["promoted_to_engine"] = False
    save("result",report)
    archive.write_bytes("events.csv", event_csv_bytes(all_events))
    for p in all_events:
        print(p,json.dumps([x for x in report["matrix"][p] if x["profile"]=="raw"],ensure_ascii=False),flush=True)
    archive.commit()
    verified = latest_run(folder)
    if verified is None or verified[0] != archive.path:
        raise ResearchRunError("LATEST_RUN_CHANGED_DURING_EXPORT")
    # These are individually atomic presentation copies, not a cross-file
    # transaction. The verified run remains canonical if an export fails.
    atomic_bytes(Path("../signal-lab-results-latest.json"), (verified[0] / "result.json").read_bytes())
    atomic_bytes(Path("../signal-lab-events-latest.csv"), (verified[0] / "events.csv").read_bytes())


if __name__ == "__main__":
    main()
