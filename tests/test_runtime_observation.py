import json
from datetime import datetime, timedelta, timezone

import pytest

from backend.app.runtime_observation import envelope, failed_sample, sample_state, summarize, verify_rows

T = datetime(2026, 9, 23, 13, 30, tzinfo=timezone.utc)


def state():
    return {
        "engine_online": True,
        "worker_status": "RUNNING",
        "ws_status": "CONNECTED",
        "reconciled": True,
        "running": False,
        "paused": True,
        "live": {"armed": False, "account": "secret-account"},
        "config": {"password": "secret-password"},
        "logs": [{"message": "secret-message"}],
        "orders": [{"id": "secret-order"}],
        "quotes": {
            "SOXL": {
                "time": T.isoformat(),
                "quote_time": T.isoformat(),
                "price": 42,
                "bid": 41.99,
                "ask": 42.01,
                "token": "secret-token",
            }
        },
    }


def test_whitelist_preserves_observation_without_account_or_secret_content():
    row = sample_state(state(), T)
    assert "secret" not in json.dumps(row)
    assert row["live_armed"] is False
    assert row["symbols"]["TQQQ"] == {"available": False}
    assert row["symbols"]["SOXL"]["fresh_trade_15s"]
    assert row["symbols"]["SOXL"]["fresh_book_2s"]


@pytest.mark.parametrize("change", ["stale", "future", "crossed", "nan", "invalid_time"])
def test_bad_book_is_never_counted_as_fresh(change):
    value = state()
    q = value["quotes"]["SOXL"]
    if change == "stale":
        q["quote_time"] = (T - timedelta(seconds=3)).isoformat()
    elif change == "future":
        q["quote_time"] = (T + timedelta(seconds=1)).isoformat()
    elif change == "crossed":
        q["bid"] = 43
    elif change == "nan":
        q["ask"] = float("nan")
    else:
        q["quote_time"] = "secret-invalid-timestamp"
    row = sample_state(value, T)
    assert not row["symbols"]["SOXL"]["fresh_book_2s"]
    assert "secret" not in json.dumps(row)
    json.dumps(row, allow_nan=False)


def test_unknown_live_and_runtime_status_are_not_reported_as_safe():
    value = state()
    value.update(live={}, engine_online="true", worker_status="sensitive-error", ws_status="arbitrary-url")
    row = sample_state(value, T)
    assert row["live_armed"] is None and row["engine_online"] is None
    assert row["worker_status"] == row["ws_status"] == "UNKNOWN"
    with pytest.raises(ValueError, match="INVALID_RUNTIME_STATE"):
        sample_state({}, T)


def test_chain_detects_modified_deleted_and_reordered_samples():
    first = envelope(sample_state(state(), T), 1, None)
    second = envelope(failed_sample(T + timedelta(seconds=5), "API_UNAVAILABLE"), 2, first["sha256"])
    assert len(verify_rows([first, second])) == 2
    for rows in ([second], [second, first], [first, {**second, "previous_sha256": None}]):
        with pytest.raises(ValueError, match="OBSERVATION_CHAIN_MISMATCH"):
            verify_rows(rows)


def test_summary_does_not_turn_read_only_polling_into_execution_evidence():
    samples = [sample_state(state(), T), failed_sample(T + timedelta(seconds=30), "API_UNAVAILABLE")]
    report = summarize(samples, 5)
    assert report["sample_count"] == 2 and report["api_available_samples"] == 1
    assert report["connected_reconciled_samples"] == 1
    assert report["long_poll_gaps"] == 1 and report["max_poll_gap_seconds"] == 30
    assert report["paper_execution_sessions_verified"] == 0
    assert report["symbols"]["TQQQ"]["available_samples"] == 0


def test_failure_codes_cannot_leak_exception_text():
    with pytest.raises(ValueError, match="INVALID_OBSERVATION_ERROR_CODE"):
        failed_sample(T, "secret-token-in-error")


