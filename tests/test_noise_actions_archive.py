"""Immutable target-action archive contracts; synthetic raw evidence and temporary files."""
import json
import re
from copy import deepcopy
from datetime import timedelta
from email.utils import format_datetime

import pytest

from backend.app import noise_actions_archive as archive
from backend.app.domain import timestamp
from tests.test_noise_target_actions_merge import case, event, nyse


def publish(tmp_path, values=None):
    values = case() if values is None else values
    base = tmp_path / "actions"
    result = archive.publish_actions(base, **values)
    return base, result, values


def captures(values):
    return {key: deepcopy(values.get(key)) for key in ("nyse_pages", "nyse_recheck", "yahoo_capture", "issuer_capture")}


def rewrite_manifest(base, result, mutate):
    directory = base / result.archive_id
    value = json.loads((directory / "manifest.json").read_bytes())
    mutate(value)
    raw = archive.fs._json(value)
    (directory / "manifest.json").write_bytes(raw)
    archive_id = archive.fs._hash(raw)
    directory.rename(base / archive_id)
    return archive_id


def snapshot(base):
    return {str(path.relative_to(base)): (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes())
            for path in base.rglob("*") if path.is_file()}


def test_historical_accepted_report_remains_readable_after_expiry_but_current_evaluation_blocks(tmp_path):
    base, result, values = publish(tmp_path)
    frozen = result.report()
    assert frozen["usable_for_paper_context"] is True
    assert frozen["as_of"] == values["as_of"].isoformat()
    expiry = timestamp(frozen["valid_until"])
    before = snapshot(base)
    loaded = archive.load_actions(base, result.archive_id, as_of=expiry + timedelta(days=1))
    assert loaded.report() == frozen
    assert loaded.captures() == captures(values)
    assert loaded.evaluate(as_of=expiry)["usable_for_paper_context"] is True
    expired = loaded.evaluate(as_of=expiry + timedelta(microseconds=1))
    assert expired["usable_for_paper_context"] is False
    assert expired["dividends"] is None and expired["cash"]["amount_usd"] is None
    assert loaded.report() == frozen
    assert snapshot(base) == before


def test_archiving_expired_observations_preserves_blocked_diagnostics(tmp_path):
    values = case()
    values["as_of"] += timedelta(minutes=16)
    base, result, _ = publish(tmp_path, values)
    loaded = archive.load_actions(base, result.archive_id, as_of=values["as_of"])
    assert loaded.report()["usable_for_paper_context"] is False
    assert loaded.report()["cash"]["amount_usd"] is None
    assert loaded.captures() == captures(values)


@pytest.mark.parametrize("operation", ["load", "evaluate"])
def test_archive_cannot_be_used_before_its_pinned_original_evaluation_time(tmp_path, operation):
    base, result, values = publish(tmp_path)
    earlier = values["as_of"] - timedelta(microseconds=1)
    with pytest.raises(ValueError):
        if operation == "load":
            archive.load_actions(base, result.archive_id, as_of=earlier)
        else:
            result.evaluate(as_of=earlier)


def test_returned_receipts_reports_and_lists_do_not_alias_archive_or_caller(tmp_path):
    base, result, values = publish(tmp_path)
    original = deepcopy(values)
    result.report()["cash"]["amount_usd"] = "999"
    result.captures()["yahoo_capture"][1]["raw_sha256"] = "0" * 64
    result.captures()["nyse_pages"].clear()
    assert values == original
    assert result.captures() == captures(original)
    assert result.report()["cash"]["amount_usd"] == "0"
    loaded = archive.load_actions(base, result.archive_id, as_of=values["as_of"])
    assert loaded.evaluate(as_of=values["as_of"]) == result.report()


def test_input_mutation_during_first_write_cannot_change_frozen_published_evidence(tmp_path, monkeypatch):
    values = case()
    original = deepcopy(values)
    real_write = archive.fs._write
    changed = []

    def mutate(parent, name, raw):
        if not changed:
            values["yahoo_capture"][1]["received_at"] = "2030-01-01T00:00:00+00:00"
            values["nyse_pages"].clear()
            changed.append(True)
        return real_write(parent, name, raw)

    monkeypatch.setattr(archive.fs, "_write", mutate)
    base, result, _ = publish(tmp_path, values)
    assert changed
    assert result.captures() == captures(original)
    assert archive.load_actions(base, result.archive_id, as_of=original["as_of"]).captures() == captures(original)


def test_ordered_nyse_pages_recheck_and_distinct_roles_survive_reload(tmp_path):
    values = case()
    received = timestamp(values["yahoo_capture"][1]["received_at"])
    values["nyse_pages"] = nyse([event(index, values["day"]) for index in range(1, 22)], values["day"], received - timedelta(seconds=10))
    raw, receipt = deepcopy(values["nyse_pages"][0])
    receipt.update(received_at=received.isoformat(), date=format_datetime(received, usegmt=True))
    values["nyse_recheck"] = raw, receipt
    base, result, _ = publish(tmp_path, values)
    assert archive.load_actions(base, result.archive_id, as_of=values["as_of"]).captures() == captures(values)
    manifest = json.loads((base / result.archive_id / "manifest.json").read_bytes())
    assert [(item["source"], item["page"]) for item in manifest["captures"]] == [
        ("nyse", 1), ("nyse", 2), ("nyse_recheck", 1), ("yahoo", None), ("issuer", None)]
    assert result.report()["usable_for_paper_context"] is True


