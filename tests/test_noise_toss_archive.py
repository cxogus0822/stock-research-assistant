"""Offline durable Toss history evidence using synthetic public captures only."""
import fcntl
import json
import os
from copy import deepcopy
from dataclasses import FrozenInstanceError
from datetime import timedelta

import pytest

from backend.app import noise_toss_archive as archive
from backend.app.domain import iso
from backend.app.market import NY, calendar
from tests.test_noise_toss_history_contract import full_session, page
from tests.test_noise_toss_parser import candle


def published(tmp_path, captures=None, options=None):
    if captures is None:
        captures, options = full_session()
    base = tmp_path / "archive"
    result = archive.publish_toss_history(base, captures, **options)
    return base, result, captures, options


def snapshot(base):
    return {str(path.relative_to(base)): (path.stat().st_ino, path.stat().st_mtime_ns,
                                         path.stat().st_mode, path.read_bytes())
            for path in base.rglob("*") if path.is_file()}


def rewrite_manifest(base, result, mutate):
    directory = base / result.archive_id
    manifest = json.loads((directory / "manifest.json").read_bytes())
    mutate(manifest)
    raw = archive.fs._json(manifest)
    (directory / "manifest.json").write_bytes(raw)
    replacement = archive.fs._hash(raw)
    directory.rename(base / replacement)
    return replacement


@pytest.mark.parametrize("day", ["2026-08-03", "2026-11-27", "2026-03-09"])
def test_publish_reload_rederives_ordered_exact_raw_pages_and_frozen_report(tmp_path, day):
    captures, options = full_session(day)
    original = deepcopy(captures)
    base, result, _, _ = published(tmp_path, captures, options)
    expected = archive.history.validate_history(original, **options)
    assert result.report() == expected
    assert result.report()["complete"] is True
    assert result.report()["runtime_eligible"] is False
    assert result.report()["reason"] == "CORPORATE_ACTIONS_REQUIRED"
    assert result.captures() == original
    assert captures == original
    before = snapshot(base)
    loaded = archive.load_toss_history(base, result.archive_id, as_of=options["as_of"] + timedelta(days=2))
    assert loaded.report() == expected
    assert loaded.captures() == original
    assert snapshot(base) == before
    directory = base / result.archive_id
    assert archive.fs._hash((directory / "manifest.json").read_bytes()) == result.archive_id
    assert set(path.name for path in base.iterdir()) == {result.archive_id}
    manifest = json.loads((directory / "manifest.json").read_bytes())
    assert manifest["max_pages"] == 128
    assert [item["raw_sha256"] for item in manifest["captures"]] == [
        archive.fs._hash(capture["raw"]) for capture in original]
    for path in base.rglob("*"):
        assert path.stat().st_mode & 0o077 == 0


def test_daily_history_is_preserved_without_claiming_corporate_action_eligibility(tmp_path):
    day = "2026-08-03"
    closing = calendar().session_close(day).to_pydatetime()
    stamp = closing.astimezone(NY).replace(hour=0, minute=0)
    captures = [page([candle(stamp)], before=stamp, received=closing + timedelta(minutes=1), interval="1d")]
    options = dict(symbol="SOXL", interval="1d", start=stamp, before=stamp,
                   as_of=closing + timedelta(minutes=2), max_pages=1)
    base, result, _, _ = published(tmp_path, captures, options)
    loaded = archive.load_toss_history(base, result.archive_id, as_of=options["as_of"])
    assert loaded.report()["complete"] is True
    assert loaded.report()["runtime_eligible"] is False
    assert loaded.captures() == captures


@pytest.mark.parametrize("kind", ["truncated", "missing_cursor", "empty_terminal"])
def test_valid_partial_histories_archive_actual_gaps_and_cursor_state(tmp_path, kind):
    captures, options = full_session()
    captures = captures[:1]
    if kind == "missing_cursor":
        body = json.loads(captures[0]["raw"])
        captures = [page(body["result"]["candles"], before=options["before"],
                         received=options["as_of"], include_cursor=False)]
    elif kind == "empty_terminal":
        captures = [page([], before=options["before"], received=options["as_of"])]
    base, result, _, _ = published(tmp_path, captures, options)
    loaded = archive.load_toss_history(base, result.archive_id, as_of=options["as_of"])
    assert loaded.report() == archive.history.validate_history(captures, **options)
    assert loaded.report()["coverage_complete"] is False
    assert loaded.report()["pagination_complete"] is (kind == "empty_terminal")
    assert loaded.report()["reason"] == "HISTORY_INCOMPLETE"
    assert loaded.report()["missing_times"]
    assert loaded.captures() == captures


