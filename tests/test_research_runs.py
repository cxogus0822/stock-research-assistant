"""Run provenance/failure behavior uses only local synthetic bytes and tmp_path."""

import hashlib
import json

import pytest

import backend.app.research_runs as runs
from backend.app.research_runs import ResearchRun, ResearchRunError, latest_report, latest_run


def complete(root, source, value=1, **kwargs):
    run = ResearchRun(
        root, inputs={"raw.json": b'{ "x": 1 }\r\n'}, code_files={"strategy.py": source}, **kwargs
    )
    run.write_json("protocol.json", {"frozen": True, "setting": 3})
    run.write_json("selection-lock.json", {"selected": "cash"})
    run.write_json("result.json", {"value": value})
    run.commit()
    return run


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "source.py"
    path.write_bytes(b"print('public fixture')\r\n")
    return path


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_two_completed_runs_preserve_first_run_and_legacy_baselines(tmp_path, source):
    root = tmp_path / "study"
    root.mkdir()
    legacy = {"protocol.json": b"{}", "selection-lock.json": b"{}", "result.json": b'{"old":true}'}
    for name, raw in legacy.items():
        (root / name).write_bytes(raw)
    first = complete(root, source, 1)
    before = snapshot(first.path)
    second = complete(root, source, 2)
    assert first.run_id != second.run_id
    assert snapshot(first.path) == before
    assert latest_report(root) == {"value": 2}
    assert latest_run(root)[0] == second.path
    assert all((root / name).read_bytes() == raw for name, raw in legacy.items())


def test_incomplete_run_never_replaces_latest(tmp_path, source):
    root = tmp_path / "study"
    first = complete(root, source)
    pointer = (root / "latest.json").read_bytes()
    failed = ResearchRun(root, inputs={}, code_files={})
    failed.write_json("protocol.json", {"fixed": True})
    with pytest.raises(ResearchRunError, match="REQUIRED_RUN_ARTIFACT_MISSING"):
        failed.commit()
    assert (root / "latest.json").read_bytes() == pointer
    assert failed.path.exists() and not (failed.path / "manifest.json").exists()
    assert latest_run(root)[0] == first.path


def test_same_run_id_and_same_artifact_cannot_overwrite(tmp_path, source):
    root = tmp_path / "study"
    run = ResearchRun(root, inputs={}, code_files={}, run_id="fixed-id")
    run.write_json("protocol.json", {"v": 1})
    before = (run.path / "protocol.json").read_bytes()
    with pytest.raises(FileExistsError):
        ResearchRun(root, inputs={}, code_files={}, run_id="fixed-id")
    with pytest.raises(FileExistsError):
        run.write_json("protocol.json", {"v": 2})
    assert (run.path / "protocol.json").read_bytes() == before


def test_input_and_code_fingerprints_are_exact_bytes(tmp_path, source):
    root = tmp_path / "study"
    raw = b'\xef\xbb\xbf{ "a": 1, "b": 2 }\r\n'
    run = ResearchRun(root, inputs={"public/source.json": raw}, code_files={"strategy.py": source})
    assert (run.path / "inputs/public/source.json").read_bytes() == raw
    assert run.inputs["public/source.json"]["sha256"] == hashlib.sha256(raw).hexdigest()
    assert run.inputs["public/source.json"]["bytes"] == len(raw)
    assert (run.path / "code/strategy.py").read_bytes() == source.read_bytes()
    assert run.code["strategy.py"]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    normalized = json.dumps(json.loads(raw), sort_keys=True).encode()
    assert run.inputs["public/source.json"]["sha256"] != hashlib.sha256(normalized).hexdigest()


def test_source_changes_midrun_fail_before_publishing(tmp_path, source):
    root = tmp_path / "study"
    first = complete(root, source)
    run = ResearchRun(root, inputs={}, code_files={"strategy.py": source})
    run.write_json("protocol.json", {})
    run.write_json("selection-lock.json", {})
    run.write_json("result.json", {})
    source.write_bytes(b"changed implementation")
    with pytest.raises(ResearchRunError, match="SOURCE_CODE_CHANGED_DURING_RUN"):
        run.commit()
    assert not (run.path / "manifest.json").exists()
    assert latest_run(root)[0] == first.path


def test_changed_archived_artifact_fails_before_publishing(tmp_path, source):
    root = tmp_path / "study"
    run = ResearchRun(root, inputs={}, code_files={})
    run.write_json("protocol.json", {"v": 1})
    run.write_json("selection-lock.json", {})
    run.write_json("result.json", {})
    (run.path / "protocol.json").write_text("{}")
    with pytest.raises(ResearchRunError, match="RUN_ARTIFACT_CHANGED"):
        run.commit()
    assert not (root / "latest.json").exists()


def test_latest_reader_rejects_modified_input_instead_of_using_legacy(tmp_path, source):
    root = tmp_path / "study"
    run = complete(root, source)
    (root / "result.json").write_text('{"legacy":true}')
    (run.path / "inputs/raw.json").write_bytes(b"changed")
    with pytest.raises(ResearchRunError, match="RUN_ARTIFACT_CHANGED"):
        latest_report(root)


def test_latest_reader_rejects_changed_manifest(tmp_path, source):
    root = tmp_path / "study"
    run = complete(root, source)
    (run.path / "manifest.json").write_bytes(b"{}")
    with pytest.raises(ResearchRunError, match="RUN_MANIFEST_CHANGED"):
        latest_report(root)


def test_pointer_replace_failure_keeps_previous_success(tmp_path, source, monkeypatch):
    root = tmp_path / "study"
    first = complete(root, source)
    pointer = (root / "latest.json").read_bytes()

    def reject_replace(*_):
        raise OSError("simulated file replacement failure")

    monkeypatch.setattr(runs.os, "replace", reject_replace)
    with pytest.raises(OSError, match="simulated"):
        complete(root, source, 2)
    assert (root / "latest.json").read_bytes() == pointer
    assert latest_run(root)[0] == first.path
    assert not list(root.glob(".research-*"))


def test_legacy_fallback_only_when_no_completed_pointer(tmp_path):
    (tmp_path / "result.json").write_text('{"legacy":true}')
    assert latest_report(tmp_path) == {"legacy": True}
    (tmp_path / "latest.json").write_text('{"bad":true}')
    with pytest.raises(ResearchRunError, match="INVALID_LATEST_RUN"):
        latest_report(tmp_path)


@pytest.mark.parametrize(
    "name", ["../outside.json", "/absolute", "a/../outside", "a//b", "C:/outside", "a\\b"]
)
def test_artifact_paths_cannot_escape_run(tmp_path, name):
    run = ResearchRun(tmp_path, inputs={}, code_files={})
    with pytest.raises(ResearchRunError, match="INVALID_RUN_PATH"):
        run.write_json(name, {})


def test_completed_run_rejects_more_writes_or_commit(tmp_path, source):
    run = complete(tmp_path, source)
    with pytest.raises(ResearchRunError, match="RUN_ALREADY_COMPLETED"):
        run.write_json("late.json", {})
    with pytest.raises(ResearchRunError, match="RUN_ALREADY_COMPLETED"):
        run.commit()
