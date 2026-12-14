"""Causal diagnostics of immutable synthetic bytes; no broker/network access."""

from datetime import datetime, timedelta, timezone

import pytest

from backend.app.journal_diagnostics import (
    JournalDiagnosticsError,
    analyze_prefix,
    validate_prefix,
)
from backend.app.market_journal import MAX_DEPTH, MAX_ROW_BYTES, MarketJournal, _encoded, _hash

T = datetime(2026, 9, 23, 14, tzinfo=timezone.utc)
MONO = 1000.0


def at(seconds):
    return (T + timedelta(seconds=seconds)).isoformat()


def message(kind="trade", *, exchange=0, received=None, symbol="SOXL", price=42.0, volume=1.0):
    received = exchange if received is None else received
    data = {"timestamp": at(exchange)}
    if kind == "trade":
        data.update(price=price, volume=volume)
    else:
        data.update(bids=[{"price": 41.99, "volume": 100.0}], asks=[{"price": 42.01, "volume": 100.0}])
    return {"kind": "message", "received_at": at(received), "monotonic_seconds": MONO + received,
            "message": {"topic": f"{kind}:us:{symbol}", "data": data}}


def status(value, seconds=0):
    return {"kind": "status", "received_at": at(seconds), "monotonic_seconds": MONO + seconds, "status": value}


def rejected(seconds=0, code="INVALID_TRADE"):
    return {"kind": "rejected", "received_at": at(seconds), "monotonic_seconds": MONO + seconds, "code": code}


def prefix(events=(), **protocol_overrides):
    p = {
        "version": 1, "started_at": at(0), "deadline": at(3600), "monotonic_start": MONO,
        "duration_seconds": 3600.0, "symbols": ["SOXL", "QQQ"], "max_bytes": 128 * 1024 * 1024,
        "max_row_bytes": MAX_ROW_BYTES, "max_depth": MAX_DEPTH,
        "capture_kind": "NORMALIZED_CALLBACK_ARRIVALS", "market_feed_complete": False,
        "execution_verified": False, "code_files": [{"path": "code/engine.py", "bytes": 10, "sha256": "0" * 64}],
        **protocol_overrides,
    }
    protocol_raw = _encoded(p) + b"\n"
    previous, chunks = _hash(protocol_raw), []
    for index, event in enumerate(events, 1):
        row = {"seq": index, "prev_hash": previous, **event}
        row["hash"] = _hash(_encoded(row))
        chunks.append(_encoded(row) + b"\n")
        previous = row["hash"]
    return protocol_raw, b"".join(chunks)


def soxl(events):
    return analyze_prefix(*prefix(events))["symbols"]["SOXL"]


def test_empty_prefix_is_explicitly_unavailable_and_never_terminal_or_execution_evidence():
    report = analyze_prefix(*prefix())
    assert report["status"] == "PREFIX_ONLY" and report["events"] == 0
    for key in ("terminal_seal_verified", "code_snapshots_verified", "market_feed_complete", "execution_verified",
                "quote_checks_are_execution_eligibility", "missing_exchange_messages_inferred"):
        assert report[key] is False
    assert report["first_received_at"] is None and report["last_received_at"] is None
    assert report["symbols"]["SOXL"]["available"] is False
    assert report["symbols"]["SOXL"]["trade_age_seconds"] == dict(count=0, min=None, p50=None, p95=None, max=None, mean=None)


def test_actual_journal_bytes_remain_prefix_only_even_after_source_finishes(tmp_path):
    code = tmp_path / "engine.py"
    code.write_text("VALUE = 1\n")
    journal = MarketJournal(tmp_path / "runs", now=T, deadline=T + timedelta(hours=1),
                            monotonic_start=MONO, symbols=["SOXL"], code_files={"engine.py": code})
    journal.record_message(message()["message"], T, MONO)
    protocol_raw = (journal.path / "protocol.json").read_bytes()
    events_raw = (journal.path / "events.jsonl").read_bytes()
    journal.finish("DEADLINE", T + timedelta(hours=1), monotonic_seconds=MONO + 3600)
    report = validate_prefix(protocol_raw, events_raw)
    assert report["status"] == "PREFIX_ONLY" and report["events"] == 1
    assert report["terminal_seal_verified"] is False and report["code_snapshots_verified"] is False


