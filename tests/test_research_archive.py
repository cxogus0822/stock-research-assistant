import json
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError

import pytest

from backend.app import research_archive as archive

RECEIPT = datetime(2026, 9, 23, 0, 0, tzinfo=timezone.utc)


def payload(symbol="SOXL", interval="5m", close=100):
    return json.dumps({"chart": {"error": None, "result": [{
        "meta": {"symbol": symbol, "dataGranularity": interval}, "timestamp": [1789997400],
        "indicators": {"quote": [{"open": [100], "high": [max(100, close)],
                                    "low": [min(100, close)], "close": [close], "volume": [1000]}]}
    }]}}).encode()


def test_revisions_are_immutable_and_asof_does_not_leak_new_revision(tmp_path):
    original = archive.archive_snapshot(tmp_path, "SOXL", "5m", payload(), RECEIPT)
    revised = archive.archive_snapshot(tmp_path, "SOXL", "5m", payload(close=101), RECEIPT + timedelta(days=1))
    assert original["data_sha256"] != revised["data_sha256"]
    assert len(list((tmp_path / "raw").glob("*.json"))) == 2
    assert archive.latest_snapshot(tmp_path, "SOXL", "5m", RECEIPT) == original
    assert archive.latest_snapshot(tmp_path, "SOXL", "5m", RECEIPT - timedelta(seconds=1)) is None
    assert archive.latest_snapshot(tmp_path, "SOXL", "5m") == revised
    assert archive.load_snapshot(tmp_path, original)["chart"]["result"][0]["indicators"]["quote"][0]["close"] == [100]


def test_identical_content_reuses_file_but_retains_each_receipt(tmp_path):
    first = archive.archive_snapshot(tmp_path, "SOXL", "5m", payload(), RECEIPT)
    raw_path = tmp_path / first["path"]
    before_mtime = raw_path.stat().st_mtime_ns
    archive.archive_snapshot(tmp_path, "SOXL", "5m", payload(), RECEIPT + timedelta(seconds=1))
    assert raw_path.stat().st_mtime_ns == before_mtime
    assert len(archive.read_manifest(tmp_path)) == 2
    assert archive.archive_status(tmp_path)["pairs"][0]["unique_revisions"] == 1


@pytest.mark.parametrize("delta", [0, -1])
def test_duplicate_or_backwards_clock_rejected_before_new_files(tmp_path, delta):
    archive.archive_snapshot(tmp_path, "SOXL", "5m", payload(), RECEIPT)
    with pytest.raises(archive.ArchiveClockError):
        archive.archive_snapshot(tmp_path, "SOXL", "5m", payload(close=110), RECEIPT + timedelta(seconds=delta))
    assert len(list((tmp_path / "raw").glob("*.json"))) == 1
    assert len(archive.read_manifest(tmp_path)) == 1


def test_failure_cannot_masquerade_as_latest_success_or_leak_details(tmp_path):
    first = archive.archive_snapshot(tmp_path, "SOXL", "5m", payload(), RECEIPT)
    error = URLError("password=secret https://private.example/account/123")
    failure = archive.archive_failure(tmp_path, "SOXL", "5m", error, RECEIPT + timedelta(seconds=1))
    assert failure["error_code"] == "network_error" and "data_sha256" not in failure
    assert "secret" not in (tmp_path / "manifest.jsonl").read_text()
    assert archive.latest_snapshot(tmp_path, "SOXL", "5m") == first
    status = archive.archive_status(tmp_path)["pairs"][0]
    assert status["latest_attempt"]["status"] == "error" and status["latest_success"] == first
    with pytest.raises(archive.ArchiveError):
        archive.load_snapshot(tmp_path, failure)


def test_wrong_symbol_interval_invalid_payload_and_allowlist(tmp_path):
    for raw in (b"not json", b'{"chart":[]}', payload("TQQQ"), payload(interval="1d"),
                b'{"chart":{"error":{"code":"x"}}}'):
        with pytest.raises(archive.ArchiveError):
            archive.archive_snapshot(tmp_path, "SOXL", "5m", raw, RECEIPT)
    with pytest.raises(archive.ArchiveError):
        archive.request_url("SPY", "5m")
    with pytest.raises(archive.ArchiveError):
        archive.request_url("SOXL", "1m")
    with pytest.raises(archive.ArchiveError):
        archive.utc_time(datetime(2026, 9, 23))
    assert not (tmp_path / "manifest.jsonl").exists()


