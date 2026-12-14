"""Persistent PAPER lifecycle: isolated SQLite, fake broker, no external effects."""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

import backend.app.paper_runtime as runtime
from backend.app.config import Settings
from backend.app.domain import iso, timestamp
from backend.app.engine import TradingEngine
from backend.app.paper_profile import profile_database_path


def isolated_settings():
    values = {name: field.get_default(call_default_factory=True)
              for name, field in Settings.model_fields.items()}
    values.update(toss_client_id='fake-client', toss_client_secret='fake-secret',
                  toss_account_seq='fake-account')
    return Settings(_env_file=None, **values)


@pytest.fixture
def initialized(tmp_path):
    source = tmp_path / 'fixture.py'
    source.write_text('VERSION = 1\n')
    sources = {'fixture.py': source}
    base = tmp_path / 'profiles'
    profile_id = 'paper-extra-test'
    settings = isolated_settings()
    profile = runtime.initialize_profile(
        base, profile_id, reference_fx='1352.95',
        fx_as_of='2026-10-26T08:00:00+09:00', fx_source='Synthetic test assumption',
        strategy='multifactor', settings=settings, source_paths=sources,
    )
    return base, profile_id, settings, sources, profile, profile_database_path(base, profile)


def open_existing(case):
    base, profile_id, settings, sources, _, _ = case
    return runtime.open_profile(base, profile_id, credential_settings=settings, source_paths=sources)


def mutate(path, operation):
    with closing(sqlite3.connect(path)) as conn:
        with conn:
            operation(conn)


