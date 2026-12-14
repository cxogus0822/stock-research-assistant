"""Filesystem and pinned-lineage tests; synthetic provider bytes, no network."""
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from backend.app import noise_evidence_archive as archive
from tests.test_noise_yahoo_parser import bind, source_fixture


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def inputs():
    captures = []
    for interval in ("5m", "1d"):
        payload, received = source_fixture(interval=interval)
        raw, receipt = bind(payload, received)
        captures.append((raw, canonical(receipt)))
    return captures, received


def publish(tmp_path):
    captures, received = inputs()
    base = tmp_path / "archive"
    result = archive.publish_evidence(base, captures, symbol="SOXL", day="2026-08-04", as_of=received)
    return base, result, received, captures


def file_for(base, result, kind):
    directory = base / result.archive_id
    if kind in ("raw", "receipts"):
        return next((directory / kind).iterdir())
    return directory / kind


def reseal_manifest(base, result, mutate):
    directory = base / result.archive_id
    path = directory / "manifest.json"
    manifest = json.loads(path.read_bytes())
    mutate(manifest)
    raw = canonical(manifest)
    path.write_bytes(raw)
    new_id = hashlib.sha256(raw).hexdigest()
    directory.rename(base / new_id)
    return new_id


def snapshot(base):
    return {str(p.relative_to(base)): (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
            for p in base.rglob("*") if p.is_file()}


def test_publish_reload_preserves_exact_bytes_copies_report_and_refuses_runtime(tmp_path):
    base, result, received, captures = publish(tmp_path)
    directory = base / result.archive_id
    assert hashlib.sha256((directory / "manifest.json").read_bytes()).hexdigest() == result.archive_id
    for raw, receipt in captures:
        assert (directory / "raw" / (hashlib.sha256(raw).hexdigest() + ".json")).read_bytes() == raw
        assert (directory / "receipts" / (hashlib.sha256(receipt).hexdigest() + ".json")).read_bytes() == receipt
    before = snapshot(base)
    loaded = archive.load_evidence(base, result.archive_id, as_of=received + timedelta(days=1))
    assert loaded.report() == result.report()
    assert loaded.report()["runtime_eligible"] is False
    assert loaded.report()["price_basis"] == "yahoo_chart_quote_usd"
    assert loaded.report()["sessions"][0]["day"] == "2026-08-03"
    mutable = loaded.report()
    mutable["sources"]["5m"]["sessions"][0]["bars"][0]["close"] = -1
    assert loaded.report() == result.report()
    with pytest.raises(archive.NoiseEvidenceError, match="PRICE_BASIS_NOT_ATTESTED"):
        loaded.runtime_context()
    assert snapshot(base) == before


def test_capture_order_is_irrelevant_but_duplicate_publication_never_overwrites(tmp_path):
    base, result, received, captures = publish(tmp_path)
    before = snapshot(base)
    with pytest.raises(archive.NoiseEvidenceError, match="ALREADY_EXISTS"):
        archive.publish_evidence(base, list(reversed(captures)), symbol="SOXL", day="2026-08-04", as_of=received)
    assert snapshot(base) == before
    separate = archive.publish_evidence(tmp_path / "other", list(reversed(captures)),
                                        symbol="SOXL", day="2026-08-04", as_of=received)
    assert separate.archive_id == result.archive_id


def test_not_available_before_original_evaluation_clock(tmp_path):
    base, result, received, _ = publish(tmp_path)
    with pytest.raises(archive.NoiseEvidenceError, match="NOT_YET_AVAILABLE"):
        archive.load_evidence(base, result.archive_id, as_of=received - timedelta(microseconds=1))


@pytest.mark.parametrize("kind", ["raw", "receipts", "manifest.json", "report.json"])
def test_changed_file_rejected_and_loader_does_not_repair(tmp_path, kind):
    base, result, received, _ = publish(tmp_path)
    path = file_for(base, result, kind)
    changed = path.read_bytes() + b" "
    path.write_bytes(changed)
    before = snapshot(base)
    with pytest.raises(archive.NoiseEvidenceError):
        archive.load_evidence(base, result.archive_id, as_of=received)
    assert snapshot(base) == before and path.read_bytes() == changed


def test_resealed_runtime_claim_still_fails_independent_derivation(tmp_path):
    base, result, received, _ = publish(tmp_path)
    report_path = base / result.archive_id / "report.json"
    report = json.loads(report_path.read_bytes())
    report.update(runtime_eligible=True, price_basis="unadjusted_usd", refusal_reasons=[])
    raw = canonical(report)
    report_path.write_bytes(raw)
    new_id = reseal_manifest(base, result, lambda manifest: manifest.update(report_sha256=hashlib.sha256(raw).hexdigest()))
    with pytest.raises(archive.NoiseEvidenceError, match="DERIVATION_MISMATCH"):
        archive.load_evidence(base, new_id, as_of=received)


def test_manifest_duplicate_nested_key_rejected_even_with_matching_content_id(tmp_path):
    base, result, received, _ = publish(tmp_path)
    directory = base / result.archive_id
    path = directory / "manifest.json"
    raw = path.read_bytes().replace(b'"raw_size":', b'"raw_size":1,"raw_size":', 1)
    path.write_bytes(raw)
    new_id = hashlib.sha256(raw).hexdigest()
    directory.rename(base / new_id)
    with pytest.raises(archive.NoiseEvidenceError, match="JSON_INVALID"):
        archive.load_evidence(base, new_id, as_of=received)


@pytest.mark.parametrize("kind", ["raw", "receipts", "manifest.json", "report.json"])
@pytest.mark.parametrize("change", ["symlink", "hardlink", "readable_by_others"])
def test_unsafe_file_ownership_links_and_modes_fail_even_with_matching_hash(tmp_path, kind, change):
    base, result, received, _ = publish(tmp_path)
    path = file_for(base, result, kind)
    if change == "readable_by_others":
        path.chmod(0o644)
    elif change == "symlink":
        saved = tmp_path / "external.json"
        path.rename(saved)
        path.symlink_to(saved)
    else:
        os.link(path, tmp_path / "other-link.json")
    with pytest.raises(archive.NoiseEvidenceError):
        archive.load_evidence(base, result.archive_id, as_of=received)


@pytest.mark.parametrize("kind", ["root", "archive", "raw", "receipts", "ancestor"])
def test_symlink_directory_rejected_without_following(tmp_path, kind):
    base, result, received, _ = publish(tmp_path)
    if kind == "ancestor":
        alias = tmp_path / "ancestor-link"
        alias.symlink_to(tmp_path, target_is_directory=True)
        load_base = alias / base.name
    else:
        path = base if kind == "root" else base / result.archive_id if kind == "archive" else base / result.archive_id / kind
        moved = tmp_path / "moved"
        path.rename(moved)
        path.symlink_to(moved, target_is_directory=True)
        load_base = base
    with pytest.raises(archive.NoiseEvidenceError):
        archive.load_evidence(load_base, result.archive_id, as_of=received)


@pytest.mark.parametrize("where", ["", "raw", "receipts"])
def test_extra_file_in_published_bundle_is_not_ignored(tmp_path, where):
    base, result, received, _ = publish(tmp_path)
    target = base / result.archive_id / where / "extra.json"
    target.write_bytes(b"{}")
    target.chmod(0o600)
    with pytest.raises(archive.NoiseEvidenceError, match="FILES_INVALID"):
        archive.load_evidence(base, result.archive_id, as_of=received)


@pytest.mark.parametrize("bad_id", ["../outside", "/tmp/outside", "A" * 64, "f" * 63, "f" * 65])
def test_archive_id_cannot_escape_root(tmp_path, bad_id):
    with pytest.raises(archive.NoiseEvidenceError, match="DIGEST_INVALID"):
        archive.load_evidence(tmp_path / "missing", bad_id, as_of="2026-08-04T00:00:00Z")
    assert list(tmp_path.iterdir()) == []


def test_missing_archive_load_does_not_create_root(tmp_path):
    base = tmp_path / "missing"
    with pytest.raises(archive.NoiseEvidenceError, match="FILESYSTEM_INVALID"):
        archive.load_evidence(base, "f" * 64, as_of="2026-08-04T00:00:00Z")
    assert not base.exists()


def test_read_raw_limit_enforced_before_open_file_body_is_read(tmp_path, monkeypatch):
    base, result, received, _ = publish(tmp_path)
    raw_path = file_for(base, result, "raw")
    maximum = archive.MAX_RAW
    with raw_path.open("r+b") as out:
        out.truncate(maximum + 1)
    original = archive.os.read
    oversized_fd = []

    def guarded_read(fd, count):
        if os.fstat(fd).st_size > maximum:
            oversized_fd.append(fd)
            pytest.fail("oversized raw file must be rejected before read")
        return original(fd, count)

    monkeypatch.setattr(archive.os, "read", guarded_read)
    with pytest.raises(archive.NoiseEvidenceError, match="SIZE_INVALID"):
        archive.load_evidence(base, result.archive_id, as_of=received)
    assert not oversized_fd


@pytest.mark.parametrize("phase", ["write", "publish"])
def test_failure_never_exposes_new_archive_or_overwrites_prior_archive(tmp_path, monkeypatch, phase):
    base, result, received, captures = publish(tmp_path)
    before = snapshot(base / result.archive_id)
    if phase == "write":
        original = archive._write

        def failed_write(parent, name, raw):
            original(parent, name, raw)
            raise archive.NoiseEvidenceError("NOISE_EVIDENCE_INJECTED_WRITE_FAILURE")

        monkeypatch.setattr(archive, "_write", failed_write)
    else:
        def failed_publish(*args):
            raise archive.NoiseEvidenceError("NOISE_EVIDENCE_INJECTED_PUBLISH_FAILURE")
        monkeypatch.setattr(archive, "_rename_new", failed_publish)
    with pytest.raises(archive.NoiseEvidenceError):
        archive.publish_evidence(base, captures, symbol="SOXL", day="2026-08-04", as_of=received + timedelta(seconds=1))
    assert snapshot(base / result.archive_id) == before
    assert {p.name for p in base.iterdir() if not p.name.startswith(".stage-")} == {result.archive_id}
    assert archive.load_evidence(base, result.archive_id, as_of=received).report() == result.report()


def test_concurrent_same_bundle_publication_has_one_winner_and_no_replacement(tmp_path):
    captures, received = inputs()
    base = tmp_path / "archive"

    def once():
        try:
            return archive.publish_evidence(base, captures, symbol="SOXL", day="2026-08-04", as_of=received)
        except archive.NoiseEvidenceError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: once(), range(2)))
    winners = [value for value in results if isinstance(value, archive.EvidenceArchive)]
    failures = [value for value in results if isinstance(value, archive.NoiseEvidenceError)]
    assert len(winners) == len(failures) == 1
    assert str(failures[0]) in {"NOISE_EVIDENCE_ALREADY_EXISTS", "NOISE_EVIDENCE_WRITER_BUSY"}
    assert {p.name for p in base.iterdir()} == {winners[0].archive_id}
    assert archive.load_evidence(base, winners[0].archive_id, as_of=received).report() == winners[0].report()