def test_requested_subsession_can_be_complete_without_claiming_complete_session(tmp_path):
    captures, options = full_session()
    captures = captures[:1]
    oldest = json.loads(captures[0]["raw"])["result"]["candles"][-1]["timestamp"]
    options["start"] = oldest
    base, result, _, _ = published(tmp_path, captures, options)
    loaded = archive.load_toss_history(base, result.archive_id, as_of=options["as_of"])
    assert loaded.report()["complete"] is True
    assert loaded.report()["sessions"][0]["complete_session"] is False


def test_report_and_captures_accessors_do_not_expose_mutable_internal_state(tmp_path):
    _, result, captures, options = published(tmp_path)
    expected = archive.history.validate_history(captures, **options)
    result.report()["rows"][0]["close"] = -1
    result.report()["sessions"].clear()
    result.captures()[0]["request"]["query"]["symbol"] = "TQQQ"
    result.captures().clear()
    assert result.report() == expected
    assert result.captures() == captures
    assert type(result.captures()[0]["raw"]) is bytes
    with pytest.raises(FrozenInstanceError):
        result.archive_id = "0" * 64


def test_input_changes_after_snapshot_cannot_change_the_published_evidence(tmp_path, monkeypatch):
    captures, options = full_session()
    expected = deepcopy(captures)
    real_write = archive.fs._write
    changed = False

    def changing_write(parent, name, raw):
        nonlocal changed
        if not changed:
            changed = True
            captures[0]["request"]["query"]["symbol"] = "TQQQ"
            captures[0]["raw"] = b"unrelated later replacement"
            captures.clear()
        return real_write(parent, name, raw)

    monkeypatch.setattr(archive.fs, "_write", changing_write)
    base, result, _, _ = published(tmp_path, captures, options)
    assert changed and captures == []
    assert result.captures() == expected
    assert archive.load_toss_history(base, result.archive_id, as_of=options["as_of"]).captures() == expected


@pytest.mark.parametrize("kind", ["empty", "tuple", "reversed", "wrong_symbol", "raw_bytearray",
                                   "extra_metadata", "wrong_digest", "invalid_window", "future_receipt"])
def test_invalid_evidence_fails_before_creating_archive_root(tmp_path, kind):
    captures, options = full_session()
    if kind == "empty":
        captures = []
    elif kind == "tuple":
        captures = tuple(captures)
    elif kind == "reversed":
        captures.reverse()
    elif kind == "wrong_symbol":
        captures[1]["request"]["query"]["symbol"] = "TQQQ"
    elif kind == "raw_bytearray":
        captures[0]["raw"] = bytearray(captures[0]["raw"])
    elif kind == "extra_metadata":
        captures[0]["headers"] = {"Authorization": "synthetic-secret-never-stored"}
    elif kind == "wrong_digest":
        captures[0]["response"]["payload_sha256"] = "0" * 64
    elif kind == "invalid_window":
        options["start"] = options["before"] + timedelta(minutes=1)
    elif kind == "future_receipt":
        captures[0]["response"]["received_at"] = iso(options["as_of"] + timedelta(seconds=1))
    base = tmp_path / "must-not-exist"
    with pytest.raises(ValueError):
        archive.publish_toss_history(base, captures, **options)
    assert not base.exists()


@pytest.mark.parametrize("max_pages", [True, False, 0, 129, 1.0, "128", None, 1])
def test_page_budget_is_literal_bounded_integer_and_applies_before_filesystem(tmp_path, max_pages):
    captures, options = full_session()
    options["max_pages"] = max_pages
    base = tmp_path / "must-not-exist"
    with pytest.raises(ValueError):
        archive.publish_toss_history(base, captures, **options)
    assert not base.exists()


