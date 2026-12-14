"""Evidence reports use actual local journal verification, never network calls."""
import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from backend.app import paper_noise_capture as evidence
from backend.app.market_journal import MarketJournal

NOW = datetime(2026, 10, 26, 14, tzinfo=timezone.utc)


class Capture:
    def __init__(self, journal, *, discarded=0):
        self.journal = journal
        self.discarded = discarded

    def snapshot(self):
        return {**self.journal.snapshot(), "callback_capture": {
            "enqueued": self.journal.snapshot()["events"] + self.discarded,
            "discarded": self.discarded, "ignored": 0}}


@pytest.fixture
def journal(tmp_path):
    source = tmp_path / "source.py"
    source.write_text("# synthetic fixture\n")
    value = MarketJournal(tmp_path / "runs", symbols=["SOXL"], now=NOW,
        deadline=NOW + timedelta(minutes=1), code_files={"source.py": source}, monotonic_start=100.)
    yield value
    if value.snapshot()["status"] == "RUNNING":
        value.finish("ENGINE_STOPPED", NOW + timedelta(minutes=1), monotonic_seconds=160.)


def sample(journal):
    return journal.record_message({"topic": "trade:us:SOXL", "data": {
        "timestamp": NOW.isoformat(), "price": "42.25", "volume": "1"}}, NOW, 100.)


def finish(journal, reason="DEADLINE"):
    return journal.finish(reason, NOW + timedelta(minutes=1), monotonic_seconds=160.)


def test_normal_deadline_artifact_is_verified_but_coverage_remains_unknown(journal):
    sample(journal)
    finish(journal)
    report = evidence.finish_capture_evidence(Capture(journal))
    assert report["artifact_verified"] is True
    assert report["verification"]["verified"] is True
    assert report["reason"] == "CAPTURE_DEADLINE_COVERAGE_UNPROVEN"
    assert report["evidence_incomplete"] is None
    assert report["messages"] == 1 and report["rejected"] == 0 and report["discarded"] == 0
    assert report["market_feed_complete"] is False and report["execution_verified"] is False


@pytest.mark.parametrize("change", ["delete_seal", "corrupt_seal", "delete_events", "truncate_events", "change_source"])
def test_missing_or_corrupted_artifacts_cannot_reuse_a_success_snapshot(journal, change):
    sample(journal)
    finish(journal)
    if change == "delete_seal":
        (journal.path / "seal.json").unlink()
    elif change == "corrupt_seal":
        (journal.path / "seal.json").write_text('{"PRIVATE_SECRET":"not-a-seal"}')
    elif change == "delete_events":
        (journal.path / "events.jsonl").unlink()
    elif change == "truncate_events":
        raw = (journal.path / "events.jsonl").read_bytes()
        (journal.path / "events.jsonl").write_bytes(raw[:-1])
    else:
        (journal.path / "code/source.py").write_text("# changed\n")
    report = evidence.finish_capture_evidence(Capture(journal))
    assert report["artifact_verified"] is False and report["verification"] is None
    assert "CAPTURE_ARTIFACT_UNVERIFIED" in report["reasons"]
    assert report["evidence_incomplete"] is True
    assert "PRIVATE" not in json.dumps(report)


def test_zero_market_message_deadline_is_incomplete_even_with_verified_seal(journal):
    journal.record_status("CONNECTED", NOW, 100.)
    finish(journal)
    report = evidence.finish_capture_evidence(Capture(journal))
    assert report["artifact_verified"] is True
    assert report["messages"] == 0 and report["evidence_incomplete"] is True
    assert report["reason"] == "CAPTURE_NO_MARKET_SAMPLES"


@pytest.mark.parametrize("reason,status", [("BYTE_LIMIT", "LIMITED"), ("ENGINE_STOPPED", "STOPPED"),
                                           ("IO_ERROR", "FAILED"), ("BACKPRESSURE", "FAILED")])
def test_sealed_partial_or_failed_capture_is_verified_only_as_an_artifact(journal, reason, status):
    sample(journal)
    finish(journal, reason)
    report = evidence.finish_capture_evidence(Capture(journal))
    assert report["status"] == status and report["artifact_verified"] is True
    assert report["evidence_incomplete"] is True
    assert report["market_feed_complete"] is False and report["execution_verified"] is False


def test_discarded_arrivals_are_not_hidden_by_a_valid_complete_seal(journal):
    sample(journal)
    finish(journal)
    report = evidence.finish_capture_evidence(Capture(journal, discarded=2))
    assert report["artifact_verified"] is True and report["discarded"] == 2
    assert report["evidence_incomplete"] is True
    assert "CAPTURE_ARRIVALS_DISCARDED" in report["reasons"]


def test_rejected_market_frame_counts_as_incomplete_observation(journal):
    sample(journal)
    journal.record_message({"topic": "trade:us:SOXL", "data": {}}, NOW, 100.)
    finish(journal)
    report = evidence.finish_capture_evidence(Capture(journal))
    assert report["artifact_verified"] is True and report["rejected"] == 1
    assert report["evidence_incomplete"] is True
    assert "CAPTURE_MARKET_FRAMES_REJECTED" in report["reasons"]


def test_unfinished_capture_is_never_promoted_by_reporter(journal):
    sample(journal)
    report = evidence.finish_capture_evidence(Capture(journal))
    assert report["status"] == "RUNNING" and report["artifact_verified"] is False
    assert report["reason"] == "CAPTURE_NOT_FINISHED" and report["evidence_incomplete"] is True
    assert journal.snapshot()["status"] == "RUNNING"
    assert not (journal.path / "seal.json").exists()


def test_none_is_unavailable_without_verifier_io(monkeypatch):
    def forbidden(_):
        raise AssertionError("verifier should not be called")
    monkeypatch.setattr(evidence, "verify_completed_journal", forbidden)
    report = evidence.finish_capture_evidence(None)
    assert report["reason"] == "CAPTURE_UNAVAILABLE" and report["artifact_verified"] is False
    assert report["evidence_incomplete"] is True


def test_snapshot_failure_is_sanitized():
    class Broken:
        def snapshot(self):
            raise OSError("PRIVATE_PATH_OR_TOKEN")
    report = evidence.finish_capture_evidence(Broken())
    assert report["reason"] == "CAPTURE_SNAPSHOT_FAILED" and "PRIVATE" not in json.dumps(report)


@pytest.mark.parametrize("field,value", [("status", "STOPPED"), ("reason", "ENGINE_STOPPED"),
                                          ("messages", 999), ("events", True), ("sealed", False)])
def test_successful_seal_must_match_current_snapshot(journal, field, value):
    sample(journal)
    finish(journal)
    snapshot = Capture(journal).snapshot()
    snapshot[field] = value
    class Changed:
        def snapshot(self):
            return copy.deepcopy(snapshot)
    report = evidence.finish_capture_evidence(Changed())
    assert report["artifact_verified"] is False
    assert "CAPTURE_ARTIFACT_SNAPSHOT_MISMATCH" in report["reasons"]
    assert report["evidence_incomplete"] is True


def test_boolean_callback_count_is_unknown_not_zero_loss(journal):
    sample(journal)
    finish(journal)
    snapshot = Capture(journal).snapshot()
    snapshot["callback_capture"]["discarded"] = False
    class Changed:
        def snapshot(self):
            return copy.deepcopy(snapshot)
    report = evidence.finish_capture_evidence(Changed())
    assert report["artifact_verified"] is True and report["discarded"] is None
    assert "CAPTURE_CALLBACK_COUNTS_INVALID" in report["reasons"]
    assert report["evidence_incomplete"] is True
