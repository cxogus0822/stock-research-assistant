"""A single future decision window, separate from the legacy diagnostic cohort."""

import json
import os
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

from backend.app.domain import iso, timestamp, utcnow
from backend.app.forward_validation import (
    CODE_FILES,
    digest,
    evaluate,
    freeze,
    immutable_json,
    import_finalized,
    read_protocol,
)
from backend.app.market import calendar
from backend.app.research_readiness import assess_readiness

HORIZON = 120
POINTER = "prospective-active.json"
REVIEW_FILES = ("backend/app/research_readiness.py", "backend/app/prospective_research.py",
                "scripts/audit_autotrade.py")


def code_hashes(project):
    return {name: digest((Path(project) / name).read_bytes()) for name in (*CODE_FILES, *REVIEW_FILES)}


def schedule(first):
    exchange = calendar()
    # The provider's default calendar ends one year from today. A first session
    # tomorrow plus 365 days can exceed it even though 120 sessions are present.
    end = min(date.fromisoformat(first) + timedelta(days=365), exchange.last_session.date())
    days = [str(d.date()) for d in exchange.sessions_in_range(first, end.isoformat())][:HORIZON]
    if len(days) != HORIZON:
        raise ValueError("PROSPECTIVE_CALENDAR_INCOMPLETE")
    cutoff = exchange.session_close(days[-1]).to_pydatetime() + timedelta(minutes=10)
    return days, iso(cutoff)


def active_directory(root):
    root = Path(root).resolve()
    pointer = root / POINTER
    if not pointer.exists():
        return None
    directory = (root / json.loads(pointer.read_bytes())["cohort"]).resolve()
    if directory.parent != root / "cohorts" or not directory.name.startswith("prospective-"):
        raise ValueError("PROSPECTIVE_INVALID_PATH")
    return directory


def initialize(project, root, raw, metadata, baseline_directory, *, now=None):
    """One campaign only. A failed decision never authorizes another automatic try."""
    now = now or utcnow()
    root, project = Path(root).resolve(), Path(project).resolve()
    if (root / POINTER).exists():
        raise ValueError("PROSPECTIVE_ALREADY_REGISTERED")
    baseline = read_protocol(project, baseline_directory)
    directory = root / "cohorts" / ("prospective-" + now.strftime("%Y%m%dT%H%M%S%fZ"))
    protocol = freeze(project, directory, raw, metadata, now=now)
    for key in ("candidates", "gates", "config", "reference_krw", "reference_usdkrw"):
        if protocol[key] != baseline[key]:
            raise ValueError("PROSPECTIVE_BASELINE_CHANGED")
    days, cutoff = schedule(protocol["first_eligible_session"])
    hashes = code_hashes(project)
    for name, expected in hashes.items():
        destination = directory / "code" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        data = (project / name).read_bytes()
        if digest(data) != expected:
            raise ValueError("PROSPECTIVE_CODE_CHANGED")
        with destination.open("xb") as handle:
            handle.write(data)
    # Use the actual saved bytes, including the original integer seed-key order.
    plan = dict(schema_version=1, sealed_at=iso(now), fixed_sessions=HORIZON,
                candidate_count=2, decision_looks=1, first_eligible_session=days[0],
                protocol_sha256=digest((directory / "protocol.json").read_bytes()),
                session_dates=days, decision_cutoff=cutoff, code_sha256=hashes,
                baseline_cohort=Path(baseline_directory).name,
                baseline_protocol_sha256=digest((Path(baseline_directory) / "protocol.json").read_bytes()),
                purpose="한 번의 미래 기간 평가. 이전 성과는 포함하지 않으며 이전 시세는 준비 자료로만 사용.",
                stop_rule="120거래일 최종 평가. 거래 부족·손실·기준 미달은 부결. 자동 연장·재시작 없음.",
                capital_scope="100만원 환산의 두 독립 연구 계좌 비교. 합산 200만원 실투자 또는 배분 계획 아님.",
                currency_note="기존 연구와 같은 고정 참조 환율이며 현재 환율·환전 비용·세후 원화 수익 아님.",
                live_ready=False)
    immutable_json(directory / "plan.json", plan)
    immutable_json(directory / "plan.seal.json", {"sha256": digest((directory / "plan.json").read_bytes())})
    if utcnow() >= calendar().session_open(days[0]).to_pydatetime():
        raise ValueError("PROSPECTIVE_REGISTRATION_TOO_LATE")
    read_plan(project, directory, read_protocol(project, directory))
    # Exclusive creation preserves the old active.json and prevents implicit retries.
    immutable_json(root / POINTER, {"cohort": str(directory.relative_to(root)), "created_at": iso(now)})
    return directory


