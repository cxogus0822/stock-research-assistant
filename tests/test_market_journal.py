"""Local normalized market capture only; synthetic messages, no broker access."""

import json
from datetime import datetime, timedelta, timezone

import pytest

import backend.app.market_journal as journal_module
from backend.app.market_journal import JournalError, MarketJournal, sanitize_message, verify_completed_journal

T = datetime(2026, 9, 23, 14, 0, tzinfo=timezone.utc)
MONO = 1000.0


def trade(price=42, timestamp=T, **extra):
    return {"topic": "trade:us:SOXL", "data": {"price": price, "volume": "100",
            "timestamp": timestamp.isoformat(), **extra}}


def book():
    return {"topic": "orderbook:us:SOXL", "data": {"timestamp": T.isoformat(),
            "bids": [{"price": "41.99", "volume": "1000"}],
            "asks": [{"price": "42.01", "volume": "2000"}]}}


@pytest.fixture
def make_journal(tmp_path):
    code = tmp_path / "strategy.py"
    code.write_text("# public implementation fixture\nVALUE = 1\n", encoding="utf-8")

    def make(**kwargs):
        return MarketJournal(tmp_path / "runs", symbols=("SOXL", "QQQ"), now=T,
                             deadline=T + timedelta(seconds=10), monotonic_start=MONO,
                             code_files={"backend/strategy.py": code}, **kwargs)
    return make


def finish(journal, reason="ENGINE_STOPPED", seconds=5):
    return journal.finish(reason, T + timedelta(seconds=seconds), monotonic_seconds=MONO + seconds)


def rows(journal):
    return [json.loads(line) for line in (journal.path / "events.jsonl").read_bytes().splitlines()]


def test_normalized_arrival_order_duplicates_and_reconnects_are_not_rewritten(make_journal):
    journal = make_journal()
    assert journal.record_status("CONNECTED", T, MONO)
    assert journal.record_message(trade(), T + timedelta(seconds=1), MONO + 1)
    assert journal.record_message(trade(), T + timedelta(seconds=1), MONO + 1)
    assert journal.record_status("DISCONNECTED", T + timedelta(seconds=2), MONO + 2)
    assert journal.record_status("RECONNECTING", T + timedelta(seconds=4), MONO + 4)
    finish(journal)
    recorded = rows(journal)
    assert [row["seq"] for row in recorded] == [1, 2, 3, 4, 5]
    assert recorded[1]["message"] == recorded[2]["message"]
    assert recorded[1]["received_at"] != recorded[1]["message"]["data"]["timestamp"]
    report = verify_completed_journal(journal.path)
    assert report["verified"] and report["status"] == "STOPPED" and report["events"] == 5
    assert not report["market_feed_complete"] and not report["execution_verified"]


def test_secret_and_account_fields_never_reach_any_journal_file(make_journal):
    secret = "DO_NOT_STORE_ACCOUNT_OR_CREDENTIAL_123456"
    journal = make_journal()
    message = trade(token=secret, account=secret, metadata={"secret": secret})
    message["authorization"] = secret
    assert journal.record_message(message, T, MONO)
    depth = book()
    depth["data"]["bids"][0]["account"] = secret
    assert journal.record_message(depth, T, MONO)
    assert not journal.record_message({"topic": "personal:order:" + secret, "data": {"token": secret}}, T, MONO)
    assert journal.record_message(trade(price=secret), T, MONO)
    assert journal.record_status(secret, T, MONO)
    finish(journal)
    for path in journal.path.rglob("*"):
        if path.is_file():
            assert secret.encode() not in path.read_bytes()
    assert journal.snapshot()["ignored"] == 1 and journal.snapshot()["rejected"] == 2
    assert verify_completed_journal(journal.path)["verified"]


def test_sanitizer_returns_an_owned_projection_and_ignores_nonallowlisted_topics():
    message = book()
    safe = sanitize_message(message, ["SOXL"])
    message["data"]["bids"][0]["price"] = "999"
    assert safe["data"]["bids"][0]["price"] == 41.99
    for topic in ("trade:SOXL", "trade:kr:SOXL", "trade:us:QQQ", "personal:order:1234"):
        assert sanitize_message({"topic": topic}, ["SOXL"]) is None


