import json
from datetime import datetime, timedelta, timezone

import pytest

from backend.app.market_journal import MarketJournal
from backend.app.research_runs import ResearchRunError, latest_run
from scripts import inspect_market_capture as command

NOW = datetime(2026, 9, 23, 14, tzinfo=timezone.utc)


@pytest.fixture
def source(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    code = project / "source.py"
    code.write_text("# fixed test source\n", encoding="utf-8")
    root = project / "data/market-journal/runs"
    journal = MarketJournal(root, symbols=["SOXL"], now=NOW, deadline=NOW + timedelta(hours=1),
                            monotonic_start=100, code_files={"source.py": code})
    journal.record_status("CONNECTED", NOW, 100)
    journal.record_message({"topic": "trade:us:SOXL", "data": {
        "timestamp": NOW.isoformat(), "price": 100, "volume": 100,
    }}, NOW + timedelta(milliseconds=100), 100.1)
    yield project, root, journal
    journal.finish("ENGINE_STOPPED", NOW + timedelta(minutes=1), monotonic_seconds=160)


def test_snapshot_is_exact_original_prefix_and_does_not_seal_running_source(source):
    _, root, journal = source
    before = (journal.path / "events.jsonl").read_bytes()
    inputs, meta = command.capture_prefix(journal.path, allowed_root=root)
    journal.record_status("DISCONNECTED", NOW + timedelta(seconds=1), 101)
    assert inputs["events-prefix.jsonl"] == before
    assert meta["prefix_events"] == 2 and meta["terminal_seal_verified"] is False
    assert meta["captured_code_hashes_verified"] is True
    assert not (journal.path / "seal.json").exists()
    assert (journal.path / "events.jsonl").read_bytes().startswith(before)


def test_cap_keeps_only_complete_rows_and_records_omission(source):
    _, root, journal = source
    first = (journal.path / "events.jsonl").read_bytes().splitlines(keepends=True)[0]
    inputs, meta = command.capture_prefix(journal.path, allowed_root=root, max_bytes=len(first) + 9)
    assert inputs["events-prefix.jsonl"] == first
    assert meta["source_larger_than_cap"] is True
    assert meta["trimmed_partial_tail_bytes"] == 9 and meta["prefix_events"] == 1


def test_archived_code_change_is_rejected(source):
    _, root, journal = source
    (journal.path / "code/source.py").write_text("# edited snapshot\n", encoding="utf-8")
    with pytest.raises(ResearchRunError, match="JOURNAL_CODE_CHANGED"):
        command.capture_prefix(journal.path, allowed_root=root)


def test_source_outside_designated_run_root_rejected(source, tmp_path):
    _, _, journal = source
    with pytest.raises(ResearchRunError, match="JOURNAL_SOURCE_OUTSIDE_ROOT"):
        command.capture_prefix(journal.path, allowed_root=tmp_path / "different")


def test_zero_complete_rows_is_not_success(source):
    _, root, journal = source
    with pytest.raises(ResearchRunError, match="NO_COMPLETE_CAPTURE_EVENTS"):
        command.capture_prefix(journal.path, allowed_root=root, max_bytes=1)


def test_failed_diagnostic_never_replaces_completed_run_or_export(source, monkeypatch):
    import backend.app.paper_journal_probe as probe

    project, _, journal = source
    monkeypatch.setattr(command, "SOURCE_FILES", ("source.py",))
    monkeypatch.setattr(probe, "probe_protocol", lambda: {"test": "fixed"})
    monkeypatch.setattr(probe, "run_probes", lambda rows: {"events": len(rows), "execution_verified": False})
    first = command.run_inspection(journal.path, project_root=project)
    folder = project / "data/market-diagnostics"
    pointer = (folder / "latest.json").read_bytes()
    export = project.parent / "market-diagnostics-latest.json"
    original_export = export.read_bytes()

    def fail(_):
        raise RuntimeError("diagnostic failed")

    monkeypatch.setattr(probe, "run_probes", fail)
    with pytest.raises(RuntimeError, match="diagnostic failed"):
        command.run_inspection(journal.path, project_root=project)
    assert (folder / "latest.json").read_bytes() == pointer
    assert export.read_bytes() == original_export
    run, _ = latest_run(folder)
    assert run.name == first["run_id"]
    report = json.loads((run / "result.json").read_bytes())
    assert report["protocol"]["snapshot"]["terminal_seal_verified"] is False
    assert report["probes"]["events"] == report["diagnostics"]["events"]
    assert (run / "inputs/events-prefix.jsonl").read_bytes() == (journal.path / "events.jsonl").read_bytes()


def test_append_during_analysis_does_not_change_consumed_snapshot(source, monkeypatch):
    import backend.app.paper_journal_probe as probe

    project, _, journal = source
    before = (journal.path / "events.jsonl").read_bytes()
    monkeypatch.setattr(command, "SOURCE_FILES", ("source.py",))
    monkeypatch.setattr(probe, "probe_protocol", lambda: {"test": "fixed"})

    def inspect(rows):
        journal.record_status("DISCONNECTED", NOW + timedelta(seconds=2), 102)
        return {"events": len(rows)}

    monkeypatch.setattr(probe, "run_probes", inspect)
    report = command.run_inspection(journal.path, project_root=project)
    run, _ = latest_run(project / "data/market-diagnostics")
    assert report["probes"]["events"] == 2
    assert (run / "inputs/events-prefix.jsonl").read_bytes() == before
    assert (journal.path / "events.jsonl").stat().st_size > len(before)
