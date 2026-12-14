"""CLEAN-boundary Noise rollover: real raw archives/SQLite, no broker client."""
import json
import shutil
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from backend.app import paper_noise_session, paper_profile, paper_runtime, portfolio, storage
from backend.app.domain import timestamp
from backend.app.portfolio import PaperPortfolio
from tests import noise_rollover_fixtures as sources
from tests.test_paper_runtime import isolated_settings

rollover_case = sources.rollover_case


def freeze(monkeypatch, at):
    clock = {"at": at}
    class ClockDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = clock["at"]
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)
    monkeypatch.setattr(paper_profile, "datetime", ClockDateTime)
    monkeypatch.setattr(paper_runtime, "_now", lambda: clock["at"].isoformat())
    for module in (portfolio, storage, paper_noise_session):
        monkeypatch.setattr(module, "utcnow", lambda: clock["at"])
    return clock


def rows(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        return {(kind, key): payload for kind, key, payload in connection.execute(
            "SELECT kind,id,payload FROM records")}


def snapshot(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        return {table: connection.execute("SELECT * FROM " + table + " ORDER BY 1,2").fetchall()
                for table in ("state", "records", "commands", "worker_health", "order_record_history")}


def read(case, *, options=None, at=None):
    return paper_runtime.read_existing_ledger(case.path, case.profile,
        noise_options=options or case.options, as_of=at or case.raw["rollover_at"])


def opened(case, *, options=None, at=None):
    return paper_runtime.open_profile(case.base, case.profile["profile_id"],
        credential_settings=case.settings, source_paths=case.sources,
        noise_options=options or case.options, as_of=at or case.raw["rollover_at"])


def rollover(case, **changes):
    args = dict(credential_settings=case.settings, noise_options=case.options,
                next_inputs_id=case.raw["next_inputs_id"], as_of=case.raw["rollover_at"],
                source_paths=case.sources)
    args.update(changes)
    return paper_runtime.rollover_noise_profile(case.base, case.profile["profile_id"], **args)


def cloned(funded, tmp_path):
    base = tmp_path / "profiles"
    shutil.copytree(funded.base, base)
    return SimpleNamespace(**{**vars(funded), "base": base,
        "path": paper_profile.profile_database_path(base, funded.profile), "options": dict(funded.options)})


def forbid_store(monkeypatch):
    monkeypatch.setattr(paper_runtime, "Store", lambda *a, **k: pytest.fail("Store constructed before rollover preflight"))


@pytest.fixture(scope="module")
def funded(tmp_path_factory, rollover_case):
    root = tmp_path_factory.mktemp("rollover-profile")
    source = root / "synthetic.py"
    source.write_bytes(b"VERSION = 1\n")
    source_paths = {"synthetic.py": source}
    settings = isolated_settings()
    base = root / "profiles"
    options = sources.session_options(rollover_case["first"])
    at = rollover_case["first"]["options"]["as_of"]
    with pytest.MonkeyPatch.context() as patch:
        freeze(patch, at)
        profile = paper_runtime.initialize_noise_profile(base, "rollover-test",
            reference_fx="1352.95", fx_as_of="2026-10-26T08:00:00+09:00",
            fx_source="Synthetic reference assumption", settings=settings, source_paths=source_paths,
            noise_options=options, as_of=at)
    return SimpleNamespace(base=base, profile=profile, sources=source_paths, settings=settings,
        options=options, raw=rollover_case, path=paper_profile.profile_database_path(base, profile))


def round_trip(case, clock):
    """A real aggregate BUY/SELL with a 1-share position under 739.12 USD capital."""
    first = case.raw["first"]
    at = first["options"]["as_of"]
    with opened(case, at=at) as session:
        p = PaperPortfolio(session.config, session.store.load(), observe_directional=False)
        aggregate = paper_noise_session.NoisePaperSession(p, session.store, **case.options, as_of=at)
        aggregate.control("start", as_of=at)
        aggregate.control("resume", as_of=at)
        prefix, received = sources.prefix_archive(first, 30)
        clock["at"] = received
        assert aggregate.on_prefix(prefix.archive_id, received_at=received, entry_ready=True)
        assert p.s["orders"][-1]["side"] == "BUY"
        def tick(delta, price):
            clock["at"] = received + timedelta(seconds=delta)
            return aggregate.on_trade(price=price, volume=1000, event_time=clock["at"],
                received_at=clock["at"], bid=price - .01, ask=price + .01,
                quote_time=clock["at"], connected=True, entry_ready=True)
        assert tick(1, 105.)
        assert p.s["position"]["quantity"] == 1
        assert tick(2, 103.)
        assert p.s["orders"][-1]["side"] == "SELL"
        assert tick(3, 103.)
        assert p.s["position"]["quantity"] == 0
        assert p.s["fees"] > 0 and p.s["realized"] < 0 and p.s["cash"] < 739.12
        p.s.update(running=False, paused=True, worker_status="STOPPED", ws_status="DISCONNECTED", reconciled=False)
        aggregate.persist(clock["at"])
        return deepcopy(p.s)


def boot(case, clock, *, options=None, phase="CLEAN"):
    """Use the actual audit/transition APIs without creating a broker or engine."""
    with opened(case, options=options, at=clock["at"]) as session:
        state = session.store.load()
        audit = paper_profile.create_noise_boot_audit(case.base, case.profile,
            noise_binding=paper_runtime._noise_boot(state), source_paths=case.sources)
        runtime = {**state["paper_runtime"], "phase": "ACTIVE", "active_boot_id": audit.name,
                   "last_started_at": clock["at"].isoformat(), "noise_boot": paper_runtime._noise_boot(state)}
        state = paper_runtime._save_transition(session.store, state, runtime, audit.name + ":active")
        if phase != "ACTIVE":
            clock["at"] += timedelta(seconds=1)
            state.update(running=False, paused=True, worker_status="STOPPED", ws_status="DISCONNECTED", reconciled=False)
            if phase == "CLEAN":
                runtime.update(phase="CLEAN", active_boot_id=None, last_clean_stop_at=clock["at"].isoformat())
            else:
                runtime.update(phase="FATAL", fatal_code="PAPER_WORKER_FAILED")
            paper_runtime._save_transition(session.store, state, runtime, audit.name + ":" + phase.lower())
        return audit


def test_initial_clean_account_rolls_forward_without_refunding_or_deleting_history(funded, tmp_path, monkeypatch):
    case = cloned(funded, tmp_path)
    clock = freeze(monkeypatch, case.raw["first"]["options"]["as_of"])
    old = round_trip(case, clock)
    old_rows, old_runtime = rows(case.path), deepcopy(old["paper_runtime"])
    profile_bytes = (case.path.parent / "profile.json").read_bytes()
    clock["at"] = case.raw["rollover_at"]
    result = rollover(case)
    current = read(case, options=result["noise_options"])
    for field in ("initial_capital", "cash", "fees", "realized", "position", "orders", "fills", "trades", "kill_level"):
        assert current[field] == old[field]
    assert current["noise_area"]["day"] == case.raw["second"]["day"]
    assert current["daily_entries"] == 0 and current["daily_halted"] is False
    assert current["day_start_equity"] == old["cash"]
    assert current["noise_area"]["last_flat_at"] == old["noise_area"]["last_flat_at"]
    assert current["history"] == current["bars"] == []
    assert current["paper_runtime"] == old_runtime
    assert current["running"] is False and current["paused"] is True
    assert result["noise_options"] == {**case.options, "inputs_id": case.raw["next_inputs_id"]}
    assert (case.path.parent / "profile.json").read_bytes() == profile_bytes
    current_rows = rows(case.path)
    assert all(current_rows[key] == value for key, value in old_rows.items())
    assert len([key for key in current_rows if key[0] == "noise_session_closes"]) == 1
    assert len([key for key in current_rows if key[0] == "noise_input_bindings"]) == 2
    assert current["noise_runtime"]["decision_not_before"] == clock["at"].isoformat()
    assert current["noise_runtime"]["closed_sessions"]["count"] == 1


@pytest.mark.parametrize("problem", ["missing", "same_day", "future_bundle", "expired_actions"])
def test_invalid_next_context_is_rejected_before_store_and_preserves_old_clean_ledger(funded, tmp_path, monkeypatch, problem):
    case = cloned(funded, tmp_path)
    freeze(monkeypatch, case.raw["rollover_at"])
    changes = {}
    if problem == "missing":
        changes["next_inputs_id"] = "0" * 64
    elif problem == "same_day":
        changes["next_inputs_id"] = case.options["inputs_id"]
    elif problem == "future_bundle":
        changes["as_of"] = case.raw["first"]["closing"] + timedelta(seconds=1)
    else:
        changes["as_of"] = case.raw["rollover_at"] + timedelta(minutes=20)
    before = case.path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises(ValueError):
        rollover(case, **changes)
    assert case.path.read_bytes() == before


@pytest.mark.parametrize("problem", ["pending", "ACTIVE", "FATAL"])
def test_pending_or_unclean_state_blocks_rollover_before_mutable_store(funded, tmp_path, monkeypatch, problem):
    case = cloned(funded, tmp_path)
    clock = freeze(monkeypatch, case.raw["first"]["options"]["as_of"] + timedelta(seconds=1))
    if problem == "pending":
        with closing(sqlite3.connect(case.path)) as connection, connection:
            connection.execute("INSERT INTO commands VALUES(?,?,'PENDING',NULL,?)",
                ("queued-start", json.dumps({"action": "start"}), clock["at"].isoformat()))
    else:
        boot(case, clock, phase=problem)
    before = case.path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises(ValueError):
        rollover(case)
    assert case.path.read_bytes() == before


@pytest.mark.parametrize("failed_kind", ["noise_session_closes", "noise_rollover_lifecycles"])
def test_close_record_insert_failure_rolls_back_state_and_every_new_record(funded, tmp_path, monkeypatch, failed_kind):
    case = cloned(funded, tmp_path)
    freeze(monkeypatch, case.raw["rollover_at"])
    before = snapshot(case.path)
    original = paper_runtime.Store
    hit = []
    def fail_close(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO records") and failed_kind in parameters:
            hit.append(True)
            raise OSError("synthetic close insert failure")
    def failing_store(*args, **kwargs):
        store = original(*args, **kwargs)
        event.listen(store.engine, "before_cursor_execute", fail_close)
        return store
    monkeypatch.setattr(paper_runtime, "Store", failing_store)
    with pytest.raises(OSError, match="synthetic close insert"):
        rollover(case)
    assert hit and snapshot(case.path) == before
    restored = read(case)
    assert restored["noise_area"]["day"] == case.raw["first"]["day"]
    assert restored["paper_runtime"]["phase"] == "CLEAN"
    assert restored["cash"] == restored["initial_capital"] == 739.12


def test_previous_boot_keeps_old_binding_and_next_boot_pins_new_context_and_close_chain(funded, tmp_path, monkeypatch):
    case = cloned(funded, tmp_path)
    clock = freeze(monkeypatch, case.raw["first"]["options"]["as_of"] + timedelta(seconds=1))
    previous_boot = boot(case, clock)
    previous_bytes = {str(path.relative_to(previous_boot)): path.read_bytes()
                      for path in previous_boot.rglob("*") if path.is_file()}
    old_lifecycle = {key: value for key, value in rows(case.path).items() if key[0] == "paper_lifecycle"}
    clock["at"] = case.raw["rollover_at"]
    result = rollover(case)
    assert read(case, options=result["noise_options"])["paper_runtime"]["noise_boot"]["inputs_archive_id"] == case.options["inputs_id"]
    clock["at"] += timedelta(seconds=1)
    next_boot = boot(case, clock, options=result["noise_options"])
    current = read(case, options=result["noise_options"], at=clock["at"])
    assert current["paper_runtime"]["phase"] == "CLEAN"
    metadata = json.loads((next_boot / "boot.json").read_bytes())
    assert metadata["noise_binding"]["inputs_archive_id"] == case.raw["next_inputs_id"]
    assert metadata["noise_binding"]["closed_sessions"] == current["noise_runtime"]["closed_sessions"]
    assert metadata["noise_binding"]["action_checkpoint"] == current["noise_runtime"]["action_checkpoint"]
    assert {str(path.relative_to(previous_boot)): path.read_bytes()
            for path in previous_boot.rglob("*") if path.is_file()} == previous_bytes
    assert all(rows(case.path)[key] == value for key, value in old_lifecycle.items())
    assert timestamp(metadata["started_at"]) >= case.raw["rollover_at"]