def test_only_preceding_books_count_and_distinct_same_exchange_time_arrivals_remain_ordered():
    item = soxl([message(), message("orderbook"), message(price=41.0), message(price=40.0)])
    assert item["trade_arrivals"] == item["candidate_trade_frames"] == 3
    assert item["quote_checks"]["absent"] == 1 and item["quote_checks"]["eligible"] == 2
    assert item["exact_duplicate_trade_frames"] == 0


def test_book_future_relative_to_trade_is_excluded_despite_preceding_arrival():
    item = soxl([message("orderbook", exchange=2), message(exchange=1, received=2.1)])
    assert item["quote_checks"]["future_exchange"] == 1
    assert item["quote_checks"]["eligible"] == 0


def test_delayed_book_and_trade_arriving_together_cannot_fake_freshness():
    item = soxl([message("orderbook", exchange=0, received=10), message(exchange=1, received=10)])
    assert item["quote_checks"]["stale_receipt"] == 1
    assert item["quote_checks"]["eligible"] == 0
    assert item["book_age_seconds"]["p50"] == 10
    assert item["trade_age_seconds"]["p50"] == 9


def test_quote_age_bound_is_inclusive_and_has_explicit_stale_categories():
    item = soxl([message("orderbook"), message(exchange=2), message(exchange=2.1),
                 message("orderbook", exchange=3), message(exchange=4, received=5.1)])
    assert item["quote_checks"] == dict(eligible=1, absent=0, future_exchange=0, stale_exchange=1, stale_receipt=1)


def test_duplicate_and_older_trade_frames_do_not_replace_accepted_time():
    item = soxl([message("orderbook"), message(exchange=1), message(exchange=1, received=1.1),
                 message(exchange=0, received=1.2), message(exchange=1, received=1.3, price=41.0)])
    assert item["trade_arrivals"] == 4
    assert item["exact_duplicate_trade_frames"] == 1 and item["older_trade_frames"] == 1
    assert item["candidate_trade_frames"] == item["quote_checks"]["eligible"] == 2


@pytest.mark.parametrize("reset", [status("DISCONNECTED", 1), status("RECONNECTING", 1), rejected(1)])
def test_disconnect_and_unknown_symbol_rejection_reset_all_books(reset):
    events = [message("orderbook"), message("orderbook", symbol="QQQ"), reset,
              message(exchange=1), message(exchange=1, symbol="QQQ")]
    report = analyze_prefix(*prefix(events))
    assert all(x["quote_checks"]["absent"] == 1 for x in report["symbols"].values())
    assert sum(report["book_resets"].values()) == 1


def test_reconnect_resets_exact_frame_window_but_does_not_allow_older_trade_time():
    item = soxl([message(exchange=1), status("DISCONNECTED", 1), status("CONNECTED", 1),
                 message(exchange=1), message(exchange=0, received=1)])
    assert item["candidate_trade_frames"] == 2 and item["older_trade_frames"] == 1
    assert item["exact_duplicate_trade_frames"] == 0


def test_rejected_unknown_symbol_frame_does_not_reset_trade_dedup_window():
    item = soxl([message(), rejected(), message()])
    assert item["candidate_trade_frames"] == 1 and item["exact_duplicate_trade_frames"] == 1


def test_older_books_invalidate_cache_and_never_replace_newer_exchange_watermark():
    item = soxl([message("orderbook", exchange=2), message("orderbook", exchange=1, received=2),
                 message("orderbook", exchange=1.5, received=2), message(exchange=2),
                 message("orderbook", exchange=2), message(exchange=2, price=41.0)])
    assert item["older_book_frames"] == 2
    assert item["quote_checks"]["absent"] == 1 and item["quote_checks"]["eligible"] == 1


