"""Research evidence failures must never reuse an old success or contact a broker."""

import json
from contextlib import nullcontext

import pytest

from scripts import audit_autotrade as audit


@pytest.fixture
def evidence(tmp_path):
    directory = tmp_path / "cohorts" / "test-cohort"
    (directory / "evaluations").mkdir(parents=True)
    (directory / "sessions").mkdir()
    candidate = dict(symbol="SOXL", strategy="noise_area", exit_mode="intrabar")
    protocol = dict(sealed_at="2026-09-22T12:00:00+00:00", first_eligible_session="2026-09-23",
                    candidates=[candidate])
    (directory / "protocol.json").write_bytes(audit.canonical(protocol))
    session = directory / "sessions" / "SOXL-2026-09-23.session.json"
    raw = audit.canonical(dict(symbol="SOXL", day="2026-09-23", bars=[]))
    session.write_bytes(raw)
    session.with_suffix(".seal.json").write_bytes(audit.canonical(dict(sha256=audit.digest(raw))))
    report = dict(protocol_id=directory.name, sealed_at=protocol["sealed_at"],
                  first_eligible_session=protocol["first_eligible_session"],
                  as_of="2026-09-24T12:00:00+00:00",
                  rows=[dict(**candidate, sessions=1, session_hashes={session.name: audit.digest(raw)})])
    publish(directory, report)
    return directory, protocol, report, session


def publish(directory, report):
    raw = audit.canonical(report)
    (directory / "latest.json").write_bytes(raw)
    (directory / "evaluations" / "20260924T120000000000Z.json").write_bytes(raw)


def test_sealed_evaluation_is_checked_against_session_bytes(evidence):
    directory, protocol, report, session = evidence
    actual, provenance = audit.verify_evaluation(directory, protocol)
    assert actual == report and provenance["verified_symbol_sessions"] == 1
    session.write_bytes(session.read_bytes() + b" ")
    with pytest.raises(ValueError, match="SESSION_EVIDENCE_CHANGED"):
        audit.verify_evaluation(directory, protocol)


def test_latest_view_cannot_replace_immutable_evaluation(evidence):
    directory, protocol, report, _ = evidence
    report["rows"][0]["sessions"] = 60
    (directory / "latest.json").write_bytes(audit.canonical(report))
    with pytest.raises(ValueError, match="EVALUATION_ARCHIVE_MISMATCH"):
        audit.verify_evaluation(directory, protocol)


def test_missing_immutable_evaluation_is_not_accepted(evidence):
    directory, protocol, _, _ = evidence
    (directory / "evaluations" / "20260924T120000000000Z.json").unlink()
    with pytest.raises(FileNotFoundError):
        audit.verify_evaluation(directory, protocol)


@pytest.mark.parametrize("alter,code", [
    (lambda r: r.update(protocol_id="other"), "EVALUATION_PROTOCOL_MISMATCH"),
    (lambda r: r["rows"].append(dict(r["rows"][0])), "EVALUATION_CANDIDATES_MISMATCH"),
    (lambda r: r["rows"][0].update(sessions=2), "EVALUATION_SESSION_COUNT_MISMATCH"),
    (lambda r: r["rows"][0].update(sessions=True), "EVALUATION_SESSION_COUNT_MISMATCH"),
    (lambda r: r["rows"][0].update(session_hashes={"../escape.session.json": "a" * 64}), "INVALID_SESSION_PATH"),
])
def test_evidence_identity_count_and_path_are_checked(evidence, alter, code):
    directory, protocol, report, _ = evidence
    alter(report)
    publish(directory, report)
    with pytest.raises(ValueError, match=code):
        audit.verify_evaluation(directory, protocol)


def test_active_pointer_cannot_escape_cohort_directory(tmp_path):
    (tmp_path / "active.json").write_text('{"cohort":"../elsewhere"}')
    with pytest.raises(ValueError, match="INVALID_COHORT_PATH"):
        audit.active_directory(tmp_path)


