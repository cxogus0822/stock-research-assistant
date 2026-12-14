"""Fixed-horizon orchestration uses synthetic inputs and never a real broker."""

import json
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest

from backend.app import forward_validation as frozen
from backend.app import prospective_research as future
from backend.app.domain import iso, timestamp
from backend.app.research_readiness import assess_readiness, protocol_digest
from scripts.audit_autotrade import verify_evaluation
from tests.test_research_readiness import codes, fixture

NOW = timestamp("2026-09-22T21:00:00+00:00")


def test_future_start_does_not_request_beyond_available_calendar(monkeypatch):
    exchange = future.calendar()
    last = timestamp("2027-04-30T00:00:00+00:00")

    def bounded(start, end):
        assert end <= last.date().isoformat()
        return exchange.sessions_in_range(start, end)

    monkeypatch.setattr(future, "calendar", lambda: SimpleNamespace(
        last_session=last, sessions_in_range=bounded, session_close=exchange.session_close))
    days, cutoff = future.schedule("2026-10-27")
    assert len(days) == 120 and days[0] == "2026-10-27"
    assert timestamp(cutoff) > timestamp(days[-1] + "T00:00:00+00:00")


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    project, root = tmp_path / "project", tmp_path / "research"
    for name in (*frozen.CODE_FILES, *future.REVIEW_FILES):
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("frozen source " + name)
    monkeypatch.setattr(frozen, "hashes", lambda project: {"test-code": "unchanged"})
    monkeypatch.setattr(future, "utcnow", lambda: NOW)
    p = dict(sealed_at=iso(NOW), first_eligible_session="2026-09-23",
             code_hashes=frozen.hashes(project), gates=deepcopy(frozen.GATES),
             candidates=[dict(symbol=s, strategy="noise_area", exit_mode="intrabar") for s in ("SOXL", "TQQQ")],
             config=frozen.costs().public(), reference_krw=1000000, reference_usdkrw=1352.95,
             warmup={s: dict(seed=[dict(day="2026-09-22", moves={5: .01, 30: .02, 120: .03})], splits={})
                     for s in ("SOXL", "TQQQ")})
    baseline = root / "cohorts" / "legacy"

    def freeze(project, directory, raw, meta, now=None):
        frozen.immutable_json(directory / "protocol.json", p)
        frozen.immutable_json(directory / "seal.json", {"protocol_sha256": frozen.digest(frozen.canonical(p))})
        return deepcopy(p)

    freeze(project, baseline, {}, {})
    frozen.immutable_json(root / "active.json", {"cohort": "cohorts/legacy"})
    monkeypatch.setattr(future, "freeze", freeze)
    old = {path: path.read_bytes() for path in root.rglob("*.json")}
    directory = future.initialize(project, root, {}, {}, baseline, now=NOW)
    assert all(path.read_bytes() == raw for path, raw in old.items())
    return project, root, baseline, directory


def test_registration_preserves_legacy_and_freezes_exact_file_bytes(campaign):
    project, root, baseline, directory = campaign
    protocol = frozen.read_protocol(project, directory)
    plan = future.read_plan(project, directory, protocol)
    assert plan["fixed_sessions"] == 120 and plan["decision_looks"] == 1
    assert plan["first_eligible_session"] == "2026-09-23"
    assert plan["protocol_sha256"] == frozen.digest((directory / "protocol.json").read_bytes())
    assert plan["protocol_sha256"] != protocol_digest(protocol)
    assert future.active_directory(root) == directory
    with pytest.raises(ValueError, match="ALREADY_REGISTERED"):
        future.initialize(project, root, {}, {}, baseline, now=NOW + timedelta(days=1))


def test_exact_file_hash_links_readiness_with_integer_seed_keys():
    protocol, report, plan = fixture()
    protocol["warmup"] = {"moves": {5: .01, 30: .02, 120: .03}}
    raw = frozen.canonical(protocol)
    loaded = json.loads(raw)
    plan["protocol_sha256"] = frozen.digest(raw)
    assert "EVALUATION_PLAN_MISMATCH" in codes(assess_readiness(loaded, report, evaluation_plan=plan))
    result = assess_readiness(loaded, report, evaluation_plan=plan, protocol_file_sha256=frozen.digest(raw))
    assert result["ready_for_review"]


@pytest.mark.parametrize("changed", ["plan", "code", "snapshot"])
def test_changed_plan_or_evaluator_is_rejected(campaign, changed):
    project, root, _, directory = campaign
    if changed == "plan":
        path = directory / "plan.json"
    elif changed == "code":
        path = project / future.REVIEW_FILES[0]
    else:
        path = directory / "code" / future.REVIEW_FILES[0]
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="PROSPECTIVE_(PLAN|CODE)_CHANGED"):
        future.continue_campaign(project, root, verify_evaluation=verify_evaluation)


