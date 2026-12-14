"""Pure gap repair regressions: no API, credentials, portfolio or live orders."""

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta

import pytest

from backend.app.domain import Bar, iso, timestamp
from backend.app.runtime_history_repair import plan_repair

START = timestamp("2026-08-03T13:30:00+00:00")


def bars(count=390, *, start=START, symbol="SOXL", price=100):
    return [
        Bar(
            symbol,
            iso(start + timedelta(minutes=i)),
            price,
            price + 0.05,
            price - 0.05,
            price,
            1000,
            "toss_rest",
        )
        for i in range(1, count + 1)
    ]


def repair(existing, candidates, *, cutoff=None, now=None, received_at=None, states=None):
    cutoff = cutoff or timestamp(existing[-1].time)
    now = now or cutoff + timedelta(seconds=5)
    return plan_repair(
        {"SOXL": existing},
        "SOXL",
        candidates,
        cutoff=cutoff,
        received_at=received_at or now,
        now=now,
        price_validation=states or {},
    )


@pytest.mark.parametrize("count", [200, 201, 390])
def test_missing_prefix_is_inserted_exactly_once_and_becomes_complete(count):
    allbars = bars(count)
    existing = allbars[-1:]
    result = repair(existing, allbars)
    assert result.status == "REPAIRED"
    assert result.inserted == tuple(allbars[:-1])
    assert result.merged_history == tuple(allbars)
    assert result.missing_times == ()
    repeated = repair(list(result.merged_history), allbars)
    assert repeated.status == "NOOP" and not repeated.inserted
    assert repeated.audit["before_sha256"] == repeated.audit["after_sha256"]


def test_one_two_hundred_bar_page_remains_incomplete_for_full_session():
    allbars = bars()
    result = repair(allbars[-1:], allbars[-200:])
    assert result.status == "INCOMPLETE"
    assert len(result.inserted) == 199
    assert len(result.missing_times) == 190
    assert len(result.merged_history) == 200


def test_valid_partial_batch_is_atomic_and_retains_explicit_missing_minute():
    allbars = bars(5)
    result = repair([allbars[0], allbars[4]], [allbars[1], allbars[3]])
    assert result.status == "INCOMPLETE"
    assert result.missing_times == (allbars[2].time,)
    assert result.inserted == (allbars[1], allbars[3])


def test_identical_duplicate_is_idempotent_but_conflicting_duplicate_blocks_entire_batch():
    allbars = bars(3)
    result = repair([allbars[0], allbars[2]], [allbars[1], allbars[1]])
    assert result.status == "REPAIRED" and result.inserted == (allbars[1],)
    conflicting = replace(allbars[1], volume=1001)
    blocked = repair([allbars[0], allbars[2]], [allbars[1], conflicting])
    assert blocked.status == "BLOCKED" and blocked.reason == "CANDLE_DUPLICATE_CONFLICT"
    assert not blocked.inserted and blocked.merged_history == (allbars[0], allbars[2])


@pytest.mark.parametrize("field,value", [("open", 99.96), ("close", 100.01), ("volume", 1001)])
def test_existing_observation_is_never_replaced_by_revised_ohlcv(field, value):
    allbars = bars(3)
    result = repair([allbars[0], allbars[2]], [allbars[1], replace(allbars[2], **{field: value})])
    assert result.status == "BLOCKED" and result.reason == "HISTORY_REVISION_CONFLICT"
    assert not result.inserted


@pytest.mark.parametrize(
    "change",
    [
        {"symbol": "TQQQ"},
        {"time": "bad timestamp"},
        {"time": "2026-08-03T13:32:00"},
        {"time": "2026-08-03T13:32:00.000001+00:00"},
        {"time": "2026-08-03T13:32:01+00:00"},
        {"time": "2026-08-03T13:30:00+00:00"},
        {"time": "2026-08-03T13:34:00+00:00"},
        {"time": "2026-08-04T13:32:00+00:00"},
        {"volume": 0},
        {"volume": -1},
        {"volume": float("nan")},
        {"close": float("inf")},
        {"high": 90},
        {"source": "imported"},
        {"close": True},
        {"volume": True},
    ],
)
def test_invalid_candidate_blocks_whole_batch(change):
    allbars = bars(3)
    result = repair([allbars[0], allbars[2]], [replace(allbars[1], **change)])
    assert result.status == "BLOCKED" and not result.inserted
    assert result.merged_history == (allbars[0], allbars[2])


