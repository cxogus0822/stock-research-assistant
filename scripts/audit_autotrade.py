"""Verify sealed research and record readiness. Public data only; never broker orders."""

import argparse
import hashlib
import json
import math
import os
import socket
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from backend.app.forward_validation import evaluate, import_finalized, read_protocol
from backend.app.research_archive import DEFAULT_ROOT, collect_archive
from backend.app.research_readiness import assess_readiness
from scripts.forward_quality import snapshots

PROJECT = Path(__file__).resolve().parents[1]
OUTPUT = PROJECT / "data" / "autotrade-development"
LOCK_PORT = 18979
ERROR_CODES = frozenset({
    "NONFINITE_JSON", "RESEARCH_AUDIT_LOCK_UNAVAILABLE", "INVALID_COHORT_PATH",
    "EVALUATION_TIMEZONE_REQUIRED", "EVALUATION_ARCHIVE_MISMATCH",
    "EVALUATION_PROTOCOL_MISMATCH", "EVALUATION_CANDIDATES_MISMATCH",
    "EVALUATION_SESSION_COUNT_MISMATCH", "INVALID_SESSION_PATH",
    "SESSION_EVIDENCE_CHANGED", "SESSION_IDENTITY_MISMATCH",
    "PUBLIC_COLLECTION_INCOMPLETE", "PROTOCOL_CHANGED_DURING_AUDIT",
    "PROTOCOL_CHANGED", "STRATEGY_CODE_CHANGED_NEW_COHORT_REQUIRED",
    "SEALED_SESSION_CHANGED", "SEALED_SESSION_IDENTITY_CHANGED",
    "SEALED_SESSION_INVALID_BARS", "SEALED_SESSION_INCOMPLETE",
    "PROSPECTIVE_COLLECTION_REQUIRED", "PROSPECTIVE_ALREADY_REGISTERED",
    "PROSPECTIVE_CALENDAR_INCOMPLETE", "PROSPECTIVE_INVALID_PATH",
    "PROSPECTIVE_BASELINE_CHANGED", "PROSPECTIVE_CODE_CHANGED",
    "PROSPECTIVE_REGISTRATION_TOO_LATE", "PROSPECTIVE_PLAN_CHANGED",
    "PROSPECTIVE_PLAN_INVALID", "PROSPECTIVE_DECISION_CHANGED",
    "PROSPECTIVE_EVALUATION_CONFLICT",
})


def utcnow():
    return datetime.now(timezone.utc)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def read_json(path):
    def invalid(_):
        raise ValueError("NONFINITE_JSON")

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("NONFINITE_JSON")
        return number

    return json.loads(Path(path).read_bytes(), parse_constant=invalid, parse_float=finite_float)


@contextmanager
def research_lock():
    # Independent of the broker-token lock; this command never obtains a broker token.
    with socket.socket() as lock:
        try:
            lock.bind(("127.0.0.1", LOCK_PORT))
        except OSError as exc:
            raise ValueError("RESEARCH_AUDIT_LOCK_UNAVAILABLE") from exc
        yield


def active_directory(root):
    root = Path(root).resolve()
    active = read_json(root / "active.json")
    directory = (root / active["cohort"]).resolve()
    if not directory.is_relative_to(root / "cohorts") or directory == root / "cohorts":
        raise ValueError("INVALID_COHORT_PATH")
    return directory


def verify_evaluation(directory, protocol, *, evaluation_path=None):
    """Verify the immutable evaluation and every session it cites before interpreting it."""
    selected = directory / "latest.json" if evaluation_path is None else Path(evaluation_path)
    if evaluation_path is not None and selected.resolve().parent != (directory / "evaluations").resolve():
        raise ValueError("EVALUATION_ARCHIVE_MISMATCH")
    raw = selected.read_bytes()
    report = read_json(selected)
    observed = datetime.fromisoformat(report["as_of"].replace("Z", "+00:00"))
    if observed.tzinfo is None:
        raise ValueError("EVALUATION_TIMEZONE_REQUIRED")
    run_id = observed.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    archived = directory / "evaluations" / (run_id + ".json")
    if archived.read_bytes() != raw:
        raise ValueError("EVALUATION_ARCHIVE_MISMATCH")
    if (report["protocol_id"] != directory.name
            or report["sealed_at"] != protocol["sealed_at"]
            or report["first_eligible_session"] != protocol["first_eligible_session"]):
        raise ValueError("EVALUATION_PROTOCOL_MISMATCH")
    candidates = [(c["symbol"], c["strategy"], c["exit_mode"]) for c in protocol["candidates"]]
    actual = [(r["symbol"], r["strategy"], r["exit_mode"]) for r in report["rows"]]
    if sorted(actual) != sorted(candidates) or len(set(actual)) != len(actual):
        raise ValueError("EVALUATION_CANDIDATES_MISMATCH")
    count = 0
    for row in report["rows"]:
        hashes = row["session_hashes"]
        if type(row["sessions"]) is not int or row["sessions"] != len(hashes):
            raise ValueError("EVALUATION_SESSION_COUNT_MISMATCH")
        for name, expected in hashes.items():
            path = (directory / "sessions" / name).resolve()
            if path.parent != (directory / "sessions").resolve() or not name.endswith(".session.json"):
                raise ValueError("INVALID_SESSION_PATH")
            raw_session = path.read_bytes()
            seal = read_json(path.with_suffix(".seal.json"))
            session = read_json(path)
            if digest(raw_session) != expected or seal["sha256"] != expected:
                raise ValueError("SESSION_EVIDENCE_CHANGED")
            if session["symbol"] != row["symbol"] or name != f"{row['symbol']}-{session['day']}.session.json":
                raise ValueError("SESSION_IDENTITY_MISMATCH")
            count += 1
    return report, {
        "protocol_sha256": digest((directory / "protocol.json").read_bytes()),
        "evaluation_sha256": digest(raw),
        "evaluation_file": str(archived.relative_to(PROJECT)) if archived.is_relative_to(PROJECT) else str(archived),
        "verified_symbol_sessions": count,
    }