def test_duplicates_use_bounded_2000_frame_window_without_fabricating_a_vendor_id():
    events = [message(volume=float(v)) for v in range(2001)] + [message(volume=0.0)]
    item = soxl(events)
    assert item["candidate_trade_frames"] == 2002 and item["exact_duplicate_trade_frames"] == 0


def test_age_statistics_are_receipt_minus_exchange_values_with_nearest_rank_quantiles():
    report = analyze_prefix(*prefix([message(received=x, volume=float(x)) for x in (0, 1, 2, 4)]))
    assert report["symbols"]["SOXL"]["trade_age_seconds"] == dict(count=4, min=0, max=4, p50=1, p95=4, mean=1.75)
    assert report["age_measure"] == "CALLBACK_RECEIPT_MINUS_EXCHANGE_TIME_NOT_NETWORK_LATENCY"
    assert report["symbols"]["QQQ"]["available"] is False


@pytest.mark.parametrize("tail", [b"{", b'\n{"partial":1', b" "])
def test_partial_pending_row_is_explicit_failure_and_not_silently_trimmed(tail):
    protocol_raw, events_raw = prefix([message()])
    with pytest.raises(JournalDiagnosticsError, match="^DIAGNOSTICS_PREFIX_PARTIAL_ROW$"):
        validate_prefix(protocol_raw, events_raw + tail)


@pytest.mark.parametrize("field,value", [
    ("seq", True), ("seq", 5), ("private", "never echo this secret"),
    ("received_at", at(-1)), ("received_at", at(3600)),
    ("monotonic_seconds", MONO - 1), ("monotonic_seconds", MONO + 3600),
    ("monotonic_seconds", "1000.0"), ("prev_hash", "0" * 64),
])
def test_self_hashed_invalid_event_schema_clock_and_chain_are_rejected(field, value):
    event = message()
    event[field] = value
    with pytest.raises(JournalDiagnosticsError, match="^DIAGNOSTICS_PREFIX_INVALID$") as caught:
        validate_prefix(*prefix([event]))
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("events", [
    [message(exchange=1, received=0)],
    [message(exchange=1), message(received=0)],
    [status("ARBITRARY_PRIVATE_STATUS")],
    [rejected(code="PRIVATE_ERROR")],
    [message(symbol="UNLISTED")],
])
def test_malformed_normalized_payload_future_exchange_and_regression_are_rejected(events):
    with pytest.raises(JournalDiagnosticsError, match="^DIAGNOSTICS_PREFIX_INVALID$"):
        validate_prefix(*prefix(events))


@pytest.mark.parametrize("options", [
    {"version": True}, {"execution_verified": True}, {"market_feed_complete": True},
    {"symbols": ["SOXL", "SOXL"]}, {"code_files": []}, {"private": "secret"},
    {"duration_seconds": 3601}, {"max_row_bytes": 10000000}, {"max_bytes": 1000},
    {"monotonic_start": "1000.0"},
])
def test_invalid_protocol_cannot_define_a_more_permissive_prefix(options):
    with pytest.raises(JournalDiagnosticsError, match="^DIAGNOSTICS_PROTOCOL_INVALID$"):
        validate_prefix(*prefix(**options))


def test_tampered_bytes_and_noncanonical_duplicate_keys_are_rejected():
    protocol_raw, events_raw = prefix([message()])
    for corrupt in (events_raw.replace(b'42.0', b'43.0'), b" " + events_raw,
                    events_raw.replace(b'"seq":1', b'"seq":1,"seq":1')):
        with pytest.raises(JournalDiagnosticsError, match="^DIAGNOSTICS_PREFIX_INVALID$"):
            validate_prefix(protocol_raw, corrupt)


@pytest.mark.parametrize("limit", [0, 2.01, True, float("nan"), "2"])
def test_quote_window_cannot_relax_the_two_second_diagnostic_check(limit):
    with pytest.raises(JournalDiagnosticsError, match="^DIAGNOSTICS_QUOTE_WINDOW_INVALID$"):
        analyze_prefix(*prefix(), max_quote_age_seconds=limit)