def test_candidate_times_are_utc_normalized_without_replacing_existing_object():
    allbars = bars(3)
    missing = replace(allbars[1], time="2026-08-03T09:32:00-04:00")
    existing = [allbars[0], allbars[2]]
    result = repair(existing, [missing])
    assert result.status == "REPAIRED"
    assert result.inserted[0].time == allbars[1].time
    assert result.merged_history[0] is existing[0]
    assert result.merged_history[2] is existing[1]


@pytest.mark.parametrize(
    "scenario",
    ["future_receipt", "receipt_before_cutoff", "naive_now", "future_cutoff", "cutoff_not_known", "next_day"],
)
def test_invalid_request_boundaries_fail_closed(scenario):
    allbars = bars(3)
    cutoff = timestamp(allbars[-1].time)
    now = cutoff + timedelta(seconds=5)
    received = now
    if scenario == "future_receipt":
        received = now + timedelta(seconds=1)
    elif scenario == "receipt_before_cutoff":
        received = cutoff - timedelta(seconds=1)
    elif scenario == "naive_now":
        now = now.replace(tzinfo=None)
    elif scenario == "future_cutoff":
        cutoff = now + timedelta(minutes=1)
    elif scenario == "cutoff_not_known":
        cutoff = timestamp(allbars[1].time)
    elif scenario == "next_day":
        now += timedelta(days=1)
        received = now
    result = repair([allbars[0], allbars[2]], [allbars[1]], cutoff=cutoff, now=now, received_at=received)
    assert result.status == "BLOCKED" and not result.inserted


def test_fetch_cutoff_can_precede_current_latest_after_new_data_arrives():
    allbars = bars(4)
    result = repair(
        [allbars[0], allbars[2], allbars[3]],
        [allbars[1]],
        cutoff=timestamp(allbars[2].time),
        now=timestamp(allbars[3].time) + timedelta(seconds=1),
    )
    assert result.status == "REPAIRED"
    assert result.merged_history == tuple(allbars)


def test_current_state_revalidation_detects_other_event_already_inserted_conflict():
    allbars = bars(3)
    revised = replace(allbars[1], volume=1001)
    result = repair([allbars[0], revised, allbars[2]], [allbars[1]])
    assert result.status == "BLOCKED" and result.reason == "HISTORY_REVISION_CONFLICT"


@pytest.mark.parametrize("state", ["QUARANTINED", "UNRECOGNIZED"])
def test_quarantine_or_unknown_guard_state_blocks_without_mutating_it(state):
    allbars = bars(3)
    states = {"SOXL": {"status": state, "candidate_time": allbars[2].time}}
    snapshot = deepcopy(states)
    result = repair([allbars[0], allbars[2]], [allbars[1]], states=states)
    assert result.status == "BLOCKED" and states == snapshot


@pytest.mark.parametrize("state", ["RECOVERED", "CLEARED"])
def test_recovered_current_quote_cannot_authorize_historical_large_jump(state):
    allbars = bars(3)
    large = replace(allbars[1], open=110, high=110.05, low=109.95, close=110)
    result = repair([allbars[0], allbars[2]], [large], states={"SOXL": {"status": state}})
    assert result.status == "BLOCKED" and result.reason == "HISTORY_PRICE_DISCONTINUITY"


def test_cross_day_gap_does_not_use_same_day_jump_rule():
    allbars = bars(3)
    previous = Bar("SOXL", "2026-07-31T20:00:00+00:00", 80, 80.05, 79.95, 80, 1000, "toss_rest")
    result = repair([previous, allbars[2]], allbars)
    assert result.status == "REPAIRED" and result.merged_history[0] is previous