def make_source(tmp_path):
    root = tmp_path / "source"
    root.mkdir(mode=0o755)
    (root / "raw").mkdir(mode=0o755)
    rows = []
    for index, interval in enumerate(("5m", "1d")):
        payload, received = source_fixture(interval=interval)
        raw, receipt = bind(payload, received + timedelta(seconds=index))
        (root / receipt["path"]).write_bytes(raw)
        (root / receipt["path"]).chmod(0o644)
        line = (json.dumps(receipt, sort_keys=True, indent=None) + "\n").encode()
        rows.append((raw, receipt, line))
    (root / "manifest.jsonl").write_bytes(b"".join(row[2] for row in rows))
    (root / "manifest.jsonl").chmod(0o644)
    return root, rows, received + timedelta(seconds=2)


def test_source_import_preserves_exact_receipt_whitespace_and_raw_without_restamping(tmp_path):
    root, rows, as_of = make_source(tmp_path)
    before = snapshot(root)
    captures = archive.read_yahoo_captures(root, "SOXL", as_of=as_of)
    assert captures == [(raw, line) for raw, _, line in rows]
    assert snapshot(root) == before
    published = archive.publish_evidence(tmp_path / "published", captures,
                                         symbol="SOXL", day="2026-08-04", as_of=as_of)
    for raw, receipt, line in rows:
        copied = tmp_path / "published" / published.archive_id / "receipts" / (hashlib.sha256(line).hexdigest() + ".json")
        assert copied.read_bytes() == line
        assert published.report()["sources"][receipt["interval"]]["received_at"] == receipt["received_at"]