def read_plan(project, directory, protocol):
    directory, project = Path(directory), Path(project)
    raw = (directory / "plan.json").read_bytes()
    plan = json.loads(raw)
    seal = json.loads((directory / "plan.seal.json").read_bytes())
    if digest(raw) != seal["sha256"]:
        raise ValueError("PROSPECTIVE_PLAN_CHANGED")
    days, cutoff = schedule(protocol["first_eligible_session"])
    if (type(plan.get("fixed_sessions")) is not int or plan["fixed_sessions"] != HORIZON
            or type(plan.get("candidate_count")) is not int or plan["candidate_count"] != 2
            or type(plan.get("decision_looks")) is not int or plan["decision_looks"] != 1
            or plan.get("session_dates") != days or plan.get("decision_cutoff") != cutoff
            or plan.get("first_eligible_session") != protocol["first_eligible_session"]
            or plan.get("protocol_sha256") != digest((directory / "protocol.json").read_bytes())
            or timestamp(plan["sealed_at"]) != timestamp(protocol["sealed_at"])
            or timestamp(plan["sealed_at"]) >= calendar().session_open(days[0]).to_pydatetime()):
        raise ValueError("PROSPECTIVE_PLAN_INVALID")
    expected = code_hashes(project)
    if plan.get("code_sha256") != expected:
        raise ValueError("PROSPECTIVE_CODE_CHANGED")
    for name, value in expected.items():
        if digest((directory / "code" / name).read_bytes()) != value:
            raise ValueError("PROSPECTIVE_CODE_CHANGED")
    return plan


def continue_campaign(project, root, *, verify_evaluation, raw=None, metadata=None, now=None):
    now = now or utcnow()
    directory = active_directory(root)
    if directory is None:
        return {"status": "NOT_REGISTERED", "live_ready": False}
    protocol = read_protocol(project, directory)
    plan = read_plan(project, directory, protocol)
    decision = directory / "decision" / "result.json"
    plan_hash = digest((directory / "plan.json").read_bytes())
    cutoff = timestamp(plan["decision_cutoff"])
    final_archive = directory / "evaluations" / (cutoff.strftime("%Y%m%dT%H%M%S%fZ") + ".json")
    if decision.exists():
        decision_raw = decision.read_bytes()
        result = json.loads(decision_raw)
        seal = json.loads((decision.parent / "seal.json").read_bytes())
        if (digest(decision_raw) != seal["sha256"] or result["plan_sha256"] != plan_hash
                or result["evaluation_as_of"] != plan["decision_cutoff"]):
            raise ValueError("PROSPECTIVE_DECISION_CHANGED")
        _, evidence = verify_evaluation(directory, protocol, evaluation_path=final_archive)
        if evidence != result["evidence"]:
            raise ValueError("PROSPECTIVE_DECISION_CHANGED")
        return result
    effective = min(now, cutoff)
    final = now >= cutoff and (raw is not None or final_archive.exists())
    recovering = final and final_archive.exists()
    if raw is not None and not recovering:
        for symbol in ("SOXL", "TQQQ"):
            import_finalized(project, directory, symbol, raw[symbol]["5m"], raw[symbol]["1d"],
                             metadata[symbol], now=now)
    elif not recovering and not (directory / "latest.json").exists():
        return {"status": "AWAITING_COLLECTION", "cohort": directory.name,
                "first_eligible_session": plan["first_eligible_session"],
                "decision_cutoff": plan["decision_cutoff"], "live_ready": False}
    if raw is not None or recovering:
        evaluation_file = directory / "evaluations" / (effective.strftime("%Y%m%dT%H%M%S%fZ") + ".json")
        if evaluation_file.exists():
            # Recovery after evaluation was sealed but before decision was written.
            if not final:
                raise ValueError("PROSPECTIVE_EVALUATION_CONFLICT")
            # Verify the immutable evaluation directly. latest.json is disposable
            # and may be stale or absent after interruption between the two writes.
            verify_evaluation(directory, protocol, evaluation_path=evaluation_file)
            temp = directory / (".latest-" + uuid4().hex)
            with temp.open("xb") as handle:
                handle.write(evaluation_file.read_bytes())
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, directory / "latest.json")
        else:
            evaluate(project, directory, now=effective)
    report, evidence = verify_evaluation(directory, protocol)
    readiness = assess_readiness(protocol, report, evaluation_plan=plan,
                                 protocol_file_sha256=plan["protocol_sha256"])
    if not final:
        readiness["ready_for_review"] = False
    if final and (report["expected_sessions"] != HORIZON or report["as_of"] != plan["decision_cutoff"]):
        raise ValueError("PROSPECTIVE_EVALUATION_CONFLICT")
    result = dict(schema_version=1, status=("FINAL_REVIEW_CANDIDATE" if readiness["ready_for_review"]
                                          else "FINAL_NOT_QUALIFIED") if final else "OBSERVING",
                  cohort=directory.name, evaluated_at=iso(now), evaluation_as_of=report["as_of"],
                  first_eligible_session=plan["first_eligible_session"],
                  decision_cutoff=plan["decision_cutoff"], fixed_sessions=HORIZON,
                  expected_sessions=report["expected_sessions"], plan_sha256=plan_hash,
                  evidence=evidence, readiness=readiness, live_ready=False,
                  reference_krw=protocol["reference_krw"], reference_usdkrw=protocol["reference_usdkrw"],
                  label="고정된 미래 기간 연구 · 실시간 모의 체결 및 원화 실수익 검증 아님")
    if read_plan(project, directory, read_protocol(project, directory)) != plan:
        raise ValueError("PROSPECTIVE_PLAN_CHANGED")
    if final:
        # Publish both files together, so an interrupted seal cannot leave an
        # apparently finished decision which every subsequent run must reject.
        stage = directory / (".decision-" + uuid4().hex)
        immutable_json(stage / "result.json", result)
        immutable_json(stage / "seal.json", {"sha256": digest((stage / "result.json").read_bytes())})
        for path in stage.iterdir():
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
        os.rename(stage, decision.parent)
    return result