def test_partial_collection_does_not_evaluate_old_data(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(audit, "active_directory", lambda root: tmp_path)
    monkeypatch.setattr(audit, "read_protocol", lambda *args: {})
    monkeypatch.setattr(audit, "collect_archive", lambda root: [{"status": "ok"}, {"status": "error"}])
    monkeypatch.setattr(audit, "evaluate", lambda *args, **kwargs: calls.append("evaluate"))
    monkeypatch.setattr(audit, "import_finalized", lambda *args, **kwargs: calls.append("import"))
    with pytest.raises(ValueError, match="PUBLIC_COLLECTION_INCOMPLETE"):
        audit.audit(tmp_path, collect=True)
    assert calls == []


def test_changed_frozen_code_blocks_before_collection(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(audit, "active_directory", lambda root: tmp_path)

    def changed(*args):
        raise ValueError("STRATEGY_CODE_CHANGED_NEW_COHORT_REQUIRED")

    monkeypatch.setattr(audit, "read_protocol", changed)
    monkeypatch.setattr(audit, "collect_archive", lambda root: calls.append("network"))
    with pytest.raises(ValueError, match="STRATEGY_CODE_CHANGED"):
        audit.audit(tmp_path, collect=True)
    assert calls == []


def test_failure_is_preserved_and_replaces_latest_success(tmp_path):
    success = audit.save_report(dict(status="ASSESSED", live_ready=False), tmp_path)
    failure = audit.save_report(dict(status="FAILED", live_ready=False), tmp_path)
    assert success["run"] != failure["run"]
    assert json.loads((tmp_path / "latest.json").read_bytes())["status"] == "FAILED"
    for result in (success, failure):
        run = tmp_path / "runs" / result["run"]
        assert json.loads((run / "result.json").read_bytes()) == result
        assert audit.digest((run / "result.json").read_bytes()) == json.loads((run / "seal.json").read_bytes())["result_sha256"]


@pytest.mark.parametrize("message", ["provider says secret=do-not-print", "DO_NOT_PRINT_SECRET"])
def test_failure_log_does_not_include_arbitrary_exception_text(tmp_path, monkeypatch, capsys, message):
    def fail(**kwargs):
        raise ValueError(message)

    original_save = audit.save_report
    monkeypatch.setattr(audit, "audit", fail)
    monkeypatch.setattr(audit, "research_lock", nullcontext)
    monkeypatch.setattr(audit, "save_report", lambda result: original_save(result, tmp_path))
    monkeypatch.setattr("sys.argv", ["audit_autotrade"])
    assert audit.main() == 2
    output = capsys.readouterr().out
    assert message not in output
    assert json.loads(output)["error_code"] == "RESEARCH_AUDIT_FAILED"


@pytest.mark.parametrize("raw", ['{"value":NaN}', '{"value":Infinity}', '{"value":-Infinity}',
                                 '{"value":1e999}', '{"value":-1e999}'])
def test_nonfinite_json_is_rejected(tmp_path, raw):
    path = tmp_path / "invalid.json"
    path.write_text(raw)
    with pytest.raises(ValueError, match="NONFINITE_JSON"):
        audit.read_json(path)


def test_overflow_input_replaces_previous_success_with_sealed_failure(tmp_path, monkeypatch, capsys):
    original_save = audit.save_report
    original_save(dict(status="ASSESSED", live_ready=False), tmp_path)
    source = tmp_path / "overflow.json"
    source.write_text('{"return_pct":1e999}')
    monkeypatch.setattr(audit, "audit", lambda **kwargs: audit.read_json(source))
    monkeypatch.setattr(audit, "research_lock", nullcontext)
    monkeypatch.setattr(audit, "save_report", lambda result: original_save(result, tmp_path))
    monkeypatch.setattr("sys.argv", ["audit_autotrade"])
    assert audit.main() == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error_code"] == "NONFINITE_JSON"
    assert result == json.loads((tmp_path / "latest.json").read_bytes())
    assert len(list((tmp_path / "runs").iterdir())) == 2
