"""Dedicated Noise lifecycle: synthetic raw archives, real SQLite, mock broker I/O."""
import json
import shutil
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event

from backend.app import broker_http, broker_runtime, paper_profile, paper_runtime
from backend.app.domain import utcnow
from backend.app.engine import TradingEngine
from backend.app.paper_broker_transport import PaperBrokerTransport
from backend.app.storage import Store
from tests import test_paper_noise_inputs as input_fixtures
from tests import test_paper_runtime as runtime_fixtures
from tests.test_paper_runtime import isolated_settings, runtime_record

source_case = input_fixtures.source_case
initialized_legacy = runtime_fixtures.initialized


def options(source):
    root = source["root"]
    return dict(inputs_base=root / "inputs", inputs_id=source["bundle_id"],
                history_base=root / "history", actions_base=root / "actions")


def initialize(base, sources, source, **changes):
    args = dict(reference_fx="1352.95", fx_as_of="2026-10-26T08:00:00+09:00",
                fx_source="Synthetic reference assumption", settings=isolated_settings(),
                noise_options=options(source), source_paths=sources, as_of=source["options"]["as_of"])
    args.update(changes)
    return paper_runtime.initialize_noise_profile(base, "noise-ledger", **args)


@pytest.fixture(scope="module")
def initialized_noise(tmp_path_factory, source_case):
    root = tmp_path_factory.mktemp("noise-lifecycle")
    source = root / "source.py"
    source.write_text("VERSION = 1\n")
    sources = {"fixture.py": source}
    base = root / "profiles"
    profile = initialize(base, sources, source_case)
    return SimpleNamespace(base=base, profile=profile, source_paths=sources, settings=isolated_settings(),
                           path=paper_profile.profile_database_path(base, profile),
                           options=options(source_case), as_of=source_case["options"]["as_of"], source=source_case)


def cloned(initialized_noise, tmp_path):
    base = tmp_path / "profiles"
    shutil.copytree(initialized_noise.base, base)
    return SimpleNamespace(**{**vars(initialized_noise), "base": base,
                              "path": paper_profile.profile_database_path(base, initialized_noise.profile),
                              "options": dict(initialized_noise.options)})


def read(case, *, as_of=None):
    return paper_runtime.read_existing_ledger(case.path, case.profile, noise_options=case.options,
                                               as_of=as_of or case.as_of)


def opened(case):
    return paper_runtime.open_profile(case.base, case.profile["profile_id"],
        credential_settings=case.settings, source_paths=case.source_paths, noise_options=case.options)


def stored(path, kind):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        return {key: json.loads(payload) for key, payload in connection.execute(
            "SELECT id,payload FROM records WHERE kind=?", (kind,))}


def forbid_store(monkeypatch):
    monkeypatch.setattr(paper_runtime, "Store", lambda *a, **k: pytest.fail("Mutable Store opened before raw/ledger preflight"))


def test_initial_funding_is_one_atomic_save_with_noise_and_paper_only_marker(source_case, tmp_path, monkeypatch):
    src = tmp_path / "fixture.py"
    src.write_bytes(b"VERSION = 1\n")
    calls = []
    original = Store.save
    def save(self, state, records=(), **kwargs):
        calls.append((deepcopy(state), deepcopy(records), kwargs))
        return original(self, state, records, **kwargs)
    monkeypatch.setattr(Store, "save", save)
    base = tmp_path / "new"
    profile = initialize(base, {"fixture.py": src}, source_case)
    assert len(calls) == 1 and calls[0][2] == {"strict_bars": True}
    state, rows, _ = calls[0]
    indexed = {}
    for kind, key, value in rows:
        assert key not in indexed.setdefault(kind, {})
        indexed[kind][key] = value
    assert state["cash"] == state["initial_capital"] == 739.12
    assert state["running"] is False and state["paused"] is True
    assert state["enabled_strategies"] == ["noise_area"]
    assert state["directional_migrated"] is True
    assert indexed["paper_runtime"]["main"] == indexed["paper_lifecycle"]["initialized"] == state["paper_runtime"]
    assert indexed["live_state"]["main"]["phase"] == "PAPER_ONLY"
    assert indexed["live_state"]["main"]["armed"] is False
    assert indexed["positions"]["SOXL"] == state["position"]
    point = state["noise_runtime"]["action_checkpoint"]
    assert point["head"] in indexed["noise_action_observations"]
    assert state["paper_runtime"]["noise_boot"]["action_checkpoint"] == point
    assert profile["schema_version"] == 2
    assert not {"day", "inputs_id", "context_sha256"} & set(profile)


