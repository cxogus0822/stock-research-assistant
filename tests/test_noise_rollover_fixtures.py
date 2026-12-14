"""Sanity contracts for reusable raw fixture, independent of rollover implementation."""
from copy import deepcopy

import pytest

from backend.app import noise_actions_archive, paper_noise_inputs
from backend.app.domain import Bar, timestamp
from backend.app.paper_noise_actions_gate import NoiseActionGate
from tests import noise_rollover_fixtures as fixtures

rollover_case = fixtures.rollover_case


def context(source):
    root = source["root"]
    return paper_noise_inputs.load_inputs(root / "inputs", source["bundle_id"],
        history_base=root / "history", actions_base=root / "actions",
        as_of=source["options"]["as_of"]).context()


def test_two_distinct_contexts_share_roots_with_complete_fourteen_session_seeds(rollover_case):
    first, second = rollover_case["first"], rollover_case["second"]
    assert first["bundle_id"] != second["bundle_id"]
    assert first["root"] == second["root"] == rollover_case["root"]
    assert {key: value for key, value in fixtures.session_options(first).items() if key != "inputs_id"} == {
        key: value for key, value in fixtures.session_options(second).items() if key != "inputs_id"}
    for source in (first, second):
        value = context(source)
        assert value.day == source["day"]
        payload = value.as_dict()
        assert len(payload["sessions"]) == 14
        assert [item["day"] for item in payload["sessions"]] == source["days"]
        assert all(len(item["bars"]) == 390 for item in payload["sessions"])
        assert payload["daily"]["rows"][-1]["date"] == source["days"][-1]


def test_first_prefix_is_exactly_preserved_in_next_seed_and_previous_daily(rollover_case):
    first, second = rollover_case["first"], rollover_case["second"]
    prefix, _ = fixtures.prefix_archive(first)
    old_bars = prefix.report()["rows"]
    value = context(second).as_dict()
    seeded = next(item for item in value["sessions"] if item["day"] == first["day"])["bars"]
    assert seeded[:30] == old_bars
    daily = value["daily"]["rows"][-1]
    assert daily["close"] == seeded[-1]["close"] == 105
    assert daily["open"] == seeded[0]["open"] == 100
    assert daily["high"] == max(item["high"] for item in seeded)
    assert daily["low"] == min(item["low"] for item in seeded)


def test_raw_prefix_decision_dates_straddle_rollover_fence_without_revision(rollover_case):
    source = rollover_case["second"]
    older, old_received = fixtures.prefix_archive(source, 30)
    later, new_received = fixtures.prefix_archive(source, 35)
    old_rows, new_rows = older.report()["rows"], later.report()["rows"]
    assert old_rows == new_rows[:30]
    cutoff = rollover_case["rollover_at"]
    assert timestamp(old_rows[-1]["time"]) < cutoff < old_received
    assert cutoff < timestamp(new_rows[-1]["time"]) < new_received
    value = context(source)
    for rows, at in ((old_rows, old_received), (new_rows, new_received)):
        row = value.row([Bar(**raw) for raw in rows], as_of=at, interval=1)
        assert row["bar"].close == 110
        assert row["bar"].close > row["upper"]


@pytest.mark.parametrize("which", ["first", "second"])
def test_day_specific_action_archives_are_fresh_at_bundle_and_prefix_times(rollover_case, which):
    source = rollover_case[which]
    copied = deepcopy(source["values"])
    archive = noise_actions_archive.load_actions(source["root"] / "actions",
        source["options"]["actions_id"], as_of=source["options"]["as_of"])
    assert archive.report()["usable_for_paper_context"] is True
    assert archive.report()["day"] == source["day"]
    gate = NoiseActionGate(context(source), actions_base=source["root"] / "actions",
                           as_of=source["options"]["as_of"])
    assert gate.status(as_of=source["prefixes"][35]["received_at"])["entry_ready"] is True
    assert source["values"] == copied