def test_no_old_sessions_are_manufactured_and_final_rejection_cannot_extend(campaign, monkeypatch):
    project, root, _, directory = campaign
    plan = json.loads((directory / "plan.json").read_bytes())
    cutoff = timestamp(plan["decision_cutoff"])
    imported = []
    monkeypatch.setattr(future, "import_finalized", lambda *args, **kwargs: imported.append(kwargs["now"]))
    raw = {symbol: {"5m": {}, "1d": {}} for symbol in ("SOXL", "TQQQ")}
    metadata = {symbol: {} for symbol in raw}
    before = future.continue_campaign(project, root, raw=raw, metadata=metadata,
                                     now=cutoff - timedelta(days=1), verify_evaluation=verify_evaluation)
    assert before["status"] == "OBSERVING" and before["expected_sessions"] < 120
    assert not before["readiness"]["ready_for_review"] and not (directory / "decision").exists()
    final = future.continue_campaign(project, root, raw=raw, metadata=metadata,
                                    now=cutoff + timedelta(days=2), verify_evaluation=verify_evaluation)
    assert final["status"] == "FINAL_NOT_QUALIFIED" and final["expected_sessions"] == 120
    assert final["evaluation_as_of"] == plan["decision_cutoff"]
    assert final["evaluated_at"] != final["evaluation_as_of"]
    assert final["evidence"]["verified_symbol_sessions"] == 0 and not final["live_ready"]
    assert imported[-2:] == [cutoff + timedelta(days=2)] * 2
    count = len(imported)
    decision = directory / "decision" / "result.json"
    original = decision.read_bytes()
    later = future.continue_campaign(project, root, raw=raw, metadata=metadata,
                                    now=cutoff + timedelta(days=60), verify_evaluation=verify_evaluation)
    assert later == final and len(imported) == count
    assert decision.read_bytes() == original
    decision.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="DECISION_CHANGED"):
        future.continue_campaign(project, root, verify_evaluation=verify_evaluation)


def test_missing_campaign_and_precollection_are_explicit(campaign, tmp_path):
    assert future.continue_campaign(tmp_path, tmp_path, verify_evaluation=verify_evaluation)["status"] == "NOT_REGISTERED"
    project, root, _, _ = campaign
    pending = future.continue_campaign(project, root, verify_evaluation=verify_evaluation)
    assert pending["status"] == "AWAITING_COLLECTION" and not pending["live_ready"]


@pytest.mark.parametrize("latest_state", ["valid", "missing", "stale"])
def test_interrupted_final_evaluation_is_reused_without_recalculation(campaign, monkeypatch, latest_state):
    project, root, _, directory = campaign
    plan = json.loads((directory / "plan.json").read_bytes())
    cutoff = timestamp(plan["decision_cutoff"])
    frozen.evaluate(project, directory, now=cutoff)
    if latest_state == "missing":
        (directory / "latest.json").unlink()
    elif latest_state == "stale":
        (directory / "latest.json").write_text('{"stale":true}')
    monkeypatch.setattr(future, "evaluate", lambda *a, **kw: pytest.fail("Must reuse sealed fixed-window result"))
    monkeypatch.setattr(future, "import_finalized", lambda *a, **kw: pytest.fail("New source cannot affect final recovery"))
    raw = {symbol: {"5m": {}, "1d": {}} for symbol in ("SOXL", "TQQQ")}
    result = future.continue_campaign(project, root, verify_evaluation=verify_evaluation,
                                     raw=raw, metadata={s: {} for s in raw}, now=cutoff + timedelta(days=1))
    assert result["status"] == "FINAL_NOT_QUALIFIED"


def test_interrupted_decision_publication_never_exposes_an_unsealed_result(campaign, monkeypatch):
    project, root, _, directory = campaign
    plan = json.loads((directory / "plan.json").read_bytes())
    cutoff = timestamp(plan["decision_cutoff"])
    monkeypatch.setattr(future, "import_finalized", lambda *a, **kw: None)
    raw = {symbol: {"5m": {}, "1d": {}} for symbol in ("SOXL", "TQQQ")}
    original_rename = future.os.rename

    def crash(*args):
        raise OSError("simulated interruption before publishing decision")

    monkeypatch.setattr(future.os, "rename", crash)
    with pytest.raises(OSError, match="simulated interruption"):
        future.continue_campaign(project, root, verify_evaluation=verify_evaluation,
                                 raw=raw, metadata={s: {} for s in raw}, now=cutoff)
    assert not (directory / "decision").exists()
    monkeypatch.setattr(future.os, "rename", original_rename)
    monkeypatch.setattr(future, "evaluate", lambda *a, **kw: pytest.fail("No reevaluation after interruption"))
    result = future.continue_campaign(project, root, verify_evaluation=verify_evaluation,
                                     raw=raw, metadata={s: {} for s in raw}, now=cutoff + timedelta(days=1))
    assert result["status"] == "FINAL_NOT_QUALIFIED"
    assert (directory / "decision" / "seal.json").exists()


def test_registration_crossing_open_does_not_publish_pointer(campaign, monkeypatch):
    project, root, baseline, _ = campaign
    (root / future.POINTER).unlink()
    monkeypatch.setattr(future, "utcnow", lambda: timestamp("2026-09-23T13:30:00+00:00"))
    with pytest.raises(ValueError, match="REGISTRATION_TOO_LATE"):
        future.initialize(project, root, {}, {}, baseline, now=NOW + timedelta(seconds=1))
    assert not (root / future.POINTER).exists()