def test_invalid_raw_input_preflight_creates_no_profile_directory_or_store(source_case, tmp_path, monkeypatch):
    source = tmp_path / "fixture.py"
    source.write_bytes(b"VERSION = 1\n")
    invalid = {**options(source_case), "inputs_id": "0" * 64}
    forbid_store(monkeypatch)
    base = tmp_path / "absent"
    with pytest.raises(ValueError):
        initialize(base, {"fixture.py": source}, source_case, noise_options=invalid)
    assert not base.exists()


def test_initialized_noise_reopens_expired_inputs_readonly_without_recapitalization(initialized_noise, monkeypatch):
    case = initialized_noise
    before = case.path.read_bytes()
    forbid_store(monkeypatch)
    state = read(case, as_of=case.as_of + timedelta(days=2))
    assert case.path.read_bytes() == before
    assert state["cash"] == 739.12 and state["orders"] == []
    assert state["paper_runtime"]["phase"] == "CLEAN"
    assert state["noise_runtime"]["inputs_archive_id"] == case.options["inputs_id"]
    with pytest.raises(paper_profile.PaperProfileError, match="PAPER_PROFILE_ALREADY_EXISTS"):
        initialize(case.base, case.source_paths, case.source)
    assert case.path.read_bytes() == before


@pytest.mark.parametrize("kind", ["source_raw", "action_sql_key"])
def test_noise_corruption_rejected_in_readonly_open_before_store(initialized_noise, tmp_path, monkeypatch, kind):
    case = cloned(initialized_noise, tmp_path)
    if kind == "source_raw":
        source_root = tmp_path / "raw-sources"
        shutil.copytree(case.source["root"], source_root)
        case.options.update(inputs_base=source_root / "inputs", history_base=source_root / "history",
                            actions_base=source_root / "actions")
        intraday = case.source["options"]["intraday_id"]
        next((source_root / "history" / intraday / "raw").iterdir()).unlink()
    else:
        with closing(sqlite3.connect(case.path)) as connection, connection:
            connection.execute("UPDATE records SET id='wrong-key' WHERE kind='noise_action_observations'")
    before = case.path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises(ValueError):
        with opened(case):
            pytest.fail("Damaged Noise ledger opened")
    assert case.path.read_bytes() == before


