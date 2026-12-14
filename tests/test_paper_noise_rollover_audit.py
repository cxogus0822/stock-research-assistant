"""Retained lifecycle evidence cannot disappear after a successful Noise rollover."""
import json
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest

from backend.app import paper_runtime
from tests import test_paper_noise_rollover_runtime as helpers

rollover_case = helpers.rollover_case
funded = helpers.funded


@pytest.fixture(scope="module")
def two_boots(funded, tmp_path_factory):
    """Create both real boot archives and one rollover once for all mutations."""
    case = helpers.cloned(funded, tmp_path_factory.mktemp("rollover-sealed-audit"))
    with pytest.MonkeyPatch.context() as patch:
        clock = helpers.freeze(patch, case.raw["first"]["options"]["as_of"] + timedelta(seconds=1))
        previous_boot = helpers.boot(case, clock)
        clock["at"] = case.raw["rollover_at"]
        result = helpers.rollover(case)
        case.options = result["noise_options"]
        clock["at"] += timedelta(seconds=1)
        next_boot = helpers.boot(case, clock)
        state = helpers.read(case, at=clock["at"])
        assert state["paper_runtime"]["phase"] == "CLEAN"
        assert state["noise_runtime"]["inputs_archive_id"] == case.raw["next_inputs_id"]
        case.checked_at = clock["at"]
    case.previous_boot_id = previous_boot.name
    case.next_boot_id = next_boot.name
    case.close_id = state["noise_runtime"]["closed_sessions"]["head"]
    saved = helpers.rows(case.path)
    seal = json.loads(saved[(paper_runtime.NOISE_LIFECYCLE_SEALS, case.close_id)])
    assert seal["event_ids"] == sorted([
        "initialized", case.previous_boot_id + ":active", case.previous_boot_id + ":clean",
    ])
    assert ("paper_lifecycle", case.next_boot_id + ":clean") in saved
    return case


@pytest.mark.parametrize("damage", ["clean_only", "whole_boot", "seal_missing"])
def test_old_boot_or_lifecycle_seal_deletion_blocks_readonly_reopen_without_repair(
        two_boots, tmp_path, monkeypatch, damage):
    case = helpers.cloned(two_boots, tmp_path)
    with closing(sqlite3.connect(case.path)) as connection, connection:
        if damage == "seal_missing":
            removed = connection.execute("DELETE FROM records WHERE kind=? AND id=?",
                (paper_runtime.NOISE_LIFECYCLE_SEALS, case.close_id))
            assert removed.rowcount == 1
        else:
            ids = [case.previous_boot_id + ":clean"]
            if damage == "whole_boot":
                ids.append(case.previous_boot_id + ":active")
            for key in ids:
                removed = connection.execute("DELETE FROM records WHERE kind='paper_lifecycle' AND id=?", (key,))
                assert removed.rowcount == 1
        # Keep the final current-day CLEAN intact: the failure must concern history.
        assert connection.execute("SELECT 1 FROM records WHERE kind='paper_lifecycle' AND id=?",
                                  (case.next_boot_id + ":clean",)).fetchone() == (1,)
    before = case.path.read_bytes()
    logical_before = helpers.snapshot(case.path)
    helpers.forbid_store(monkeypatch)
    code = ("PAPER_NOISE_BOOT_CLOSE_MISSING" if damage == "clean_only"
            else "PAPER_NOISE_LIFECYCLE_SEAL_INVALID")
    with pytest.raises(paper_runtime.PaperRuntimeError, match=code):
        helpers.read(case, at=case.checked_at)
    assert case.path.read_bytes() == before
    assert helpers.snapshot(case.path) == logical_before
