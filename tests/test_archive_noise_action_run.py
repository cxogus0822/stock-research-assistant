"""Offline source-run conversion using synthetic complete captures only."""
import json
from datetime import timedelta

import pytest

from backend.app import noise_actions_archive as archive
from backend.app import research_runs
from scripts import archive_noise_action_run as importer
from tests.test_noise_target_actions_merge import case


def make_run(tmp_path, monkeypatch):
    values = case()
    now = [values["as_of"] - timedelta(seconds=5)]
    monkeypatch.setattr(research_runs, "_now", lambda: now[0].isoformat())
    source = tmp_path / "source"
    run = research_runs.ResearchRun(source, inputs={}, code_files={}, run_id="chosen-run")
    run.write_json("protocol.json", dict(schema_version=1, mode="PUBLIC_TARGET_ACTION_OBSERVATION",
        day=values["day"], symbol="SOXL", actual_receipts=True, performance_evidence=False,
        broker_access=False, runtime_activated=False, original_evidence_directory="captures"))
    run.write_json("selection-lock.json", {"selected": None, "promotion_allowed": False})
    captured, total = [], 0
    pairs = [("nyse", 1, values["nyse_pages"][0]), ("yahoo", None, values["yahoo_capture"]),
             ("issuer", None, values["issuer_capture"])]
    for index, (role, page, pair) in enumerate(pairs, 1):
        prefix = f"captures/{index:03d}-{role}-{page or 0}"
        run.write_bytes(prefix + ".body", pair[0])
        run.write_json(prefix + ".receipt.json", pair[1])
        captured.append(dict(source=role, page=page, body=prefix + ".body", receipt=prefix + ".receipt.json"))
        total += len(pair[0])
    run.write_json("result.json", dict(version=importer.COLLECTOR_VERSION, symbol="SOXL", day=values["day"],
        started_at=(values["as_of"] - timedelta(seconds=2)).isoformat(), completed_at=values["as_of"].isoformat(),
        report=importer.actions.derive_target_actions(**values), captures=captured, total_body_bytes=total,
        runtime_activated=False))
    now[0] = values["as_of"] + timedelta(seconds=1)
    run.commit()
    # The source reader permits public-readable evidence, never group-writable
    # inputs. ResearchRun follows umask, so synthetic fixtures pin safe modes.
    source.chmod(0o755)
    for path in source.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    return source, run, values


def rewrite(run, name, mutate):
    path = run.path / name
    value = json.loads(path.read_bytes())
    mutate(value)
    raw = research_runs.json_bytes(value)
    path.write_bytes(raw)
    manifest = json.loads((run.path / "manifest.json").read_bytes())
    manifest["files"][name].update(bytes=len(raw), sha256=research_runs.digest(raw))
    (run.path / "manifest.json").write_bytes(research_runs.json_bytes(manifest))


def test_import_preserves_original_cutoff_and_captures_while_current_expired_state_blocks(tmp_path, monkeypatch):
    source, run, values = make_run(tmp_path, monkeypatch)
    (source / "latest.json").write_bytes(b"not followed")
    output = tmp_path / "archive"
    cutoff = values["as_of"] + timedelta(minutes=20)
    result = importer.archive_run(source, run.run_id, output, as_of=cutoff)
    assert result["evaluated_at"] == values["as_of"].isoformat()
    assert result["checked_as_of"] == cutoff.isoformat()
    assert result["historical_usable_for_paper_context"] is True
    assert result["current_usable_for_paper_context"] is False
    assert result["runtime_activated"] is False
    assert result["source_manifest_sha256"] == research_runs.digest((run.path / "manifest.json").read_bytes())
    loaded = archive.load_actions(output, result["archive_id"], as_of=cutoff)
    assert loaded.report() == importer.actions.derive_target_actions(**values)
    assert loaded.captures()["yahoo_capture"] == values["yahoo_capture"]
    assert loaded.evaluate(as_of=cutoff)["usable_for_paper_context"] is False
    with pytest.raises(ValueError, match="ALREADY_EXISTS"):
        importer.archive_run(source, run.run_id, output, as_of=cutoff)


@pytest.mark.parametrize("change", ["raw", "receipt", "missing_manifest", "incomplete", "run_identity",
                                   "path", "role", "bool_page", "report", "protocol", "cutoff", "total", "future_completion"])
def test_bad_source_fails_before_any_publication(tmp_path, monkeypatch, change):
    source, run, values = make_run(tmp_path, monkeypatch)
    if change in {"raw", "receipt"}:
        name = "captures/002-yahoo-0." + ("body" if change == "raw" else "receipt.json")
        path = run.path / name
        path.write_bytes(path.read_bytes() + b" ")
    elif change == "missing_manifest":
        (run.path / "manifest.json").unlink()
    elif change in {"incomplete", "run_identity", "future_completion"}:
        path = run.path / "manifest.json"
        manifest = json.loads(path.read_bytes())
        if change == "future_completion":
            manifest["completed_at"] = (values["as_of"] + timedelta(days=2)).isoformat()
        else:
            manifest["status" if change == "incomplete" else "run_id"] = "OTHER"
        path.write_bytes(research_runs.json_bytes(manifest))
    elif change == "protocol":
        rewrite(run, "protocol.json", lambda value: value.update(broker_access=True))
    else:
        def mutate(value):
            if change == "path":
                value["captures"][0]["body"] = "../outside.body"
            elif change == "role":
                value["captures"].reverse()
            elif change == "bool_page":
                value["captures"][0]["page"] = True
            elif change == "report":
                value["report"]["cash"]["amount_usd"] = "99"
            elif change == "cutoff":
                value["completed_at"] = (values["as_of"] + timedelta(seconds=1)).isoformat()
            elif change == "total":
                value["total_body_bytes"] += 1
        rewrite(run, "result.json", mutate)
    output = tmp_path / "must-not-exist"
    with pytest.raises(ValueError):
        importer.archive_run(source, run.run_id, output, as_of=values["as_of"] + timedelta(days=1))
    assert not output.exists()


@pytest.mark.parametrize("change", ["run_symlink", "capture_symlink", "writable_source", "backdate", "invalid_id"])
def test_filesystem_and_causal_boundaries_fail_before_publication(tmp_path, monkeypatch, change):
    source, run, values = make_run(tmp_path, monkeypatch)
    run_id, cutoff = run.run_id, values["as_of"] + timedelta(days=1)
    if change == "run_symlink":
        (source / "runs" / "linked-run").symlink_to(run.path)
        run_id = "linked-run"
    elif change == "capture_symlink":
        original = run.path / "captures/001-nyse-1.body"
        outside = tmp_path / "outside"
        original.rename(outside)
        original.symlink_to(outside)
    elif change == "writable_source":
        source.chmod(0o777)
    elif change == "backdate":
        cutoff = values["as_of"] - timedelta(microseconds=1)
    else:
        run_id = "../chosen-run"
    output = tmp_path / "must-not-exist"
    with pytest.raises(ValueError):
        importer.archive_run(source, run_id, output, as_of=cutoff)
    assert not output.exists()