def test_all_null_quotes_are_failed_payloads_not_successful_snapshots(tmp_path):
    raw = json.loads(payload())
    raw["chart"]["result"][0]["indicators"]["quote"][0] = {
        key: [None] for key in ("open", "high", "low", "close", "volume")
    }
    with pytest.raises(archive.ArchiveError, match="complete numeric"):
        archive.archive_snapshot(tmp_path, "SOXL", "5m", json.dumps(raw).encode(), RECEIPT)
    assert not (tmp_path / "manifest.jsonl").exists()


def test_tampered_content_or_traversal_is_rejected(tmp_path):
    first = archive.archive_snapshot(tmp_path, "SOXL", "5m", payload(), RECEIPT)
    with pytest.raises(archive.ArchiveError):
        archive.load_snapshot(tmp_path, {**first, "path": "../secret.json"})
    (tmp_path / first["path"]).write_bytes(payload(close=999))
    with pytest.raises(archive.ArchiveError):
        archive.load_snapshot(tmp_path, first)
    with pytest.raises(archive.ArchiveError):
        archive.archive_snapshot(tmp_path, "SOXL", "5m", payload(), RECEIPT + timedelta(seconds=1))


def test_atomic_manifest_failure_preserves_previous_history(tmp_path, monkeypatch):
    archive.archive_snapshot(tmp_path, "SOXL", "5m", payload(), RECEIPT)
    before = (tmp_path / "manifest.jsonl").read_bytes()
    replace = archive.os.replace

    def fail_manifest(src, dst):
        if str(dst).endswith("manifest.jsonl"):
            raise OSError("simulated atomic replace failure")
        return replace(src, dst)

    monkeypatch.setattr(archive.os, "replace", fail_manifest)
    with pytest.raises(OSError):
        archive.archive_snapshot(tmp_path, "SOXL", "5m", payload(close=101), RECEIPT + timedelta(seconds=1))
    assert (tmp_path / "manifest.jsonl").read_bytes() == before
    assert not list(tmp_path.glob(".archive-*"))
    assert len(archive.read_manifest(tmp_path)) == 1


def test_concurrent_writer_cannot_enter(tmp_path):
    with archive._process_lock():
        with pytest.raises(archive.ArchiveError, match="process lock"):
            archive.archive_snapshot(tmp_path, "SOXL", "5m", payload(), RECEIPT)


def test_partial_manifest_is_never_silently_repaired(tmp_path):
    (tmp_path / "manifest.jsonl").write_bytes(b'{"received_at":')
    with pytest.raises(archive.ArchiveError, match="incomplete"):
        archive.read_manifest(tmp_path)


def test_collection_only_four_allowed_requests_and_safe_failures(tmp_path, monkeypatch):
    requests = []

    def fake_fetch(symbol, interval):
        requests.append((symbol, interval))
        if (symbol, interval) == ("SOXL", "1d"):
            raise HTTPError("https://secret", 429, "secret", {}, None)
        return payload(symbol, interval)

    monkeypatch.setattr(archive, "fetch_public", fake_fetch)
    rows = archive.collect_archive(tmp_path)
    assert requests == [("SOXL", "5m"), ("SOXL", "1d"), ("TQQQ", "5m"), ("TQQQ", "1d")]
    assert len(rows) == 4 and rows[1]["error_code"] == "http_429"
    assert len(list((tmp_path / "raw").glob("*.json"))) == 3


def test_fetch_has_timeout_size_cap_and_no_broker_access(monkeypatch):
    called = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size):
            called["limit"] = size
            return payload()

    def fake_open(request, timeout):
        called.update(url=request.full_url, timeout=timeout)
        return Response()

    monkeypatch.setattr(archive, "urlopen", fake_open)
    archive.fetch_public("SOXL", "5m")
    assert called["timeout"] == 30 and called["limit"] == archive.MAX_RESPONSE_BYTES + 1
    assert called["url"].startswith("https://query1.finance.yahoo.com/v8/finance/chart/SOXL?")