@pytest.mark.parametrize("message,code", [
    (None, "INVALID_FRAME"), ({"journal_rejection": []}, "INVALID_FRAME"), ({"journal_rejection": {}}, "INVALID_FRAME"),
    (trade(price=float("nan")), "INVALID_TRADE"), (trade(price=True), "INVALID_TRADE"),
    (trade(price="1" * 100), "INVALID_TRADE"),
    ({"topic": "trade:us:SOXL", "data": {}}, "INVALID_TRADE"),
    ({"topic": "orderbook:us:SOXL", "data": {"timestamp": T.isoformat(), "bids": [], "asks": []}}, "INVALID_ORDERBOOK"),
])
def test_invalid_frames_only_produce_fixed_rejection_metadata(message, code):
    assert sanitize_message(message, ["SOXL"]) == {"journal_rejection": code}


def test_excess_depth_is_not_silently_truncated_or_queued_as_large_payload():
    message = book()
    message["data"]["bids"] *= 11
    assert sanitize_message(message, ["SOXL"]) == {"journal_rejection": "DEPTH_LIMIT"}


def test_future_exchange_frame_is_rejected_but_genuinely_arriving_old_frame_is_preserved(make_journal):
    journal = make_journal()
    journal.record_message(trade(timestamp=T + timedelta(seconds=1)), T, MONO)
    journal.record_message(trade(timestamp=T - timedelta(minutes=5)), T + timedelta(seconds=1), MONO + 1)
    finish(journal)
    captured = rows(journal)
    assert captured[0]["kind"] == "rejected" and captured[0]["code"] == "FUTURE_EXCHANGE_TIME"
    assert captured[1]["received_at"] == (T + timedelta(seconds=1)).isoformat()
    assert captured[1]["message"]["data"]["timestamp"] == (T - timedelta(minutes=5)).isoformat()


def test_deadline_excludes_late_event_and_cannot_reopen_run(make_journal):
    journal = make_journal()
    journal.record_message(trade(), T, MONO)
    assert not journal.record_message(trade(), T + timedelta(seconds=10), MONO + 10)
    before = journal.snapshot()
    assert before["status"] == "COMPLETE" and before["events"] == 1
    assert not journal.record_message(trade(), T + timedelta(seconds=11), MONO + 11)
    assert finish(journal, "ENGINE_STOPPED", 12) == before
    assert verify_completed_journal(journal.path)["status"] == "COMPLETE"


def test_monotonic_deadline_cannot_be_extended_by_slow_wall_clock(make_journal):
    journal = make_journal()
    assert not journal.tick(T + timedelta(seconds=5), MONO + 10)
    seal = json.loads((journal.path / "seal.json").read_bytes())
    assert seal["status"] == "COMPLETE" and seal["deadline_basis"] == "MONOTONIC"
    assert verify_completed_journal(journal.path)["verified"]


@pytest.mark.parametrize("at,mono", [(T - timedelta(seconds=1), MONO), (T, MONO - 1), (T, float("nan"))])
def test_invalid_or_regressing_receipt_clock_fails_closed(make_journal, at, mono):
    journal = make_journal()
    with pytest.raises(JournalError, match="^JOURNAL_CLOCK_INVALID$"):
        journal.record_message(trade(), at, mono)
    assert journal.snapshot()["status"] == "FAILED"
    final = finish(journal, "DEADLINE", 12)
    assert final["status"] == "FAILED" and final["reason"] == "CLOCK_ERROR"
    assert verify_completed_journal(journal.path)["status"] == "FAILED"


def test_premature_deadline_finish_cannot_claim_completion(make_journal):
    journal = make_journal()
    with pytest.raises(JournalError, match="JOURNAL_DEADLINE_NOT_REACHED"):
        finish(journal, "DEADLINE", 1)
    assert journal.snapshot()["status"] == "RUNNING"
    finish(journal)


def test_total_byte_cap_includes_code_protocol_events_and_seal(make_journal):
    journal = make_journal(max_bytes=32768)
    for _ in range(1000):
        if not journal.record_message(book(), T, MONO):
            break
    assert journal.snapshot()["status"] == "LIMITED"
    total = sum(path.stat().st_size for path in journal.path.rglob("*") if path.is_file())
    assert total == journal.snapshot()["bytes"] <= 32768
    assert verify_completed_journal(journal.path)["status"] == "LIMITED"
    assert finish(journal, "DEADLINE", 12)["status"] == "LIMITED"