def test_raw_quota_counts_every_page_before_chain_validation_and_deduplication(tmp_path, monkeypatch):
    captures, options = full_session()
    captures = [captures[0], deepcopy(captures[0])]
    monkeypatch.setattr(archive, "MAX_TOTAL_RAW", 2 * len(captures[0]["raw"]) - 1)
    base = tmp_path / "must-not-exist"
    with pytest.raises(ValueError, match="TOTAL_SIZE_INVALID"):
        archive.publish_toss_history(base, captures, **options)
    assert not base.exists()


def test_receipt_quota_is_checked_before_any_filesystem_access(tmp_path):
    captures, options = full_session()
    captures[0]["request"]["extra"] = "x" * archive.fs.MAX_RECEIPT
    base = tmp_path / "must-not-exist"
    with pytest.raises(ValueError):
        archive.publish_toss_history(base, captures, **options)
    assert not base.exists()


def test_published_bundle_is_not_visible_before_its_original_evaluation_time(tmp_path):
    base, result, _, options = published(tmp_path)
    before = snapshot(base)
    with pytest.raises(ValueError, match="NOT_YET_AVAILABLE"):
        archive.load_toss_history(base, result.archive_id, as_of=options["as_of"] - timedelta(microseconds=1))
    assert snapshot(base) == before


@pytest.mark.parametrize("kind", ["manifest_bytes", "raw_bytes", "receipt_bytes", "report_bytes",
                                   "missing_raw", "extra_raw", "extra_top", "raw_symlink",
                                   "raw_hardlink", "public_file", "public_directory"])
def test_load_rejects_tampered_or_unsafe_files_without_repair(tmp_path, kind):
    base, result, _, options = published(tmp_path)
    directory = base / result.archive_id
    raw = next((directory / "raw").iterdir())
    receipt = next((directory / "receipts").iterdir())
    if kind in {"manifest_bytes", "raw_bytes", "receipt_bytes", "report_bytes"}:
        path = {"manifest_bytes": directory / "manifest.json", "raw_bytes": raw,
                "receipt_bytes": receipt, "report_bytes": directory / "report.json"}[kind]
        path.write_bytes(path.read_bytes() + b" ")
    elif kind == "missing_raw":
        raw.unlink()
    elif kind == "extra_raw":
        extra = directory / "raw" / ("0" * 64 + ".json")
        extra.write_bytes(b"{}")
        extra.chmod(0o600)
    elif kind == "extra_top":
        extra = directory / "unexpected"
        extra.write_bytes(b"{}")
        extra.chmod(0o600)
    elif kind == "raw_symlink":
        outside = tmp_path / "outside"
        raw.rename(outside)
        raw.symlink_to(outside)
    elif kind == "raw_hardlink":
        os.link(raw, tmp_path / "outside")
    elif kind == "public_file":
        raw.chmod(0o644)
    elif kind == "public_directory":
        (directory / "raw").chmod(0o755)
    before = snapshot(base)
    with pytest.raises(ValueError):
        archive.load_toss_history(base, result.archive_id, as_of=options["as_of"])
    assert snapshot(base) == before


@pytest.mark.parametrize("field,value", [("schema_version", True), ("version", "different"),
                                        ("history_version", "future-parser"), ("max_pages", True),
                                        ("max_pages", 129), ("symbol", "TQQQ"),
                                        ("interval", "1d"), ("report_sha256", "0" * 64)])
def test_rehashed_manifest_cannot_bypass_schema_policy_or_derived_content(tmp_path, field, value):
    base, result, _, options = published(tmp_path)
    archive_id = rewrite_manifest(base, result, lambda manifest: manifest.update({field: value}))
    before = snapshot(base)
    with pytest.raises(ValueError):
        archive.load_toss_history(base, archive_id, as_of=options["as_of"])
    assert snapshot(base) == before