@pytest.mark.parametrize(
    "start,count",
    [
        ("2026-11-27T14:30:00+00:00", 210),
        ("2026-03-06T14:30:00+00:00", 390),
        ("2026-03-09T13:30:00+00:00", 390),
    ],
)
def test_exchange_schedule_handles_early_close_and_dst(start, count):
    allbars = bars(count, start=timestamp(start))
    result = repair(allbars[-1:], allbars)
    assert result.status == "REPAIRED"
    assert result.audit["expected_minutes"] == count


def test_closed_holiday_has_no_valid_repair_cutoff():
    holiday = bars(3, start=timestamp("2026-07-03T13:30:00+00:00"))
    result = repair(holiday[-1:], holiday)
    assert result.status == "BLOCKED"


def test_history_cap_preserves_current_session_and_chronology():
    previous_days = [
        timestamp(day)
        for day in ["2026-07-29T13:30:00+00:00", "2026-07-30T13:30:00+00:00", "2026-07-31T13:30:00+00:00"]
    ]
    old = [b for day in previous_days for b in bars(start=day)]
    today = bars()
    result = repair(old[-899:] + today[-1:], today)
    assert result.status == "REPAIRED" and len(result.merged_history) == 900
    assert tuple(result.merged_history[-390:]) == tuple(today)


def test_audit_is_serializable_and_inputs_unchanged_without_portfolio_side_effects():
    import json

    allbars = bars(3)
    history = {"SOXL": [allbars[0], allbars[2]], "QQQ": bars(3, symbol="QQQ")}
    before = deepcopy(history)
    now = timestamp(allbars[-1].time) + timedelta(seconds=5)
    result = plan_repair(
        history,
        "SOXL",
        [allbars[1]],
        cutoff=timestamp(allbars[-1].time),
        received_at=now,
        now=now,
        price_validation={},
    )
    json.dumps(result.audit, allow_nan=False)
    assert history == before
    assert len(result.audit["audit_sha256"]) == 64
    assert result.audit["before_sha256"] != result.audit["after_sha256"]


@pytest.mark.parametrize("seconds", [-0.001, 120.001])
def test_queued_repair_receipt_outside_age_window_is_blocked(seconds):
    allbars = bars(3)
    cutoff = timestamp(allbars[-1].time)
    received = cutoff + timedelta(seconds=1)
    result = repair(
        [allbars[0], allbars[2]],
        [allbars[1]],
        cutoff=cutoff,
        received_at=received,
        now=received + timedelta(seconds=seconds),
    )
    assert result.status == "BLOCKED" and result.reason == "INVALID_OR_STALE_RECEIPT"


@pytest.mark.parametrize("bad_history", ["empty", "duplicate", "unsorted", "wrong_symbol", "invalid_price"])
def test_corrupt_existing_history_cannot_be_repaired_silently(bad_history):
    allbars = bars(3)
    existing = [allbars[0], allbars[2]]
    if bad_history == "empty":
        existing = []
    elif bad_history == "duplicate":
        existing = [allbars[0], allbars[0], allbars[2]]
    elif bad_history == "unsorted":
        existing = list(reversed(existing))
    elif bad_history == "wrong_symbol":
        existing[0] = replace(existing[0], symbol="QQQ")
    elif bad_history == "invalid_price":
        existing[0] = replace(existing[0], close=float("nan"))
    result = repair(existing, [allbars[1]], cutoff=timestamp(allbars[2].time))
    assert result.status == "BLOCKED" and not result.inserted


def test_bad_row_makes_otherwise_valid_partial_batch_all_or_nothing():
    allbars = bars(4)
    existing = [allbars[0], allbars[3]]
    result = repair(existing, [allbars[1], replace(allbars[2], volume=0)])
    assert result.status == "BLOCKED"
    assert not result.inserted and result.merged_history == tuple(existing)


def test_gap_resolution_does_not_change_guard_recovery_metadata():
    allbars = bars(3)
    states = {
        "SOXL": {
            "status": "RECOVERED",
            "first_seen": allbars[0].time,
            "candidate_time": allbars[2].time,
            "baseline_price": 92,
            "reference_end": allbars[2].time,
        }
    }
    before = deepcopy(states)
    result = repair([allbars[0], allbars[2]], [allbars[1]], states=states)
    assert result.status == "REPAIRED" and states == before