@pytest.mark.parametrize("kind", ["role", "order", "boolean_page", "missing_descriptor", "duplicate_descriptor"])
def test_rehashed_manifest_cannot_relabel_reorder_or_drop_required_sources(tmp_path, kind):
    base, result, values = publish(tmp_path)
    def mutate(manifest):
        if kind == "role":
            manifest["captures"][1]["source"] = "issuer"
        elif kind == "order":
            manifest["captures"].reverse()
        elif kind == "boolean_page":
            manifest["captures"][0]["page"] = True
        elif kind == "missing_descriptor":
            manifest["captures"].pop()
        else:
            manifest["captures"].append(deepcopy(manifest["captures"][-1]))
    archive_id = rewrite_manifest(base, result, mutate)
    with pytest.raises(ValueError):
        archive.load_actions(base, archive_id, as_of=values["as_of"])


@pytest.mark.parametrize("kind", ["manifest_bytes", "raw_bytes", "receipt_bytes", "missing_raw", "raw_symlink"])
def test_exact_evidence_bytes_and_presence_are_verified_without_repair(tmp_path, kind):
    base, result, values = publish(tmp_path)
    directory = base / result.archive_id
    raw = next((directory / "raw").iterdir())
    if kind == "manifest_bytes":
        path = directory / "manifest.json"
        path.write_bytes(path.read_bytes() + b" ")
    elif kind == "raw_bytes":
        raw.write_bytes(raw.read_bytes() + b" ")
    elif kind == "receipt_bytes":
        path = next((directory / "receipts").iterdir())
        path.write_bytes(path.read_bytes() + b" ")
    elif kind == "missing_raw":
        raw.unlink()
    else:
        outside = tmp_path / "external"
        raw.rename(outside)
        raw.symlink_to(outside)
    before = snapshot(base)
    with pytest.raises(ValueError):
        archive.load_actions(base, result.archive_id, as_of=values["as_of"])
    assert snapshot(base) == before


def test_rehashed_report_and_manifest_cannot_forge_extended_expiry_or_accepted_cash(tmp_path):
    base, result, values = publish(tmp_path)
    report = result.report()
    report["valid_until"] = (values["as_of"] + timedelta(days=10)).isoformat()
    report["cash"]["amount_usd"] = "10"
    raw = archive.fs._json(report)
    (base / result.archive_id / "report.json").write_bytes(raw)
    archive_id = rewrite_manifest(base, result, lambda manifest: manifest.update(report_sha256=archive.fs._hash(raw)))
    with pytest.raises(ValueError):
        archive.load_actions(base, archive_id, as_of=values["as_of"])


@pytest.mark.parametrize("field,value", [("policy", "unreviewed"), ("policy_sha256", "0" * 64),
                                        ("parser_version", "other"), ("schema_version", True)])
def test_rehashed_manifest_still_pins_exact_policy_and_parser_identity(tmp_path, field, value):
    base, result, values = publish(tmp_path)
    archive_id = rewrite_manifest(base, result, lambda manifest: manifest.update({field: value}))
    with pytest.raises(ValueError):
        archive.load_actions(base, archive_id, as_of=values["as_of"])


def test_original_evaluation_time_cannot_be_rewritten_to_make_old_evidence_current(tmp_path):
    base, result, values = publish(tmp_path)
    later = values["as_of"] + timedelta(minutes=20)
    archive_id = rewrite_manifest(base, result, lambda manifest: manifest.update(evaluated_at=later.isoformat()))
    with pytest.raises(ValueError):
        archive.load_actions(base, archive_id, as_of=later)


def test_invalid_raw_inputs_fail_before_creating_archive_directory(tmp_path):
    values = case()
    values["yahoo_capture"][1]["raw_sha256"] = "0" * 64
    base = tmp_path / "must-not-exist"
    with pytest.raises(ValueError):
        archive.publish_actions(base, **values)
    assert not base.exists()


def test_total_raw_quota_is_applied_before_filesystem_writes(tmp_path, monkeypatch):
    values = case()
    size = sum(len(pair[0]) for pair in [*values["nyse_pages"], values["yahoo_capture"], values["issuer_capture"]])
    monkeypatch.setattr(archive, "MAX_TOTAL_RAW", size - 1)
    base = tmp_path / "must-not-exist"
    with pytest.raises(ValueError):
        archive.publish_actions(base, **values)
    assert not base.exists()


def test_repeat_publication_never_replaces_original_evidence(tmp_path):
    base, result, values = publish(tmp_path)
    before = snapshot(base)
    with pytest.raises(ValueError, match="ALREADY_EXISTS"):
        archive.publish_actions(base, **values)
    assert snapshot(base) == before
    assert set(path.name for path in base.iterdir()) == {result.archive_id}


def test_write_failure_retains_only_private_unpublished_stage(tmp_path, monkeypatch):
    real_write = archive.fs._write
    def fail(parent, name, raw):
        if name == "report.json":
            raise OSError("synthetic disk failure")
        return real_write(parent, name, raw)
    monkeypatch.setattr(archive.fs, "_write", fail)
    base = tmp_path / "actions"
    with pytest.raises((OSError, ValueError)):
        archive.publish_actions(base, **case())
    assert base.exists()
    assert not any(re.fullmatch(r"[a-f0-9]{64}", path.name) for path in base.iterdir())
    assert all(path.stat().st_mode & 0o077 == 0 for path in base.rglob("*"))


def test_publicly_writable_base_is_rejected_before_stage_creation(tmp_path):
    base = tmp_path / "actions"
    base.mkdir(mode=0o755)
    with pytest.raises(ValueError):
        archive.publish_actions(base, **case())
    assert list(base.iterdir()) == []