def test_source_import_selects_latest_available_success_and_keeps_later_error_separate(tmp_path):
    root, rows, as_of = make_source(tmp_path)
    payload, received = source_fixture()
    payload["chart"]["result"][0]["indicators"]["quote"][0]["close"][0] = 101.
    revised_raw, revised = bind(payload, received + timedelta(seconds=3))
    revised_line = canonical(revised) + b"\n"
    (root / revised["path"]).write_bytes(revised_raw)
    (root / revised["path"]).chmod(0o644)
    failed = {key: revised[key] for key in ("schema_version", "provider", "symbol", "interval", "request_sha256")}
    failed.update(status="error", received_at=(received + timedelta(seconds=4)).isoformat(), error_code="request_timeout")
    with (root / "manifest.jsonl").open("ab") as out:
        out.write(revised_line + canonical(failed) + b"\n")
    assert archive.read_yahoo_captures(root, "SOXL", as_of=as_of) == [(raw, line) for raw, _, line in rows]
    later = archive.read_yahoo_captures(root, "SOXL", as_of=received + timedelta(seconds=5))
    assert later == [(revised_raw, revised_line), (rows[1][0], rows[1][2])]


@pytest.mark.parametrize("change", ["missing_newline", "duplicate_key", "invalid_utf8", "reversed", "same_receipt", "nonfinite"])
def test_source_import_rejects_malformed_or_uncommitted_manifest(tmp_path, change):
    root, rows, as_of = make_source(tmp_path)
    path = root / "manifest.jsonl"
    raw = path.read_bytes()
    if change == "missing_newline":
        raw = raw[:-1]
    elif change == "duplicate_key":
        raw = raw.replace(b'"symbol":', b'"symbol":"TQQQ","symbol":', 1)
    elif change == "invalid_utf8":
        raw += b"\xff\n"
    elif change == "reversed":
        raw = rows[1][2] + rows[0][2]
    elif change == "same_receipt":
        second = dict(rows[1][1], received_at=rows[0][1]["received_at"])
        raw = rows[0][2] + canonical(second) + b"\n"
    else:
        raw = raw.replace(b'"timestamp_count": 78', b'"timestamp_count": NaN', 1)
    path.write_bytes(raw)
    before = snapshot(root)
    with pytest.raises(archive.NoiseEvidenceError):
        archive.read_yahoo_captures(root, "SOXL", as_of=as_of)
    assert snapshot(root) == before