def test_final_seal_detects_tail_truncation_and_changed_protocol_or_result():
    from backend.app.runtime_observation import canonical, final_seal

    first = envelope(sample_state(state(), T), 1, None)
    second = envelope(failed_sample(T + timedelta(seconds=5), "API_UNAVAILABLE"), 2, first["sha256"])
    protocol_raw = (canonical({"interval": 5}) + "\n").encode()
    result_raw = (canonical({"sample_count": 2}) + "\n").encode()
    seal = final_seal(protocol_raw, 2, second["sha256"], result_raw)
    assert len(verify_rows([first, second], seal=seal, protocol_raw=protocol_raw, result_raw=result_raw)) == 2
    # An unsealed valid prefix alone cannot prove that the last row is present.
    assert len(verify_rows([first])) == 1
    for rows, protocol, result in [
        ([first], protocol_raw, result_raw),
        ([first, second], b"{}", result_raw),
        ([first, second], protocol_raw, b"{}"),
    ]:
        with pytest.raises(ValueError, match="OBSERVATION_SEAL_MISMATCH"):
            verify_rows(rows, seal=seal, protocol_raw=protocol, result_raw=result)


def test_backwards_wall_clock_is_explicit_and_gap_uses_monotonic_evidence():
    first = sample_state(state(), T)
    second = sample_state(state(), T - timedelta(seconds=20))
    first["elapsed_monotonic_seconds"] = 0
    second["elapsed_monotonic_seconds"] = 30
    report = summarize([first, second], 5)
    assert report["wall_clock_backwards_count"] == 1
    assert report["poll_gap_clock"] == "monotonic"
    assert report["long_poll_gaps"] == 1 and report["max_poll_gap_seconds"] == 30
    assert report["monotonic_backwards_count"] == 0


def test_locked_book_is_not_counted_as_executable_fresh_depth():
    value = state()
    value["quotes"]["SOXL"]["bid"] = value["quotes"]["SOXL"]["ask"]
    assert not sample_state(value, T)["symbols"]["SOXL"]["fresh_book_2s"]


def test_failed_samples_require_explicit_timezone():
    with pytest.raises(ValueError, match="OBSERVATION_TIMEZONE_REQUIRED"):
        failed_sample(T.replace(tzinfo=None), "API_UNAVAILABLE")


def test_paper_activity_summary_keeps_paused_and_unknown_states_separate():
    active = state()
    active.update(running=True, paused=False)
    paused = state()
    paused.update(running=True, paused=True)
    unknown = state()
    unknown.update(running="true", paused=None, live={})
    samples = [sample_state(value, T) for value in (active, paused, unknown)]
    samples.append(failed_sample(T, "API_UNAVAILABLE"))
    report = summarize(samples, 5)
    assert report["summary_schema_version"] == 2
    assert report["paper_running_samples"] == 2 and report["paper_paused_samples"] == 1
    assert report["paper_running_unknown_samples"] == report["paper_paused_unknown_samples"] == 2
    assert report["live_armed_unknown_samples"] == 2
    assert report["connected_active_paper_samples"] == 1
    assert report["paper_execution_sessions_verified"] == 0
    legacy = summarize(samples, 5, schema_version=1)
    assert "summary_schema_version" not in legacy and "paper_running_samples" not in legacy
    assert legacy == {key: report[key] for key in legacy}


@pytest.mark.parametrize("change", ["offline", "failed", "disconnected", "unreconciled", "live"])
def test_connected_active_paper_requires_all_conditions(change):
    value = state()
    value.update(running=True, paused=False)
    if change == "offline":
        value["engine_online"] = False
    elif change == "failed":
        value["worker_status"] = "FAILED"
    elif change == "disconnected":
        value["ws_status"] = "DISCONNECTED"
    elif change == "unreconciled":
        value["reconciled"] = False
    else:
        value["live"] = {"armed": True}
    assert summarize([sample_state(value, T)], 5)["connected_active_paper_samples"] == 0


@pytest.mark.parametrize("version", [0, 3, True, "2", None])
def test_unknown_summary_schema_is_rejected(version):
    with pytest.raises(ValueError, match="UNSUPPORTED_OBSERVATION_SUMMARY_SCHEMA"):
        summarize([], 5, schema_version=version)