def test_rehashed_manifest_and_report_cannot_forge_runtime_eligibility(tmp_path):
    base, result, _, options = published(tmp_path)
    report_path = base / result.archive_id / "report.json"
    report = result.report()
    report["runtime_eligible"] = True
    forged = archive.fs._json(report)
    report_path.write_bytes(forged)
    archive_id = rewrite_manifest(base, result, lambda manifest: manifest.update(report_sha256=archive.fs._hash(forged)))
    with pytest.raises(ValueError, match="DERIVATION_MISMATCH"):
        archive.load_toss_history(base, archive_id, as_of=options["as_of"])


def test_rehashed_manifest_cannot_reverse_chained_pages(tmp_path):
    base, result, _, options = published(tmp_path)
    archive_id = rewrite_manifest(base, result, lambda manifest: manifest["captures"].reverse())
    with pytest.raises(ValueError, match="PAGE_REQUEST_MISMATCH"):
        archive.load_toss_history(base, archive_id, as_of=options["as_of"])


def test_repeat_publication_never_replaces_original_files(tmp_path):
    base, result, captures, options = published(tmp_path)
    before = snapshot(base)
    with pytest.raises(ValueError, match="ALREADY_EXISTS"):
        archive.publish_toss_history(base, captures, **options)
    assert snapshot(base) == before
    assert set(path.name for path in base.iterdir()) == {result.archive_id}


def test_writer_lock_is_nonblocking_and_does_not_create_a_stage(tmp_path):
    captures, options = full_session()
    base = tmp_path / "archive"
    base.mkdir(mode=0o700)
    descriptor = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match="WRITER_BUSY"):
            archive.publish_toss_history(base, captures, **options)
        assert list(base.iterdir()) == []
    finally:
        os.close(descriptor)


def test_staged_bytes_are_revalidated_before_publication(tmp_path, monkeypatch):
    captures, options = full_session()
    base = tmp_path / "archive"
    real_write = archive.fs._write

    def corrupt_report(parent, name, raw):
        if name == "report.json":
            value = json.loads(raw)
            value["coverage_complete"] = False
            raw = archive.fs._json(value)
        return real_write(parent, name, raw)

    monkeypatch.setattr(archive.fs, "_write", corrupt_report)
    with pytest.raises(ValueError, match="DERIVATION_MISMATCH"):
        archive.publish_toss_history(base, captures, **options)
    assert len(list(base.iterdir())) == 1
    assert next(base.iterdir()).name.startswith(".stage-toss-")


def test_atomic_noreplace_publication_preserves_a_competing_destination(tmp_path, monkeypatch):
    captures, options = full_session()
    base = tmp_path / "archive"
    real_rename = archive.fs._rename_new
    competitor = []

    def competing_destination(parent, stage, destination):
        path = base / destination
        path.mkdir(mode=0o700)
        sentinel = path / "sentinel"
        sentinel.write_bytes(b"original competing evidence")
        sentinel.chmod(0o600)
        competitor.append(sentinel)
        return real_rename(parent, stage, destination)

    monkeypatch.setattr(archive.fs, "_rename_new", competing_destination)
    with pytest.raises(ValueError, match="ALREADY_EXISTS"):
        archive.publish_toss_history(base, captures, **options)
    assert competitor[0].read_bytes() == b"original competing evidence"
    assert set(path.name for path in competitor[0].parent.iterdir()) == {"sentinel"}


def test_changed_root_inode_is_detected_and_new_path_is_left_empty(tmp_path, monkeypatch):
    captures, options = full_session()
    base, moved = tmp_path / "archive", tmp_path / "moved-original"
    real_rename = archive.fs._rename_new

    def replacing_root(parent, stage, destination):
        base.rename(moved)
        base.mkdir(mode=0o700)
        return real_rename(parent, stage, destination)

    monkeypatch.setattr(archive.fs, "_rename_new", replacing_root)
    with pytest.raises(ValueError, match="DIRECTORY_CHANGED"):
        archive.publish_toss_history(base, captures, **options)
    assert list(base.iterdir()) == []
    assert len(list(moved.iterdir())) == 1


def test_symlink_root_is_rejected_without_writing_target(tmp_path):
    captures, options = full_session()
    target, base = tmp_path / "target", tmp_path / "link"
    target.mkdir(mode=0o700)
    base.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError):
        archive.publish_toss_history(base, captures, **options)
    assert list(target.iterdir()) == []