@pytest.mark.parametrize("change", ["raw_symlink", "manifest_symlink", "raw_hardlink", "raw_hash", "request_hash", "world_writable"])
def test_source_import_rejects_unsafe_or_unbound_original_evidence(tmp_path, change):
    root, rows, as_of = make_source(tmp_path)
    raw_path = root / rows[0][1]["path"]
    if change in {"raw_symlink", "manifest_symlink"}:
        path = raw_path if change == "raw_symlink" else root / "manifest.jsonl"
        moved = tmp_path / "original.json"
        path.rename(moved)
        path.symlink_to(moved)
    elif change == "raw_hardlink":
        os.link(raw_path, tmp_path / "other.json")
    elif change == "raw_hash":
        raw_path.write_bytes(raw_path.read_bytes() + b" ")
    elif change == "request_hash":
        changed = dict(rows[0][1], request_sha256="f" * 64)
        (root / "manifest.jsonl").write_bytes(canonical(changed) + b"\n" + rows[1][2])
    else:
        raw_path.chmod(0o666)
    with pytest.raises(ValueError):
        archive.read_yahoo_captures(root, "SOXL", as_of=as_of)


def test_root_replacement_during_load_is_detected_before_returning_result(tmp_path, monkeypatch):
    base, result, received, _ = publish(tmp_path)
    original = archive._derive

    def replace_root(*args, **kwargs):
        value = original(*args, **kwargs)
        base.rename(tmp_path / "old-root")
        base.mkdir(mode=0o700)
        return value

    monkeypatch.setattr(archive, "_derive", replace_root)
    with pytest.raises(archive.NoiseEvidenceError, match="DIRECTORY_CHANGED"):
        archive.load_evidence(base, result.archive_id, as_of=received)


def test_raw_file_metadata_change_while_reading_is_rejected(tmp_path, monkeypatch):
    base, result, received, _ = publish(tmp_path)
    path = file_for(base, result, "raw")
    info = path.stat()
    original = archive.os.read
    changed = False

    def changing_read(fd, count):
        nonlocal changed
        chunk = original(fd, count)
        current = os.fstat(fd)
        if not changed and (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
            changed = True
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1))
        return chunk

    monkeypatch.setattr(archive.os, "read", changing_read)
    with pytest.raises(archive.NoiseEvidenceError, match="FILE_CHANGED"):
        archive.load_evidence(base, result.archive_id, as_of=received)
    assert changed