def audit(root=DEFAULT_ROOT, *, collect=False, init_prospective=False):
    from backend.app.prospective_research import continue_campaign, initialize

    directory = active_directory(root)
    protocol = read_protocol(PROJECT, directory)  # Check frozen code before any network/write.
    collected = []
    raw, metadata = None, None
    if init_prospective and not collect:
        raise ValueError("PROSPECTIVE_COLLECTION_REQUIRED")
    if collect:
        collected = collect_archive(root)
        if any(r.get("status") != "ok" for r in collected):
            raise ValueError("PUBLIC_COLLECTION_INCOMPLETE")
        now = utcnow()
        raw, metadata = snapshots(root, now)
        for symbol in ("SOXL", "TQQQ"):
            import_finalized(PROJECT, directory, symbol, raw[symbol]["5m"], raw[symbol]["1d"],
                             metadata[symbol], now=now)
        evaluate(PROJECT, directory, now=now)
        if init_prospective:
            initialize(PROJECT, root, raw, metadata, directory)
    report, evidence = verify_evaluation(directory, protocol)
    if read_protocol(PROJECT, directory) != protocol:
        raise ValueError("PROTOCOL_CHANGED_DURING_AUDIT")
    prospective = continue_campaign(PROJECT, root, verify_evaluation=verify_evaluation,
                                    raw=raw, metadata=metadata)
    return {
        "schema_version": 1,
        "status": "ASSESSED",
        "audited_at": utcnow().isoformat(),
        "cohort": directory.name,
        "collected_public_snapshots": len(collected),
        "evidence": evidence,
        "readiness": assess_readiness(protocol, report),
        "prospective": prospective,
        "performance_as_of": report["as_of"],
        "expected_sessions": report["expected_sessions"],
        "performance": [{"symbol": r["symbol"], "sessions": r["sessions"],
                         "return_pct": r["result"]["return_pct"],
                         "trades": r["result"]["trade_count"],
                         "stress_return_pct": r["stress"]["return_pct"]} for r in report["rows"]],
        "live_ready": False,
        "execution_evidence": "NOT_VERIFIED: historical bars do not establish live paper execution quality",
        "label": "공개 과거 시세 검증 · 실시간 모의 운용 및 실거래 승인과 별도",
    }


def save_report(result, output=OUTPUT):
    """Keep every run, including failures. Never display old success as today's result."""
    output = Path(output)
    run = output / "runs" / (utcnow().strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:8])
    run.mkdir(parents=True, exist_ok=False)
    result = dict(result, run=run.name)
    raw = canonical(result)
    with (run / "result.json").open("xb") as handle:
        handle.write(raw)
    with (run / "seal.json").open("xb") as handle:
        handle.write(canonical({"result_sha256": digest(raw)}))
    temp = output / (".latest-" + uuid4().hex + ".tmp")
    try:
        with temp.open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, output / "latest.json")
    finally:
        temp.unlink(missing_ok=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true", help="Collect public Yahoo data; no broker connection")
    parser.add_argument("--init-prospective", action="store_true",
                        help="Register a separate, single future decision window; requires --collect")
    args = parser.parse_args()
    with research_lock():
        try:
            result = audit(collect=args.collect, init_prospective=args.init_prospective)
        except Exception as exc:
            known = str(exc) if isinstance(exc, ValueError) else "RESEARCH_AUDIT_FAILED"
            # Only fixed uppercase codes are allowed into service logs and reports.
            code = known if known in ERROR_CODES else "RESEARCH_AUDIT_FAILED"
            result = {"schema_version": 1, "status": "FAILED", "audited_at": utcnow().isoformat(),
                      "error_code": code, "live_ready": False, "ready_for_review": False}
        saved = save_report(result)
    print(json.dumps(saved, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if saved["status"] == "ASSESSED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