def test_initial_save_failure_leaves_no_funded_or_clean_state_and_cannot_retry_same_profile(source_case, tmp_path, monkeypatch):
    src = tmp_path / "fixture.py"
    src.write_bytes(b"VERSION = 1\n")
    base = tmp_path / "failed"
    original = paper_runtime.Store
    def fail_after_state(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO records"):
            raise OSError("synthetic first funding write failure")
    def failing_store(*args, **kwargs):
        store = original(*args, **kwargs)
        event.listen(store.engine, "before_cursor_execute", fail_after_state)
        return store
    monkeypatch.setattr(paper_runtime, "Store", failing_store)
    with pytest.raises(OSError, match="synthetic first funding"):
        initialize(base, {"fixture.py": src}, source_case)
    path = base / "noise-ledger" / "paper.db"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        assert connection.execute("SELECT * FROM state").fetchall() == []
        assert connection.execute("SELECT * FROM records").fetchall() == []
    before = path.read_bytes()
    with pytest.raises(ValueError, match="ALREADY_EXISTS"):
        initialize(base, {"fixture.py": src}, source_case)
    assert path.read_bytes() == before


@pytest.fixture
def shared(initialized_noise, tmp_path, monkeypatch):
    held, ports, calls, closed = {}, [], [], []
    class FakePort:
        def __init__(self):
            self.address = None
            self.closed = False
            ports.append(self)
        def setsockopt(self, *_):
            pass
        def bind(self, address):
            if address in held:
                raise OSError("synthetic lease conflict")
            held[address] = self
            self.address = address
        def getsockname(self):
            if self.closed:
                raise OSError("closed")
            return self.address
        def close(self):
            if not self.closed and self.address is not None:
                held.pop(self.address)
            self.closed = True
    monkeypatch.setattr(broker_runtime, "socket", SimpleNamespace(socket=FakePort))
    monkeypatch.setattr(broker_http, "GLOBAL_INTERVAL", 0)
    monkeypatch.setattr(broker_http, "GROUP_INTERVALS", dict.fromkeys(broker_http.GROUP_INTERVALS, 0))
    native = broker_http.BrokerHTTP._transport
    def guarded_transport(self):
        assert type(self._raw) is PaperBrokerTransport
        assert isinstance(self._raw.transport, httpx.MockTransport)
        return native(self)
    monkeypatch.setattr(broker_http.BrokerHTTP, "_transport", guarded_transport)
    def handler(request):
        calls.append(request)
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "fake-noise-token", "expires_in": 3600})
        assert request.method == "GET" and request.url.path == "/api/v1/accounts"
        return httpx.Response(200, json={"result": []})
    class Raw(httpx.MockTransport):
        def __init__(self, path, *, corrupt=None):
            super().__init__(handler)
            self.path, self.corrupt = path, corrupt
        async def aclose(self):
            closed.append(runtime_record(self.path)["phase"])
            if self.corrupt is not None:
                self.corrupt()
            await super().aclose()
    return SimpleNamespace(root=tmp_path / "shared", held=held, ports=ports, calls=calls, closed=closed, raw=Raw)


class StoppedNoiseEngine(TradingEngine):
    async def run(self):
        assert self.noise is not None and self.client._coordinated_http.policy.read_only is True
        assert await self.client.accounts() == []
        self.s.update(worker_status="STOPPED", running=False, paused=True,
                      ws_status="DISCONNECTED", reconciled=False)
        self.noise.persist(as_of=utcnow())


async def test_schema2_requires_actual_shared_runtime_before_boot_or_factory(initialized_noise, tmp_path):
    case = cloned(initialized_noise, tmp_path)
    before = case.path.read_bytes()
    with opened(case) as session:
        with pytest.raises(ValueError, match="PAPER_BROKER_RUNTIME_REQUIRED"):
            await session.run(lambda *a, **k: pytest.fail("No shared runtime reached engine factory"))
        assert session._used is False
    assert case.path.read_bytes() == before
    assert not (case.path.parent / "boots").exists()


async def test_schema2_run_binds_daily_raw_inputs_and_is_clean_only_after_shared_client_close(initialized_noise, tmp_path, shared):
    case = cloned(initialized_noise, tmp_path)
    permanent = (case.path.parent / "profile.json").read_bytes()
    clients = []
    def engine(*args, **kwargs):
        assert kwargs["noise_options"] == case.options
        value = StoppedNoiseEngine(*args, **kwargs)
        clients.append(value.client)
        return value
    async with broker_runtime.BrokerRuntime(shared.root, case.settings) as owner:
        for _ in range(2):
            with opened(case) as session:
                await session.run(engine, broker_runtime=owner, broker_transport=shared.raw(case.path))
            assert runtime_record(case.path)["phase"] == "CLEAN"
            assert clients[-1].http.is_closed and not owner._sessions
            assert shared.held
    assert shared.closed == ["ACTIVE", "ACTIVE"]
    assert len(shared.calls) == 3
    assert (case.path.parent / "profile.json").read_bytes() == permanent
    state = read(case, as_of=utcnow())
    assert state["cash"] == 739.12 and state["orders"] == []
    assert state["running"] is False and state["paused"] is True
    assert len(list((case.path.parent / "boots").iterdir())) == 2
    for directory in (case.path.parent / "boots").iterdir():
        boot = json.loads((directory / "boot.json").read_bytes())
        assert boot["schema_version"] == 2 and boot["capital_reinitialized"] is False
        assert boot["noise_binding"]["inputs_archive_id"] == case.options["inputs_id"]
        assert boot["noise_binding"]["context_sha256"] == state["noise_runtime"]["context_sha256"]
        assert boot["noise_binding"]["day"] == state["noise_area"]["day"]
        point = boot["noise_binding"]["action_checkpoint"]
        assert point["head"] in stored(case.path, "noise_action_observations")


