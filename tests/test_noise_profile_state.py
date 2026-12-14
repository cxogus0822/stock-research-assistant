"""Existing Noise state discovery: synthetic archives, isolated real SQLite only."""
import json
import os
import shutil

import pytest

from backend.app import paper_profile, paper_runtime
from tests import test_paper_profile as profile_fixtures
from tests.test_paper_noise_lifecycle import cloned, forbid_store
from tests.test_paper_noise_lifecycle import initialized_noise as initialized_noise
from tests.test_paper_noise_lifecycle import source_case as source_case
from tests.test_paper_runtime import mutate

legacy_profile = profile_fixtures.experiment


@pytest.fixture
def case(initialized_noise, tmp_path, monkeypatch):
    result = cloned(initialized_noise, tmp_path)
    forbid_store(monkeypatch)
    return result


def read(case, **changes):
    options = {key: value for key, value in case.options.items() if key != "inputs_id"}
    options.update(source_paths=case.source_paths, as_of=case.as_of)
    options.update(changes)
    return paper_runtime.read_noise_profile_state(case.base, case.profile["profile_id"], **options)


def change_candidate(case, candidate):
    def damage(connection):
        state = json.loads(connection.execute("SELECT payload FROM state WHERE id=1").fetchone()[0])
        state["noise_runtime"]["inputs_archive_id"] = candidate
        connection.execute("UPDATE state SET payload=? WHERE id=1", (json.dumps(state),))
    mutate(case.path, damage)


def test_verified_snapshot_holds_writer_lock_and_preserves_database(case, monkeypatch):
    original = paper_runtime.read_existing_ledger
    verified = []

    def inspect(path, profile, **kwargs):
        with pytest.raises(paper_runtime.PaperRuntimeError, match="PAPER_PROFILE_ALREADY_RUNNING"):
            with paper_runtime.profile_writer_lock(case.base, profile["profile_id"]):
                pytest.fail("State discovery released its writer lock before full validation")
        state = original(path, profile, **kwargs)
        verified.append(state)
        return state

    monkeypatch.setattr(paper_runtime, "read_existing_ledger", inspect)
    before = case.path.read_bytes()
    state = read(case)
    assert verified == [state] and state is verified[0]
    assert state["noise_runtime"]["inputs_archive_id"] == case.options["inputs_id"]
    assert state["cash"] == state["initial_capital"] == 739.12
    assert state["paper_runtime"]["phase"] == "CLEAN"
    assert case.path.read_bytes() == before
    with paper_runtime.profile_writer_lock(case.base, case.profile["profile_id"]):
        pass


def test_missing_database_is_not_created_or_funded(case):
    case.path.unlink()
    with pytest.raises(paper_runtime.PaperRuntimeError, match="PAPER_LEDGER_MISSING"):
        read(case)
    assert not case.path.exists()
    assert not (case.path.parent / "boots").exists()


def test_schema_one_is_rejected_before_database_discovery(legacy_profile, monkeypatch):
    base, profile, sources = legacy_profile
    forbid_store(monkeypatch)
    with pytest.raises(paper_profile.PaperProfileError, match="PAPER_NOISE_PROFILE_REQUIRED"):
        paper_runtime.read_noise_profile_state(base, profile["profile_id"],
            inputs_base=base / "inputs", history_base=base / "history", actions_base=base / "actions",
            source_paths=sources)
    assert not paper_profile.profile_database_path(base, profile).exists()


def test_current_source_change_is_rejected_without_touching_ledger(case, tmp_path):
    changed = tmp_path / "changed.py"
    changed.write_bytes(b"CHANGED = True\n")
    sources = {key: changed for key in case.source_paths}
    before = case.path.read_bytes()
    with pytest.raises(paper_profile.PaperProfileError, match="PAPER_PROFILE_SOURCE_CHANGED"):
        read(case, source_paths=sources)
    assert case.path.read_bytes() == before


def test_non_digest_candidate_cannot_select_an_archive_path(case, monkeypatch):
    change_candidate(case, "../another-profile")
    monkeypatch.setattr(paper_runtime, "read_existing_ledger",
        lambda *a, **k: pytest.fail("Malformed candidate reached archive validation"))
    before = case.path.read_bytes()
    with pytest.raises(paper_runtime.PaperRuntimeError, match="PAPER_NOISE_OPTIONS_REQUIRED"):
        read(case)
    assert case.path.read_bytes() == before


def test_digest_candidate_with_missing_archive_is_not_trusted(case):
    change_candidate(case, "0" * 64)
    before = case.path.read_bytes()
    with pytest.raises((ValueError, RuntimeError)):
        read(case)
    assert case.path.read_bytes() == before
    assert not (case.options["inputs_base"] / ("0" * 64)).exists()


def test_full_validation_rechecks_raw_archive_bytes(case, tmp_path):
    archives = tmp_path / "archives"
    shutil.copytree(case.source["root"], archives)
    raw = next((archives / "history" / case.source["options"]["intraday_id"] / "raw").iterdir())
    corrupted = raw.read_bytes() + b" "
    raw.write_bytes(corrupted)
    before = case.path.read_bytes()
    with pytest.raises((ValueError, RuntimeError)):
        read(case, inputs_base=archives / "inputs", history_base=archives / "history",
             actions_base=archives / "actions")
    assert raw.read_bytes() == corrupted and case.path.read_bytes() == before


def test_valid_candidate_does_not_hide_inconsistent_account_records(case):
    mutate(case.path, lambda connection: connection.execute("DELETE FROM records WHERE kind='positions'"))
    before = case.path.read_bytes()
    with pytest.raises(paper_runtime.PaperRuntimeError, match="PAPER_LEDGER_RECORD_MISSING"):
        read(case)
    assert case.path.read_bytes() == before


def test_unsafe_sidecar_is_rejected_before_sqlite_opens(case, monkeypatch):
    sidecar = case.path.with_name(case.path.name + "-wal")
    sidecar.write_bytes(b"invalid sidecar")
    sidecar.chmod(0o644)
    monkeypatch.setattr(paper_runtime.sqlite3, "connect",
        lambda *a, **k: pytest.fail("SQLite opened an unsafe sidecar"))
    with pytest.raises(paper_runtime.PaperRuntimeError, match="PAPER_RUNTIME_FILE_INVALID"):
        read(case)
    assert sidecar.read_bytes() == b"invalid sidecar"


def test_database_replacement_during_full_validation_is_rejected(case, monkeypatch):
    original = paper_runtime.read_existing_ledger
    before = case.path.read_bytes()
    old_inode = case.path.stat().st_ino

    def replace_after_verification(*args, **kwargs):
        state = original(*args, **kwargs)
        replacement = case.path.with_name("replacement.db")
        shutil.copy2(case.path, replacement)
        os.replace(replacement, case.path)
        return state

    monkeypatch.setattr(paper_runtime, "read_existing_ledger", replace_after_verification)
    with pytest.raises(paper_runtime.PaperRuntimeError, match="PAPER_LEDGER_REPLACED"):
        read(case)
    assert case.path.stat().st_ino != old_inode
    assert case.path.read_bytes() == before
