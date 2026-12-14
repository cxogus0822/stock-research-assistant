"""Archive prefix-vs-full-session parity on already-observed frozen 5m inputs.

Offline diagnostic only. Later-received historical snapshots do not prove
real-time availability, fills, profitability, or prospective observation days.
"""
import argparse
import json
from collections import Counter
from pathlib import Path

from backend.app.domain import Bar, timestamp
from backend.app.forward_validation import CODE_FILES, hashes
from backend.app.market import calendar
from backend.app.research_runs import ResearchRun, digest, json_bytes
from backend.app.runtime_noise_area import (
    VERSION,
    append_completed_session,
    build_row,
    normalize_seed,
)
from backend.app.sourced_strategies import entry, prepare, sessions

PROJECT = Path(__file__).resolve().parents[1]
DEFAULT_COHORT = PROJECT / "data/research-forward/cohorts/20260923T113410709353Z"


def validate_session(record, seed):
    """Compare every observed prefix; never substitute a synthetic daily receipt."""
    day, symbol = record["day"], record["symbol"]
    bars = [Bar(**raw) for raw in record["bars"]]
    days, excluded = sessions(bars, 5)
    if (symbol not in {"SOXL", "TQQQ"} or excluded or len(days) != 1 or days[0][0] != day
            or any(bar.symbol != symbol or bar.volume <= 0 for bar in bars)):
        raise ValueError("PARITY_SESSION_INVALID")
    reference, reference_archive = prepare(
        days, record["daily"], record["dividends"], 5, seed=seed)
    start, end = calendar().session_open(day).to_pydatetime(), calendar().session_close(day).to_pydatetime()
    receipt = record["provenance"]["1d"]["received_at"]
    as_of = record["recorded_at"]
    if timestamp(as_of) < end:
        raise ValueError("PARITY_SESSION_NOT_FINALIZED")
    comparisons = []
    for count, expected in enumerate(reference, 1):
        actual = build_row(
            day, bars[:count], seed, record["daily"], record["dividends"], symbol=symbol, interval=5,
            as_of=as_of, opening=start, closing=end, daily_received_at=receipt)
        if actual != expected:
            raise ValueError("PREFIX_ROW_MISMATCH")
        reason, support = entry(actual, "noise_area")
        comparisons.append(dict(time=actual["bar"].time, minute=actual["minute"],
                                upper=actual["upper"], vwap=actual["vwap"],
                                has_next=actual["has_next"], next_open_is_last=actual["next_open_is_last"],
                                entry_condition=reason, support=support))
    next_seed = append_completed_session(
        seed, day, bars, as_of=as_of, opening=start, closing=end, symbol=symbol, interval=5)
    if next_seed != reference_archive[-14:]:
        raise ValueError("COMPLETED_ARCHIVE_MISMATCH")
    return comparisons, next_seed


def run_validation(project, cohort, output):
    project, cohort = Path(project), Path(cohort)
    paths = ["protocol.json", "seal.json"]
    paths += [str(path.relative_to(cohort)) for path in sorted((cohort / "sessions").glob("*.session.json"))]
    paths += [str(path.relative_to(cohort)) for path in sorted((cohort / "sessions").glob("*.session.seal.json"))]
    inputs = {name: (cohort / name).read_bytes() for name in paths}
    protocol = json.loads(inputs["protocol.json"])
    if digest(inputs["protocol.json"]) != json.loads(inputs["seal.json"])["protocol_sha256"]:
        raise ValueError("PARITY_PROTOCOL_CHANGED")
    if hashes(project) != protocol["code_hashes"]:
        raise ValueError("PARITY_FROZEN_CODE_CHANGED")
    code_names = (*CODE_FILES, "backend/app/runtime_noise_area.py",
                  "backend/app/research_runs.py", "scripts/validate_noise_runtime.py")
    archive = ResearchRun(Path(output), inputs=inputs,
                          code_files={name: project / name for name in code_names})
    archive.write_json("protocol.json", dict(
        version=1, adapter_version=VERSION, source_cohort=cohort.name,
        label="이미 관찰한 5분 자료의 전체 세션/완성 prefix 규칙 대조",
        independent_holdout=False, realtime_observation=False, performance_test=False,
        protocol_sha256=digest(inputs["protocol.json"]),
        limitations=[
            "Daily receipt and recorded_at are the actual later archive timestamps.",
            "Prefix equality checks arithmetic and clock flags, not historical point-in-time availability.",
            "No fills, real-time sessions, profitability or research promotion are inferred.",
            "Price adjustment basis is inherited from the sealed historical input, not newly attested.",
        ]))
    archive.write_json("selection-lock.json", dict(selected=None, promotion_allowed=False,
                                                  reason="Diagnostic only; frozen candidates unchanged."))
    summaries = []
    for symbol in ("SOXL", "TQQQ"):
        seed = normalize_seed(protocol["warmup"][symbol]["seed"], before_day=protocol["first_eligible_session"])
        names = sorted(name for name in inputs if name.startswith("sessions/" + symbol + "-")
                       and name.endswith(".session.json"))
        if not names:
            raise ValueError("PARITY_SESSIONS_REQUIRED")
        for name in names:
            raw = inputs[name]
            seal_name = name.removesuffix(".json") + ".seal.json"
            if digest(raw) != json.loads(inputs[seal_name])["sha256"]:
                raise ValueError("PARITY_SESSION_CHANGED")
            record = json.loads(raw)
            if (name != f"sessions/{symbol}-{record['day']}.session.json"
                    or record["symbol"] != symbol or record["day"] < protocol["first_eligible_session"]):
                raise ValueError("PARITY_SESSION_IDENTITY_CHANGED")
            prior_hash = digest(json_bytes(seed))
            comparisons, seed = validate_session(record, seed)
            archive.write_json(f"comparisons/{symbol}-{record['day']}.json", comparisons)
            summaries.append(dict(symbol=symbol, day=record["day"], prefixes=len(comparisons), matched=True,
                                  input_sha256=digest(raw), prior_seed_sha256=prior_hash,
                                  next_seed_sha256=digest(json_bytes(seed)),
                                  entry_conditions=dict(Counter(row["entry_condition"] for row in comparisons))))
        print(json.dumps({"symbol": symbol, "sessions": len(names), "parity": "matched"}), flush=True)
    result = dict(adapter_version=VERSION, source_cohort=cohort.name, passed=True,
                  symbol_sessions=len(summaries), distinct_sessions=len({row["day"] for row in summaries}),
                  prefixes=sum(row["prefixes"] for row in summaries), rows=summaries,
                  counts_as_realtime_sessions=0, counts_as_new_profitability_evidence=False,
                  live_ready=False)
    archive.write_json("result.json", result)
    pointer = archive.commit()
    return {**pointer, "prefixes": result["prefixes"], "distinct_sessions": result["distinct_sessions"],
            "symbol_sessions": result["symbol_sessions"], "live_ready": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cohort", type=Path, default=DEFAULT_COHORT)
    parser.add_argument("--output", type=Path, default=PROJECT / "data/noise-runtime-validation")
    args = parser.parse_args()
    print(json.dumps(run_validation(PROJECT, args.cohort, args.output), ensure_ascii=False))


if __name__ == "__main__":
    main()