async def test_engine_noise_identity_mismatch_closes_borrowed_client_and_never_marks_clean(initialized_noise, tmp_path, shared):
    case = cloned(initialized_noise, tmp_path)
    class WrongIdentity(StoppedNoiseEngine):
        @property
        def noise_binding(self):
            return {**super().noise_binding, "context_sha256": "0" * 64}
    async with broker_runtime.BrokerRuntime(shared.root, case.settings) as owner:
        with opened(case) as session:
            with pytest.raises(paper_runtime.PaperRuntimeError, match="PAPER_WORKER_FAILED"):
                await session.run(WrongIdentity, broker_runtime=owner, broker_transport=shared.raw(case.path))
        assert not owner._sessions
    assert runtime_record(case.path)["phase"] == "FATAL"
    assert shared.calls == []


async def test_final_raw_revalidation_after_transport_cleanup_blocks_clean_if_evidence_disappears(initialized_noise, tmp_path, shared):
    case = cloned(initialized_noise, tmp_path)
    source_root = tmp_path / "raw-copy"
    shutil.copytree(case.source["root"], source_root)
    case.options = {**case.options, "inputs_base": source_root / "inputs", "history_base": source_root / "history",
                    "actions_base": source_root / "actions"}
    target = next((source_root / "actions" / case.source["options"]["actions_id"] / "raw").iterdir())
    async with broker_runtime.BrokerRuntime(shared.root, case.settings) as owner:
        with opened(case) as session:
            with pytest.raises(paper_runtime.PaperRuntimeError, match="PAPER_WORKER_FAILED"):
                await session.run(StoppedNoiseEngine, broker_runtime=owner,
                                  broker_transport=shared.raw(case.path, corrupt=target.unlink))
        assert not owner._sessions
    assert runtime_record(case.path)["phase"] == "ACTIVE"
    assert shared.closed == ["ACTIVE"]


def test_noise_health_touch_is_derived_readonly_overlay_not_account_state(initialized_noise, tmp_path, monkeypatch):
    case = cloned(initialized_noise, tmp_path)
    with opened(case) as session:
        state = session.store.load()
        state["heartbeat"] = utcnow().isoformat()
        state["noise_status"] = {"entry_ready": False, "reason": "ACTION_EVIDENCE_EXPIRED"}
        session.store.touch(state)
    before = case.path.read_bytes()
    forbid_store(monkeypatch)
    merged = read(case, as_of=utcnow())
    assert merged["noise_status"] == state["noise_status"]
    assert merged["cash"] == 739.12 and merged["orders"] == []
    assert merged["noise_runtime"] == state["noise_runtime"]
    with closing(sqlite3.connect(case.path)) as connection:
        durable = json.loads(connection.execute("SELECT payload FROM state WHERE id=1").fetchone()[0])
    assert "noise_status" not in durable
    assert case.path.read_bytes() == before


def test_noise_health_overlay_remains_forbidden_for_legacy_schema(initialized_legacy, monkeypatch):
    base, profile_id, settings, sources, profile, path = initialized_legacy
    with paper_runtime.open_profile(base, profile_id, credential_settings=settings, source_paths=sources) as session:
        state = session.store.load()
        state["heartbeat"] = utcnow().isoformat()
        state["noise_status"] = {"entry_ready": False}
        session.store.touch(state)
    before = path.read_bytes()
    forbid_store(monkeypatch)
    with pytest.raises(ValueError, match="PAPER_HEALTH_INVALID"):
        paper_runtime.read_existing_ledger(path, profile)
    assert path.read_bytes() == before