def test_separate_runs_are_exclusive_and_prior_bytes_never_change(make_journal):
    first = make_journal()
    first.record_message(trade(), T, MONO)
    finish(first)
    original = {p.relative_to(first.path): p.read_bytes() for p in first.path.rglob("*") if p.is_file()}
    second = make_journal()
    assert first.path != second.path
    finish(second)
    assert original == {p.relative_to(first.path): p.read_bytes() for p in first.path.rglob("*") if p.is_file()}


@pytest.mark.parametrize("target", ["event_edit", "event_truncate", "event_tail", "code", "protocol", "seal"])
def test_verifier_rejects_tamper_and_truncation(make_journal, target):
    journal = make_journal()
    journal.record_message(trade(), T, MONO)
    finish(journal)
    event_path = journal.path / "events.jsonl"
    if target == "event_edit":
        event_path.write_bytes(event_path.read_bytes().replace(b'42.0', b'43.0'))
    elif target == "event_truncate":
        event_path.write_bytes(event_path.read_bytes()[:-10])
    elif target == "event_tail":
        with event_path.open("ab") as stream:
            stream.write(b'{"unfinished":')
    elif target == "code":
        (journal.path / "code/backend/strategy.py").write_text("CHANGED = True\n")
    else:
        (journal.path / (target + ".json")).write_text("{}")
    with pytest.raises(JournalError, match="^JOURNAL_VERIFICATION_FAILED$"):
        verify_completed_journal(journal.path)


def test_unsealed_prefix_never_verifies_as_completed(make_journal):
    journal = make_journal()
    journal.record_message(trade(), T, MONO)
    with pytest.raises(JournalError, match="JOURNAL_VERIFICATION_FAILED"):
        verify_completed_journal(journal.path)
    finish(journal)


def test_disk_failure_is_sanitized_and_cannot_later_become_complete(make_journal):
    journal = make_journal()
    journal._events.close()

    class Broken:
        def write(self, _):
            raise OSError("sensitive path or response must not escape")

        def close(self):
            pass

    journal._events = Broken()
    with pytest.raises(JournalError, match="^JOURNAL_IO_ERROR$") as caught:
        journal.record_message(trade(), T, MONO)
    assert "sensitive" not in str(caught.value)
    assert journal.snapshot()["status"] == "FAILED"
    assert finish(journal, "DEADLINE", 12)["status"] == "FAILED"
    assert verify_completed_journal(journal.path)["status"] == "FAILED"


def test_finalize_failure_leaves_no_false_complete_seal(make_journal, monkeypatch):
    journal = make_journal()

    def fail(*_):
        raise OSError("private filesystem detail")

    monkeypatch.setattr(journal_module, "_exclusive", fail)
    with pytest.raises(JournalError, match="^JOURNAL_IO_ERROR$"):
        finish(journal, "DEADLINE", 12)
    assert journal.snapshot()["status"] == "FAILED" and not journal.snapshot()["sealed"]


def test_code_snapshot_path_and_secret_file_types_are_rejected(tmp_path):
    secret = tmp_path / ".env"
    secret.write_text("SECRET=private")
    for key, source in [("../secret.py", secret), ("snapshot.py", secret)]:
        with pytest.raises(JournalError, match="JOURNAL_SETUP_INVALID"):
            MarketJournal(tmp_path / "runs", symbols=["SOXL"], deadline=T + timedelta(seconds=10),
                          now=T, monotonic_start=MONO, code_files={key: source})


def test_snapshot_freshness_only_reports_written_arrivals(make_journal):
    journal = make_journal()
    assert journal.snapshot()["last_received_at"] is None
    journal.record_message({"topic": "personal:order:private"}, T, MONO)
    assert journal.snapshot()["last_received_at"] is None
    journal.record_status("CONNECTED", T + timedelta(seconds=1), MONO + 1)
    assert journal.snapshot()["last_received_at"] == (T + timedelta(seconds=1)).isoformat()
    finish(journal)