def runtime_record(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        row = conn.execute("SELECT payload FROM records WHERE kind='paper_runtime' AND id='main'").fetchone()
        assert row is not None
        return json.loads(row[0])


def forbid_store(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('Store was constructed before preflight rejection')
    monkeypatch.setattr(runtime, 'Store', forbidden)


def test_read_only_preflight_does_not_open_store_or_change_database(initialized, monkeypatch):
    *_, profile, path = initialized
    before = path.read_bytes()
    forbid_store(monkeypatch)
    state = runtime.read_existing_ledger(path, profile)
    assert state['cash'] == 739.12
    assert state['running'] is False and state['paused'] is True
    assert path.read_bytes() == before


@pytest.mark.parametrize('problem', ['missing', 'empty', 'not_sqlite', 'missing_table'])
def test_bad_database_rejected_before_mutating_store(initialized, monkeypatch, problem):
    *_, path = initialized
    if problem == 'missing':
        path.unlink()
    elif problem == 'empty':
        path.write_bytes(b'')
    elif problem == 'not_sqlite':
        path.write_bytes(b'broken database preserved for diagnosis')
    else:
        mutate(path, lambda conn: conn.execute('DROP TABLE worker_health'))
    before = path.read_bytes() if path.exists() else None
    forbid_store(monkeypatch)
    with pytest.raises((ValueError, RuntimeError)):
        with open_existing(initialized):
            pytest.fail('Invalid existing ledger was opened')
    assert (path.read_bytes() if path.exists() else None) == before


@pytest.mark.parametrize('problem', ['missing_position', 'extra_position', 'missing_runtime', 'extra_state'])
def test_durable_identity_damage_rejected_without_store_repair(initialized, monkeypatch, problem):
    *_, path = initialized
    def damage(conn):
        if problem == 'missing_position':
            conn.execute("DELETE FROM records WHERE kind='positions'")
        elif problem == 'extra_position':
            conn.execute("INSERT INTO records(kind,id,payload) SELECT kind,'TQQQ',payload FROM records WHERE kind='positions' AND id='SOXL'")
        elif problem == 'missing_runtime':
            conn.execute("DELETE FROM records WHERE kind='paper_runtime'")
        else:
            conn.execute('INSERT INTO state(id,payload) SELECT 2,payload FROM state WHERE id=1')
    mutate(path, damage)
    before = path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises((ValueError, RuntimeError)):
        with open_existing(initialized):
            pytest.fail('Inconsistent durable identities were accepted')
    assert path.read_bytes() == before


@pytest.mark.parametrize('field,value', [('cash', 0), ('running', True), ('paper_runtime', {'phase': 'CLEAN'})])
def test_health_cannot_override_account_or_lifecycle(initialized, monkeypatch, field, value):
    *_, path = initialized
    def damage(conn):
        state = json.loads(conn.execute('SELECT payload FROM state WHERE id=1').fetchone()[0])
        health = {key: state[key] for key in
                  ('heartbeat', 'last_tick', 'quotes', 'ws_status', 'toss_status', 'last_block')}
        health.update(microstructure={}, paper_price_risk=None, price_validation={}, market_journal={})
        health['heartbeat'] = iso(timestamp(state['heartbeat']) + timedelta(microseconds=1))
        health[field] = value
        conn.execute('INSERT INTO worker_health(id,payload) VALUES(1,?)', (json.dumps(health),))
    mutate(path, damage)
    before = path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises((ValueError, RuntimeError)):
        with open_existing(initialized):
            pytest.fail('Health payload overrode durable account/lifecycle')
    assert path.read_bytes() == before


def test_pending_restart_command_is_preserved_and_cannot_auto_resume(initialized, monkeypatch):
    *_, path = initialized
    def damage(conn):
        state = json.loads(conn.execute('SELECT payload FROM state WHERE id=1').fetchone()[0])
        conn.execute('INSERT INTO commands(id,payload,status,result,created) VALUES(?,?,?,?,?)',
                     ('queued-start', json.dumps({'action': 'start'}), 'PENDING', None, state['heartbeat']))
    mutate(path, damage)
    before = path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises((ValueError, RuntimeError)):
        with open_existing(initialized):
            pytest.fail('Pending command could execute after restart')
    assert path.read_bytes() == before


_CHILD = r'''
import sys
from pathlib import Path
import backend.app.paper_runtime as runtime
from backend.app.config import Settings
values = {name: field.get_default(call_default_factory=True)
          for name, field in Settings.model_fields.items()}
settings = Settings(_env_file=None, **values)
base, profile_id, source, mode = sys.argv[1:]
if mode == 'blocked':
    def forbidden(*args, **kwargs):
        raise AssertionError('STORE_TOUCHED')
    runtime.Store = forbidden
try:
    with runtime.open_profile(Path(base), profile_id, credential_settings=settings,
                              source_paths={'fixture.py': Path(source)}):
        print('OPEN')
except (ValueError, RuntimeError):
    print('LOCKED')
'''


def child_open(case, mode):
    base, profile_id, _, sources, _, _ = case
    project = Path(runtime.__file__).resolve().parents[2]
    return subprocess.run([sys.executable, '-B', '-c', _CHILD,
                           str(base), profile_id, str(sources['fixture.py']), mode],
                          cwd=project, env={**os.environ, 'PYTHONPATH': str(project)},
                          text=True, capture_output=True, timeout=10, check=False)


def test_real_process_lock_is_held_through_open_context_and_released(initialized):
    *_, path = initialized
    before = runtime_record(path)
    with open_existing(initialized):
        blocked = child_open(initialized, 'blocked')
        assert blocked.returncode == 0, blocked.stderr
        assert blocked.stdout.strip() == 'LOCKED'
    released = child_open(initialized, 'open')
    assert released.returncode == 0, released.stderr
    assert released.stdout.strip() == 'OPEN'
    assert runtime_record(path) == before  # Merely opening never creates a boot.


def test_same_process_second_owner_rejects_before_store(initialized, monkeypatch):
    with open_existing(initialized):
        forbid_store(monkeypatch)
        with pytest.raises((ValueError, RuntimeError)):
            with open_existing(initialized):
                pytest.fail('A second writer entered the same profile')


@pytest.mark.parametrize('kind', ['symlink', 'hardlink'])
def test_lock_path_cannot_alias_another_file(initialized, tmp_path, monkeypatch, kind):
    base, profile_id, *_ = initialized
    lock = base / '.locks' / (profile_id + '.lock')
    assert lock.is_file()
    lock.unlink()  # Test fixture has no active owner.
    target = tmp_path / 'unrelated-lock'
    target.write_bytes(b'preserve unrelated file')
    target.chmod(0o600)
    if kind == 'symlink':
        lock.symlink_to(target)
    else:
        os.link(target, lock)
    forbid_store(monkeypatch)
    with pytest.raises((ValueError, RuntimeError)):
        with open_existing(initialized):
            pytest.fail('Aliased lock inode was accepted')
    assert target.read_bytes() == b'preserve unrelated file'


class OfflineEngine(TradingEngine):
    def __init__(self, config, store, *, paper_only, paper_profile_id):
        assert paper_only is True
        def reject_network(request):
            raise AssertionError('Offline lifecycle test attempted HTTP')
        super().__init__(config, store, paper_only=paper_only,
                         paper_profile_id=paper_profile_id,
                         broker_transport=httpx.MockTransport(reject_network))

    async def run(self):
        self.s.update(worker_status='STOPPED', running=False, paused=False,
                      ws_status='DISCONNECTED', reconciled=False)
        self.persist()


@pytest.mark.asyncio
async def test_clean_phase_is_committed_only_after_client_close(initialized):
    observations = []
    class ObservedClose(OfflineEngine):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            close = self.client.close
            async def observed_close():
                observations.append(self.db.records('paper_runtime')[0]['phase'])
                await close()
            self.client.close = observed_close
    with open_existing(initialized) as session:
        await session.run(ObservedClose)
        assert observations and all(phase == 'ACTIVE' for phase in observations)
        assert session.store.records('paper_runtime')[0]['phase'] == 'CLEAN'
        state = session.store.load()
        assert state['paused'] is True and state['running'] is False
        assert state['cash'] == 739.12


@pytest.mark.asyncio
async def test_client_close_failure_never_marks_stopped_snapshot_clean(initialized):
    class BadClose(OfflineEngine):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            close = self.client.close
            async def bad_close():
                await close()
                raise OSError('private-path-must-not-be-persisted')
            self.client.close = bad_close
    with open_existing(initialized) as session:
        with pytest.raises((ValueError, RuntimeError, OSError)):
            await session.run(BadClose)
        record = session.store.records('paper_runtime')[0]
        assert record['phase'] in {'FATAL', 'ACTIVE'}
        assert 'private-path' not in json.dumps(record)
    with pytest.raises((ValueError, RuntimeError)):
        with open_existing(initialized):
            pytest.fail('Failed teardown was accepted as a clean restart')


@pytest.mark.asyncio
async def test_cancelled_running_boot_is_latched_and_never_refunded(initialized):
    entered = asyncio.Event()
    class BlockingRun(OfflineEngine):
        async def run(self):
            self.s.update(worker_status='RUNNING')
            self.persist()
            entered.set()
            await asyncio.Event().wait()
    async def owner():
        with open_existing(initialized) as session:
            await session.run(BlockingRun)
    task = asyncio.create_task(owner())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        result = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
        assert isinstance(result[0], asyncio.CancelledError)
        *_, profile, path = initialized
        assert runtime_record(path)['phase'] in {'FATAL', 'ACTIVE'}
        assert runtime.read_existing_ledger(path, profile)['cash'] == 739.12
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    with pytest.raises((ValueError, RuntimeError)):
        with open_existing(initialized):
            pytest.fail('Cancelled active boot restarted automatically')


_CRASH_CHILD = r'''
import asyncio
import os
import sys
from pathlib import Path
import httpx
import backend.app.paper_runtime as runtime
from backend.app.config import Settings
from backend.app.engine import TradingEngine
values = {name: field.get_default(call_default_factory=True)
          for name, field in Settings.model_fields.items()}
settings = Settings(_env_file=None, **values)
base, profile_id, source = sys.argv[1:]
class CrashEngine(TradingEngine):
    def __init__(self, config, store, *, paper_only, paper_profile_id):
        def forbidden(request):
            raise AssertionError('No HTTP')
        super().__init__(config, store, paper_only=paper_only,
                         paper_profile_id=paper_profile_id,
                         broker_transport=httpx.MockTransport(forbidden))
    async def run(self):
        self.s.update(worker_status='RUNNING')
        self.persist()
        os._exit(23)
async def main():
    with runtime.open_profile(Path(base), profile_id, credential_settings=settings,
                              source_paths={'fixture.py': Path(source)}) as session:
        await session.run(CrashEngine)
asyncio.run(main())
'''


def test_real_process_crash_releases_lock_but_active_wal_state_refuses_restart(initialized, monkeypatch):
    base, profile_id, _, sources, profile, path = initialized
    project = Path(runtime.__file__).resolve().parents[2]
    crashed = subprocess.run([sys.executable, '-B', '-c', _CRASH_CHILD,
                              str(base), profile_id, str(sources['fixture.py'])],
                             cwd=project, env={**os.environ, 'PYTHONPATH': str(project)},
                             text=True, capture_output=True, timeout=10, check=False)
    assert crashed.returncode == 23, crashed.stderr
    state = runtime.read_existing_ledger(path, profile)
    assert state['paper_runtime']['phase'] == 'ACTIVE'
    assert state['worker_status'] == 'RUNNING' and state['cash'] == 739.12
    with runtime.profile_writer_lock(base, profile_id):
        pass  # Kernel releases flock on exit; that does not make a boot CLEAN.
    before = path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises((ValueError, RuntimeError), match='UNCLEAN'):
        with open_existing(initialized):
            pytest.fail('Crash was mistaken for clean restart')
    assert path.read_bytes() == before


def test_funding_transaction_rolls_back_and_partial_profile_cannot_be_reinitialized(initialized, monkeypatch):
    base, _, settings, sources, _, _ = initialized
    profile_id = 'failed-initialization'
    def fail_records(*args, **kwargs):
        raise RuntimeError('injected failure after snapshot insert')
    monkeypatch.setattr(runtime.Store, '_write_records', fail_records)
    arguments = dict(reference_fx='1352.95', fx_as_of='2026-10-26T08:00:00+09:00',
                     fx_source='Synthetic test assumption', strategy='multifactor',
                     settings=settings, source_paths=sources)
    with pytest.raises((ValueError, RuntimeError)):
        runtime.initialize_profile(base, profile_id, **arguments)
    path = base / profile_id / 'paper.db'
    assert (path.parent / 'profile.json').is_file() and path.is_file()
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        assert conn.execute('SELECT COUNT(*) FROM state').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM records').fetchone()[0] == 0
    before = path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises((ValueError, RuntimeError)):
        runtime.initialize_profile(base, profile_id, **arguments)
    with pytest.raises((ValueError, RuntimeError)):
        with runtime.open_profile(base, profile_id, credential_settings=settings, source_paths=sources):
            pytest.fail('Partially initialized profile was adopted')
    assert path.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_during_close', [False, True])
async def test_stalled_close_is_bounded_and_never_publishes_clean(initialized, monkeypatch, cancel_during_close):
    monkeypatch.setattr(runtime, 'CLIENT_CLOSE_TIMEOUT', .02)
    closing_started = asyncio.Event()
    native_closers = []
    class StalledClose(OfflineEngine):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            native_closers.append(self.client.close)
            async def stalled_close():
                closing_started.set()
                await asyncio.Event().wait()
            self.client.close = stalled_close
    async def owner():
        with open_existing(initialized) as session:
            await session.run(StalledClose)
    task = asyncio.create_task(owner())
    try:
        await asyncio.wait_for(closing_started.wait(), 1)
        if cancel_during_close:
            task.cancel()
        result = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
        expected = asyncio.CancelledError if cancel_during_close else runtime.PaperRuntimeError
        assert isinstance(result[0], expected)
        *_, profile, path = initialized
        assert runtime_record(path)['phase'] == 'FATAL'
        assert runtime.read_existing_ledger(path, profile)['cash'] == 739.12
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for close in native_closers:
            await close()
    with pytest.raises((ValueError, RuntimeError)):
        with open_existing(initialized):
            pytest.fail('Timed-out client teardown was accepted as CLEAN')


@pytest.mark.asyncio
async def test_spawned_run_cannot_outlive_context_owner_or_write_boot(initialized):
    *_, path = initialized
    before = runtime_record(path)
    with open_existing(initialized) as session:
        result = await asyncio.gather(asyncio.create_task(session.run(OfflineEngine)), return_exceptions=True)
        assert isinstance(result[0], runtime.PaperRuntimeError)
        assert runtime_record(path) == before
    assert not (path.parent / 'boots').exists()


def test_duplicate_initialization_never_reopens_or_funds_existing_ledger(initialized, monkeypatch):
    base, profile_id, settings, sources, profile, path = initialized
    before = path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises(runtime.PaperProfileError, match="ALREADY_EXISTS"):
        runtime.initialize_profile(base, profile_id, reference_fx="1000",
            fx_as_of=profile["fx_as_of"], fx_source="changed assumption", strategy="multifactor",
            settings=settings, source_paths=sources)
    assert path.read_bytes() == before
    assert runtime.read_existing_ledger(path, profile)["initial_capital"] == 739.12



def test_source_change_refuses_before_store(initialized, monkeypatch):
    _, _, _, sources, _, path = initialized
    sources["fixture.py"].write_text("VERSION = 2\n")
    before = path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises(runtime.PaperProfileError, match="SOURCE_CHANGED"):
        with open_existing(initialized):
            pytest.fail("Changed code adopted prior experiment")
    assert path.read_bytes() == before


def test_operational_database_setting_cannot_redirect_profile(initialized, tmp_path):
    base, profile_id, _, sources, profile, path = initialized
    operational = tmp_path / "production.db"
    operational.write_bytes(b"DO NOT OPEN THIS")
    credentials = isolated_settings().model_copy(update={
        "database_url": "sqlite:///" + str(operational), "initial_capital": 999999,
    })
    with runtime.open_profile(base, profile_id, credential_settings=credentials,
                              source_paths=sources) as session:
        assert session.config.database_url == "sqlite:///" + str(path)
        assert session.config.initial_capital == float(profile["initial_usd"])
    assert operational.read_bytes() == b"DO NOT OPEN THIS"


def test_effective_execution_policy_cannot_drift_from_frozen_profile(initialized, monkeypatch):
    *_, path = initialized
    def damage(conn):
        state = json.loads(conn.execute("SELECT payload FROM state WHERE id=1").fetchone()[0])
        assert state["execution_mode"] == "MARKET"
        state["execution_mode"] = "LIMIT_PASSIVE"
        conn.execute("UPDATE state SET payload=? WHERE id=1", (json.dumps(state),))
    mutate(path, damage)
    forbid_store(monkeypatch)
    with pytest.raises(runtime.PaperProfileError, match="PROFILE_MISMATCH"):
        with open_existing(initialized):
            pytest.fail("Changed execution policy was adopted")


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["source", "metadata", "missing"])
async def test_boot_evidence_must_remain_intact_even_if_current_source_matches(initialized, monkeypatch, problem):
    with open_existing(initialized) as session:
        await session.run(OfflineEngine)
    *_, path = initialized
    boot = next((path.parent / "boots").iterdir())
    if problem == "source":
        (boot / "code/fixture.py").write_text("CHANGED = True\n")
    elif problem == "metadata":
        (boot / "boot.json").write_text('{"capital_reinitialized": true}')
    else:
        (boot / "boot.json").unlink()
    before = path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises(runtime.PaperProfileError):
        with open_existing(initialized):
            pytest.fail("Lost boot evidence was accepted")
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_partial_fill_restart_preserves_cash_positions_fees_exit_intent_and_kill(initialized):
    from copy import deepcopy

    from backend.app.domain import Bar
    class PartialRun(OfflineEngine):
        async def run(self):
            self.s.update(running=True, paused=False)
            buy = self.p.order("BUY", 3, 42, "2026-10-26T14:00:00+00:00", ["test"], mode="MARKET")
            self.p.execute_pending(Bar("SOXL", "2026-10-26T14:00:01+00:00", 42, 42, 42, 42,
                                       300, "toss_tick"), bid=41.99, ask=42.01)
            assert buy["filled"] == 3
            sell = self.p.order("SELL", 3, 42, "2026-10-26T14:00:02+00:00", ["test"], mode="MARKET")
            self.p.execute_pending(Bar("SOXL", "2026-10-26T14:00:03+00:00", 42, 42, 42, 42,
                                       100, "toss_tick"), bid=41.99, ask=42.01)
            assert sell["filled"] == 1 and sell["status"] == "PARTIALLY_FILLED"
            self.s.update(kill_level=2, daily_halted=True, paused=True)
            self.s["paper_exit_intent"] = {"reason": "STOP_LOSS_ON_TRADE",
                                          "created": "2026-10-26T14:00:02+00:00"}
            await super().run()
    with open_existing(initialized) as session:
        await session.run(PartialRun)
        before = deepcopy(session.store.load())
    preserved = ("cash", "initial_capital", "position", "fills", "trades", "fees",
                 "realized", "paper_exit_intent", "kill_level", "daily_halted")
    for _ in range(2):
        with open_existing(initialized) as session:
            await session.run(OfflineEngine)
            after = session.store.load()
            assert {k: after[k] for k in preserved} == {k: before[k] for k in preserved}
            assert after["paused"] is True and after["running"] is False
            assert after["orders"][-1]["status"] == "CANCELLED"
            assert after["orders"][-1]["filled"] == 1
            assert after["position"]["quantity"] == 2
    *_, profile, path = initialized
    assert runtime.read_existing_ledger(path, profile)["position"]["quantity"] == 2


@pytest.mark.asyncio
async def test_failed_run_uses_last_durable_account_not_dirty_memory(initialized):
    class DirtyFailure(OfflineEngine):
        async def run(self):
            await super().run()
            self.s["cash"] = 0  # Never persisted.
            self.s["paper_exit_intent"] = {"reason": "uncommitted"}
            raise OSError("never-record-this-private-account-text")
    with open_existing(initialized) as session:
        with pytest.raises(runtime.PaperRuntimeError, match="^PAPER_WORKER_FAILED$"):
            await session.run(DirtyFailure)
        saved = session.store.load()
        assert saved["cash"] == 739.12 and saved["paper_exit_intent"] is None
        assert saved["paper_runtime"]["phase"] == "FATAL"
        assert "never-record-this" not in json.dumps(saved)
    with pytest.raises(runtime.PaperRuntimeError, match="FATAL_REQUIRES_REVIEW"):
        with open_existing(initialized):
            pytest.fail("FATAL was cleared")


@pytest.mark.asyncio
async def test_failed_fatal_persistence_leaves_active_and_refuses_next_boot(initialized, monkeypatch):
    class Failure(OfflineEngine):
        async def run(self):
            await super().run()
            raise OSError("worker failure")
    with open_existing(initialized) as session:
        save = session.store.save
        def fail_fatal(state, *args, **kwargs):
            if state["paper_runtime"]["phase"] == "FATAL":
                raise OSError("disk unavailable")
            return save(state, *args, **kwargs)
        monkeypatch.setattr(session.store, "save", fail_fatal)
        with pytest.raises(runtime.PaperRuntimeError):
            await session.run(Failure)
        assert session.store.load()["paper_runtime"]["phase"] == "ACTIVE"
    with pytest.raises(runtime.PaperRuntimeError, match="UNCLEAN_SHUTDOWN"):
        with open_existing(initialized):
            pytest.fail("Uncertain boot restarted")


@pytest.mark.asyncio
async def test_run_must_be_awaited_in_context_owner_task(initialized):
    with open_existing(initialized) as session:
        task = asyncio.create_task(session.run(OfflineEngine))
        with pytest.raises(runtime.PaperRuntimeError, match="OWNER_REQUIRED"):
            await task
        assert session.store.load()["paper_runtime"]["phase"] == "CLEAN"
        await session.run(OfflineEngine)
        with pytest.raises(runtime.PaperRuntimeError, match="NOT_AVAILABLE"):
            await session.run(OfflineEngine)
    with pytest.raises(runtime.PaperRuntimeError, match="NOT_AVAILABLE"):
        await session.run(OfflineEngine)


def test_health_merge_must_agree_with_actual_store_time_order(initialized, monkeypatch):
    *_, path = initialized
    def damage(conn):
        state = json.loads(conn.execute("SELECT payload FROM state WHERE id=1").fetchone()[0])
        # Same instant but a lexically earlier positive offset string's UTC instant is later.
        state["heartbeat"] = "2026-10-27T01:00:00+00:00"
        conn.execute("UPDATE state SET payload=? WHERE id=1", (json.dumps(state),))
        conn.execute("INSERT INTO worker_health VALUES(1,?)", (json.dumps({
            "heartbeat": "2026-10-27T02:00:00+09:00",
        }),))
    mutate(path, damage)
    forbid_store(monkeypatch)
    with pytest.raises(runtime.PaperRuntimeError, match="HEALTH_TIME_ORDER_INVALID"):
        with open_existing(initialized):
            pytest.fail("Different health merges accepted")


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["missing_history", "deleted_live_history", "order_sql_id"])
async def test_order_history_or_identity_damage_is_not_silently_migrated(initialized, monkeypatch, problem):
    class PendingOrder(OfflineEngine):
        async def run(self):
            self.p.order("BUY", 1, 42, "2026-10-26T14:00:00+00:00", ["test"], mode="MARKET")
            await super().run()
    with open_existing(initialized) as session:
        await session.run(PendingOrder)
    *_, path = initialized
    def damage(conn):
        if problem == "missing_history":
            conn.execute("DROP TRIGGER order_history_no_delete")
            conn.execute("DELETE FROM order_record_history")
            conn.execute("CREATE TRIGGER order_history_no_delete BEFORE DELETE ON order_record_history "
                         "BEGIN SELECT RAISE(ABORT,'ORDER_HISTORY_APPEND_ONLY'); END")
        elif problem == "deleted_live_history":
            conn.execute("INSERT INTO order_record_history SELECT 'live_orders',record_id,revision,"
                         "observed_at,source,previous_record_sha256,record_sha256,snapshot_sha256,"
                         "snapshot,schema_version FROM order_record_history")
        else:
            conn.execute("UPDATE records SET id='wrong-id' WHERE kind='orders'")
    mutate(path, damage)
    before = path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises(runtime.PaperProfileError):
        with open_existing(initialized):
            pytest.fail("History/identity damage accepted")
    assert path.read_bytes() == before
