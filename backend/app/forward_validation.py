"""Immutable preregistration and subsequent-session research, never live orders.

This is prospective historical-bar validation, NOT a live paper fill ledger.
Original source snapshots and first finalized sessions are retained for audit.
"""

import hashlib
import json
from datetime import timedelta
from pathlib import Path

import numpy as np

from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp, utcnow
from backend.app.market import NY, calendar
from backend.app.sourced_strategies import prepare, read_daily, read_intraday, replay, sessions

CODE_FILES = (
    "backend/app/forward_validation.py",
    "backend/app/sourced_strategies.py",
    "backend/app/execution.py",
    "backend/app/config.py",
    "backend/app/market.py",
    "backend/app/domain.py",
    "requirements-lock.txt",
)
GATES = dict(
    min_sessions=60,
    min_trades=30,
    min_profit_factor=1.2,
    max_drawdown_pct=5.0,
    bootstrap_samples=2000,
    bootstrap_block_days=5,
    bootstrap_lower_quantile=0.025,
    candidate_count=2,
    minimum_coverage=1.0,
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode(
        "utf-8"
    )


def immutable_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive create: old protocols/results are never silently rewritten.
    with path.open("xb") as out:
        out.write(canonical(value))


def hashes(project):
    return {p: digest((Path(project) / p).read_bytes()) for p in CODE_FILES}


def costs():
    return Settings(
        _env_file=None,
        dry_run=True,
        data_source="demo",
        initial_capital=739.12,
        buy_commission=0.001,
        sell_commission=0.001,
        spread_bps=4,
        slippage_bps=2,
        sec_fee=0.0000206,
        other_fees_per_share=0.000195,
        other_fees_cap=9.79,
        participation_rate=0.01,
    )


def split_signature(raw):
    return raw["chart"]["result"][0].get("events", {}).get("splits", {})


def first_session_after(sealed_at):
    now = timestamp(sealed_at)
    start = now.astimezone(NY).date()
    for session in calendar().sessions_in_range(start.isoformat(), (start + timedelta(days=14)).isoformat()):
        day = str(session.date())
        if calendar().session_open(day).to_pydatetime() > now:
            return day
    raise ValueError("NO_FUTURE_SESSION")


def freeze(project, directory, raw_by_symbol, provenance, *, now=None):
    """Call only after tests. now override is for deterministic unit tests."""
    now = now or utcnow()
    first = first_session_after(iso(now))
    contexts = {}
    for symbol in ("SOXL", "TQQQ"):
        daily_raw, minute_raw = raw_by_symbol[symbol]["1d"], raw_by_symbol[symbol]["5m"]
        daily, dividends = read_daily(daily_raw)
        good, excluded = sessions(read_intraday(minute_raw, symbol, 5), 5)
        before = [
            (d, b)
            for d, b in good
            if d < first
            and calendar().session_close(d).to_pydatetime() < now
            and all(x.volume > 0 for x in b)
        ]
        if len(before) < 14:
            raise ValueError("INSUFFICIENT_WARMUP:" + symbol)
        _, archive = prepare(before, daily, dividends, 5)
        contexts[symbol] = dict(
            seed=archive[-14:],
            splits=split_signature(daily_raw),
            warmup_last_day=before[-1][0],
            warmup_excluded=excluded,
        )
    c = costs()
    protocol = dict(
        version=1,
        sealed_at=iso(now),
        first_eligible_session=first,
        candidates=[dict(symbol=s, strategy="noise_area", exit_mode="intrabar") for s in ("SOXL", "TQQQ")],
        gates=GATES,
        code_hashes=hashes(project),
        warmup=contexts,
        provenance=provenance,
        config=c.public(),
        reference_krw=1000000,
        reference_usdkrw=1352.95,
        purpose="사전 고정된 두 독립 계좌의 앞으로 기간 검증. 주문 체결 실시간 관찰이나 실거래 성과가 아님.",
        selection="두 종목을 각각 검증. 결과를 보고 중간에 후보·조건을 변경하지 않음. 변경하면 새 사전등록 필요.",
        stop_rule="장중 손절 접촉·시가 갭·양쪽 접촉 시 손절 우선의 보수적 OHLC 근사. 호가·체결 지연은 별도 검증.",
        statistical_rule="일별 손익 5일 블록 재표집, 두 후보의 단측 가족 오류율 5%를 고려한 2.5% 하한. 작은 표본·비정상 시장에서는 한계가 있음.",
    )
    immutable_json(Path(directory) / "protocol.json", protocol)
    immutable_json(Path(directory) / "seal.json", dict(protocol_sha256=digest(canonical(protocol))))
    return protocol


def read_protocol(project, directory):
    d = Path(directory)
    raw = (d / "protocol.json").read_bytes()
    protocol = json.loads(raw)
    seal = json.loads((d / "seal.json").read_text())
    if digest(raw) != seal["protocol_sha256"]:
        raise ValueError("PROTOCOL_CHANGED")
    if hashes(project) != protocol["code_hashes"]:
        raise ValueError("STRATEGY_CODE_CHANGED_NEW_COHORT_REQUIRED")
    return protocol


def bootstrap_lower(daily_equity, initial, gates):
    values = np.array([initial, *daily_equity.values()], dtype=float)
    pnl = np.diff(values)
    if len(pnl) < gates["min_sessions"]:
        return None
    rng = np.random.default_rng(4271)
    block = gates["bootstrap_block_days"]
    samples = []
    for _ in range(gates["bootstrap_samples"]):
        starts = rng.integers(0, len(pnl), size=(len(pnl) + block - 1) // block)
        sample = np.concatenate([pnl[(s + np.arange(block)) % len(pnl)] for s in starts])[: len(pnl)]
        samples.append(float(sample.mean()))
    return float(np.quantile(samples, gates["bootstrap_lower_quantile"]))


def assess(result, stressed, count, expected, gates, initial=739.12):
    lower = bootstrap_lower(result["daily_equity"], initial, gates)
    reasons = []
    if count < gates["min_sessions"]:
        reasons.append(f"완료된 새 거래일 {count}/{gates['min_sessions']}")
    if result["trade_count"] < gates["min_trades"]:
        reasons.append(f"완료 거래 {result['trade_count']}/{gates['min_trades']}")
    if count < expected:
        reasons.append(f"관측 누락 {expected - count}일: 누락일 위험 미검증")
    if result["net_pnl"] <= 0:
        reasons.append("비용 차감 이익 미확인")
    if stressed["net_pnl"] <= 0:
        reasons.append("비용 악화 후 이익 미확인")
    if result["profit_factor"] is None or result["profit_factor"] < gates["min_profit_factor"]:
        reasons.append("총이익/총손실 기준 미달")
    if result["max_drawdown_pct"] < -gates["max_drawdown_pct"]:
        reasons.append("최대 낙폭 기준 초과")
    if result["pnl_without_best_day"] <= 0:
        reasons.append("최고 수익 하루 제외 후 이익 미확인")
    if lower is None or lower <= 0:
        reasons.append("일별 평균손익의 통계 하한이 양수로 확인되지 않음")
    if result["open_quantity"] or result["overnight_incidents"]:
        reasons.append("당일 청산 미완료")
    return dict(passed=not reasons, reasons=reasons, bootstrap_lower_daily_usd=lower)


def import_finalized(project, directory, symbol, minute_raw, daily_raw, provenance, *, now=None):
    """Seal first completed session. Revisions remain in raw archive, not old ledger."""
    now = now or utcnow()
    d = Path(directory)
    p = read_protocol(project, d)
    if split_signature(daily_raw) != p["warmup"][symbol]["splits"]:
        raise ValueError("CORPORATE_ACTION_CHANGED_REVIEW_REQUIRED:" + symbol)
    good, excluded = sessions(read_intraday(minute_raw, symbol, 5), 5)
    saved = []
    for day, bars in good:
        if day < p["first_eligible_session"]:
            continue
        # Wait 10 minutes after close before first finalization.
        if calendar().session_close(day).to_pydatetime() + timedelta(minutes=10) > now:
            continue
        if any(b.volume <= 0 for b in bars):
            excluded.append(day)
            continue
        path = d / "sessions" / f"{symbol}-{day}.session.json"
        if path.exists():
            continue
        daily, dividends = read_daily(daily_raw)
        immutable_json(
            path,
            dict(
                symbol=symbol,
                day=day,
                bars=[b.dict() for b in bars],
                daily=[x for x in daily if x["date"] < day],
                dividends={k: v for k, v in dividends.items() if k <= day},
                recorded_at=iso(now),
                provenance=provenance,
            ),
        )
        immutable_json(path.with_suffix(".seal.json"), dict(sha256=digest(path.read_bytes())))
        saved.append(day)
    return dict(saved=saved, excluded=sorted(set(x for x in excluded if x >= p["first_eligible_session"])))


def evaluate(project, directory, *, now=None):
    now = now or utcnow()
    d = Path(directory)
    p = read_protocol(project, d)
    expected = []
    today = now.astimezone(NY).date().isoformat()
    if today >= p["first_eligible_session"]:
        expected = [
            str(x.date())
            for x in calendar().sessions_in_range(p["first_eligible_session"], today)
            if calendar().session_close(str(x.date())).to_pydatetime() + timedelta(minutes=10) <= now
        ]
    report = dict(
        protocol_id=d.name,
        as_of=iso(now),
        sealed_at=p["sealed_at"],
        first_eligible_session=p["first_eligible_session"],
        expected_sessions=len(expected),
        rows=[],
        gates=p["gates"],
        live_ready=False,
        live_blockers=["새 기간 성과 기준 통과 필요", "실시간 시세·주문 지연·재시작 모의 관찰 별도 필요"],
        label="사전등록 후 기간 검증 · 실시간 체결 성과 아님",
    )
    c = Settings(_env_file=None, **p["config"])
    stress = c.model_copy(
        update=dict(buy_commission=0.002, sell_commission=0.002, spread_bps=8, slippage_bps=5)
    )

    def compact(result):
        return {k: v for k, v in result.items() if k not in ("fills", "trades", "curve", "blocks")}

    for candidate in p["candidates"]:
        symbol = candidate["symbol"]
        archive = [
            dict(day=x["day"], moves={int(k): v for k, v in x["moves"].items()})
            for x in p["warmup"][symbol]["seed"]
        ]
        rows = []
        source_hashes = {}
        for path in sorted((d / "sessions").glob(f"{symbol}-*.session.json")):
            seal = json.loads(path.with_suffix(".seal.json").read_text())
            if digest(path.read_bytes()) != seal["sha256"]:
                raise ValueError("SEALED_SESSION_CHANGED")
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["symbol"] != symbol or path.name != f"{symbol}-{record['day']}.session.json":
                raise ValueError("SEALED_SESSION_IDENTITY_CHANGED")
            if record["day"] not in expected:
                continue
            bars = [Bar(**b) for b in record["bars"]]
            if any(b.symbol != symbol or b.volume <= 0 for b in bars):
                raise ValueError("SEALED_SESSION_INVALID_BARS")
            days, excluded = sessions(bars, 5)
            if excluded or len(days) != 1 or days[0][0] != record["day"]:
                raise ValueError("SEALED_SESSION_INCOMPLETE")
            nextrows, archive = prepare(days, record["daily"], record["dividends"], 5, seed=archive)
            rows.extend(nextrows)
            source_hashes[path.name] = digest(path.read_bytes())
        normal = replay(rows, c, candidate["strategy"], exit_mode=candidate["exit_mode"])
        severe = replay(rows, stress, candidate["strategy"], exit_mode=candidate["exit_mode"])
        count = len({r["day"] for r in rows})
        result = dict(
            **candidate,
            sessions=count,
            result=compact(normal),
            stress=compact(severe),
            assessment=assess(normal, severe, count, len(expected), p["gates"], c.initial_capital),
            session_hashes=source_hashes,
        )
        report["rows"].append(result)
    run_id = now.strftime("%Y%m%dT%H%M%S%fZ")
    immutable_json(d / "evaluations" / (run_id + ".json"), report)
    # Disposable view; sealed evidence above remains immutable.
    (d / "latest.json").write_bytes(canonical(report))
    return report