def test_continuing_clock_regression_cannot_create_a_completion_seal(make_journal):
    journal = make_journal()
    journal.record_message(trade(), T + timedelta(seconds=3), MONO + 3)
    with pytest.raises(JournalError, match="^JOURNAL_CLOCK_INVALID$"):
        journal.record_status("CONNECTED", T + timedelta(seconds=2), MONO + 4)
    with pytest.raises(JournalError, match="^JOURNAL_CLOCK_INVALID$"):
        finish(journal, "CLOCK_ERROR", 2)
    assert journal.snapshot()["status"] == "FAILED" and journal.snapshot()["reason"] == "CLOCK_ERROR"
    assert not (journal.path / "seal.json").exists()
    with pytest.raises(JournalError, match="^JOURNAL_VERIFICATION_FAILED$"):
        verify_completed_journal(journal.path)


def test_first_failure_reason_is_preserved_during_bad_final_clock(make_journal):
    journal = make_journal()
    journal._events.close()
    with pytest.raises(JournalError, match="^JOURNAL_IO_ERROR$"):
        journal.record_message(trade(), T, MONO)
    with pytest.raises(JournalError, match="^JOURNAL_CLOCK_INVALID$"):
        finish(journal, "DEADLINE", -1)
    assert journal.snapshot()["reason"] == "IO_ERROR"
    assert finish(journal, "DEADLINE", 12)["reason"] == "IO_ERROR"
    assert verify_completed_journal(journal.path)["status"] == "FAILED"


def rewrite_empty_archive(journal, target, field, value):
    """Keep byte counts and hashes consistent to exercise schema checks themselves."""
    protocol = json.loads((journal.path / "protocol.json").read_bytes())
    seal = json.loads((journal.path / "seal.json").read_bytes())
    chosen = protocol if target == "protocol" else seal
    chosen[field] = value
    protocol_raw = journal_module._encoded(protocol) + b"\n"
    (journal.path / "protocol.json").write_bytes(protocol_raw)
    seal["protocol_sha256"] = seal["last_hash"] = journal_module._hash(protocol_raw)
    base = sum(p.stat().st_size for p in journal.path.rglob("*") if p.is_file() and p.name != "seal.json")
    for _ in range(5):
        seal["seal_sha256"] = journal_module._hash(journal_module._encoded({k: v for k, v in seal.items() if k != "seal_sha256"}))
        raw = journal_module._encoded(seal) + b"\n"
        total = base + len(raw)
        if seal["total_bytes"] == total:
            break
        seal["total_bytes"] = total
    (journal.path / "seal.json").write_bytes(raw)


@pytest.mark.parametrize("target,field,value", [
    ("protocol", "market_feed_complete", True), ("protocol", "execution_verified", True),
    ("protocol", "version", True), ("protocol", "max_depth", 1000),
    ("protocol", "max_row_bytes", 99999999), ("protocol", "max_bytes", 999999999),
    ("protocol", "duration_seconds", True), ("protocol", "capture_kind", "FULL_FEED"),
    ("protocol", "symbols", ["SOXL", "SOXL"]), ("protocol", "code_files", []),
    ("protocol", "monotonic_start", "1000.0"), ("protocol", "unexpected", "untrusted"),
    ("seal", "market_feed_complete", True), ("seal", "execution_verified", True),
    ("seal", "events", False), ("seal", "ignored", -1),
    ("seal", "deadline_basis", "UTC"), ("seal", "monotonic_finished", "1005.0"),
    ("seal", "unexpected", "untrusted"),
])
def test_verifier_rejects_invalid_metadata_even_with_consistent_hashes(make_journal, target, field, value):
    journal = make_journal()
    finish(journal)
    rewrite_empty_archive(journal, target, field, value)
    with pytest.raises(JournalError, match="^JOURNAL_VERIFICATION_FAILED$"):
        verify_completed_journal(journal.path)


@pytest.mark.parametrize("name,limit", [("protocol.json", journal_module.MAX_METADATA_BYTES),
                                        ("seal.json", journal_module.SEAL_RESERVE)])
def test_verifier_checks_oversized_metadata_before_opening_it(make_journal, monkeypatch, name, limit):
    journal = make_journal()
    finish(journal)
    path = journal.path / name
    path.write_bytes(b" " * (limit + 1))
    original_open = journal_module.Path.open

    def guarded_open(self, *args, **kwargs):
        if self == path:
            pytest.fail("oversized metadata should be rejected from stat before open")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(journal_module.Path, "open", guarded_open)
    with pytest.raises(JournalError, match="^JOURNAL_VERIFICATION_FAILED$"):
        verify_completed_journal(journal.path)
