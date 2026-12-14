"""CLI dispatch only; no actual auth, network, signals, profile mutation or services."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import noise_paper as cli

BASE = ["--profiles-root", "/synthetic/profiles", "--profile-id", "isolated-paper",
        "--inputs-id", "a" * 64, "--history-root", "/synthetic/history",
        "--actions-root", "/synthetic/actions", "--inputs-root", "/synthetic/inputs"]
SEED = ["collect-history", "--collect", "--day", "2026-10-26", "--output", "/synthetic/observations",
        "--history-root", "/synthetic/history", "--shared-broker-root", "/synthetic/shared"]
PREPARE = ["prepare-inputs", "--collect", "--day", "2026-10-26", "--output", "/synthetic/observations",
           "--intraday-id", "b" * 64, "--daily-id", "c" * 64,
           "--history-root", "/synthetic/history", "--actions-root", "/synthetic/actions",
           "--inputs-root", "/synthetic/inputs"]
INITIALIZE = ["initialize", *BASE, "--reference-fx", "1352.95",
              "--fx-as-of", "2026-10-26T08:00:00+09:00", "--fx-source", "Synthetic assumption"]
RUN = ["run", *BASE, "--shared-broker-root", "/synthetic/shared", "--capture-root", "/synthetic/capture"]
NOW = datetime(2026, 10, 26, 14, 0, tzinfo=timezone.utc)
FX = ['collect-reference-fx', '--collect', '--output', '/synthetic/fx',
      '--shared-broker-root', '/synthetic/shared']


@pytest.fixture
def calls(monkeypatch):
    events = []
    settings = SimpleNamespace(dry_run=True, data_source="toss")
    def configure(**kwargs):
        assert kwargs == {"dry_run": True, "data_source": "toss"}
        events.append(("settings", kwargs))
        return settings
    monkeypatch.setattr(cli, "Settings", configure)
    monkeypatch.setattr(cli, "utcnow", lambda: NOW)
    def run(operation):
        events.append(("run_cli", None))
        return asyncio.run(operation())
    monkeypatch.setattr(cli, "run_cli", run)
    return events, settings


def args(values):
    return cli.parser().parse_args(values)


def test_seed_dispatch_owns_shared_readonly_scope_and_preserves_explicit_output(monkeypatch, calls):
    events, settings = calls
    client, transport = object(), object()
    monkeypatch.setattr(cli, "PaperBrokerTransport", lambda: transport)
    def plan(day, **kwargs):
        events.append(("plan", (day, kwargs)))
    monkeypatch.setattr(cli, "seed_request_plan", plan)
    class Runtime:
        @asynccontextmanager
        async def session(self, config, **kwargs):
            assert config is settings
            assert kwargs == {"priority": "background", "read_only": True, "transport": transport}
            events.append(("session_enter", None))
            yield client
            events.append(("session_exit", None))
    @asynccontextmanager
    async def scope(**kwargs):
        assert kwargs == {"shared_broker_root": Path("/synthetic/shared"), "config": settings}
        events.append(("scope_enter", None))
        yield Runtime()
        events.append(("scope_exit", None))
    monkeypatch.setattr(cli, "broker_process_scope", scope)
    async def collect(value, **kwargs):
        assert value is client
        assert kwargs == {"day": "2026-10-26", "output": Path("/synthetic/observations"),
                          "history_base": Path("/synthetic/history"), "max_pages": 37}
        events.append(("collect", None))
        return Path("/synthetic/observations/runs/saved"), {"intraday_id": "1" * 64, "daily_id": "2" * 64}
    monkeypatch.setattr(cli, "collect_seed_history", collect)
    result = cli.dispatch(args([*SEED, "--max-pages", "37"]))
    assert result["status"] == "COLLECTED" and result["intraday_id"] == "1" * 64
    names = [name for name, _ in events]
    assert names == ["run_cli", "plan", "settings", "scope_enter", "session_enter", "collect", "session_exit", "scope_exit"]


@pytest.mark.parametrize('failure', [False, True])
def test_fx_scope_is_paper_only_and_drains_on_collection_failure(monkeypatch, calls, failure):
    events, settings = calls
    client, transport = object(), object()
    monkeypatch.setattr(cli, 'PaperBrokerTransport', lambda: transport)
    class Runtime:
        @asynccontextmanager
        async def session(self, config, **kwargs):
            assert config is settings
            assert kwargs == dict(priority='background', read_only=True, transport=transport)
            try:
                yield client
            finally:
                events.append(('client_closed', None))
    @asynccontextmanager
    async def scope(**kwargs):
        assert kwargs == dict(shared_broker_root=Path('/synthetic/shared'), config=settings)
        try:
            yield Runtime()
        finally:
            events.append(('runtime_closed', None))
    async def collect(value, **kwargs):
        assert value is client and kwargs == dict(output=Path('/synthetic/fx'))
        if failure:
            raise ValueError('SYNTHETIC_FX_FAILURE')
        return Path('/synthetic/fx/runs/saved'), dict(reference_fx='1400', actual_conversion=False)
    monkeypatch.setattr(cli, 'broker_process_scope', scope)
    monkeypatch.setattr(cli, 'collect_reference_fx', collect)
    if failure:
        with pytest.raises(ValueError, match='SYNTHETIC_FX_FAILURE'):
            cli.dispatch(args(FX))
    else:
        result = cli.dispatch(args(FX))
        assert result['status'] == 'COLLECTED' and result['actual_conversion'] is False
    assert [name for name, _ in events][-2:] == ['client_closed', 'runtime_closed']


@pytest.mark.parametrize("max_pages", ["0", "129"])
def test_invalid_seed_budget_rejects_before_settings_or_shared_scope(monkeypatch, calls, max_pages):
    events, _ = calls
    monkeypatch.setattr(cli, "seed_request_plan", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "broker_process_scope", lambda **kw: pytest.fail("Invalid budget joined broker"))
    with pytest.raises(ValueError, match="PAGE_LIMIT_INVALID"):
        cli.dispatch(args([*SEED, "--max-pages", max_pages]))
    assert [name for name, _ in events] == ["run_cli"]


def test_public_prepare_dispatch_never_constructs_settings_or_broker(monkeypatch, calls):
    events, _ = calls
    monkeypatch.setattr(cli, "_settings", lambda: pytest.fail("Public input preparation read broker settings"))
    monkeypatch.setattr(cli, "broker_process_scope", lambda **kw: pytest.fail("Public preparation joined broker"))
    async def prepare(**kwargs):
        assert kwargs == {"intraday_id": "b" * 64, "daily_id": "c" * 64, "day": "2026-10-26",
            "output": Path("/synthetic/observations"), "history_base": Path("/synthetic/history"),
            "actions_base": Path("/synthetic/actions"), "inputs_base": Path("/synthetic/inputs")}
        return Path("/synthetic/run"), {"inputs_id": "d" * 64, "actual_trades": False}
    monkeypatch.setattr(cli, "prepare_daily_inputs", prepare)
    result = cli.dispatch(args(PREPARE))
    assert result["status"] == "PREPARED" and result["inputs_id"] == "d" * 64
    assert [name for name, _ in events] == ["run_cli"]


def input_preflight(monkeypatch, events, *, ready=True, window=True):
    context = object()
    def load(base, ident, **kwargs):
        assert base == Path("/synthetic/inputs") and ident == "a" * 64
        assert kwargs == {"history_base": Path("/synthetic/history"), "actions_base": Path("/synthetic/actions"), "as_of": NOW}
        events.append(("load", None))
        return SimpleNamespace(context=lambda: context)
    monkeypatch.setattr(cli, "load_inputs", load)
    def check(value, at):
        assert value is context and at == NOW
        events.append(("window", None))
        if not window:
            raise ValueError("PAPER_NOISE_CURRENT_SESSION_REQUIRED")
    monkeypatch.setattr(cli, "_window", check)
    class Gate:
        def __init__(self, value, **kwargs):
            assert value is context and kwargs == {"actions_base": Path("/synthetic/actions"), "as_of": NOW}
            events.append(("gate", None))
        def status(self, *, as_of):
            assert as_of == NOW
            return {"entry_ready": ready}
    monkeypatch.setattr(cli, "NoiseActionGate", Gate)


def test_initialize_is_offline_after_current_fresh_context_preflight(monkeypatch, calls):
    events, settings = calls
    input_preflight(monkeypatch, events)
    monkeypatch.setattr(cli, "broker_process_scope", lambda **kw: pytest.fail("Initialize joined broker"))
    def initialize(base, ident, **kwargs):
        assert base == Path("/synthetic/profiles") and ident == "isolated-paper"
        assert kwargs["settings"] is settings
        assert kwargs["noise_options"] == cli._options(args(INITIALIZE))
        assert kwargs["reference_fx"] == "1352.95"
        events.append(("initialize", None))
        return {"profile_id": ident, "sha256": "e" * 64}
    monkeypatch.setattr(cli, "initialize_noise_profile", initialize)
    result = cli.dispatch(args(INITIALIZE))
    assert result == {"status": "INITIALIZED", "profile_id": "isolated-paper", "profile_sha256": "e" * 64, "actual_trades": False}
    assert [name for name, _ in events] == ["settings", "load", "window", "gate", "initialize"]


@pytest.mark.parametrize("failure", ["stale", "window"])
def test_initialize_rejects_stale_or_wrong_day_before_any_profile_write(monkeypatch, calls, failure):
    events, _ = calls
    input_preflight(monkeypatch, events, ready=failure != "stale", window=failure != "window")
    monkeypatch.setattr(cli, "initialize_noise_profile", lambda *a, **kw: pytest.fail("Invalid context wrote profile"))
    with pytest.raises(ValueError):
        cli.dispatch(args(INITIALIZE))
    assert "initialize" not in [name for name, _ in events]


def test_rollover_forwards_old_and_new_explicit_ids_without_starting_runtime(monkeypatch, calls):
    events, settings = calls
    monkeypatch.setattr(cli, "broker_process_scope", lambda **kw: pytest.fail("Rollover joined broker"))
    def rollover(base, ident, **kwargs):
        assert kwargs["credential_settings"] is settings
        assert kwargs["noise_options"]["inputs_id"] == "a" * 64
        assert kwargs["next_inputs_id"] == "f" * 64 and kwargs["as_of"] == NOW
        events.append(("rollover", None))
        return {"binding": {"day": "2026-10-27", "inputs_archive_id": "f" * 64}}
    monkeypatch.setattr(cli, "rollover_noise_profile", rollover)
    result = cli.dispatch(args(["rollover", *BASE, "--next-inputs-id", "f" * 64]))
    assert result["status"] == "ROLLED_OVER" and result["actual_trades"] is False
    assert [name for name, _ in events] == ["settings", "rollover"]


@pytest.mark.parametrize("start", [False, True])
def test_run_uses_cooperative_noise_wrapper_with_explicit_start_flag(monkeypatch, calls, start):
    events, settings = calls
    stop = object()
    def wrapped(operation):
        events.append(("run_noise_cli", None))
        return asyncio.run(operation(stop))
    monkeypatch.setattr(cli, "run_noise_cli", wrapped)
    async def run(base, ident, **kwargs):
        assert kwargs["credential_settings"] is settings and kwargs["stop"] is stop
        assert kwargs["start_paper"] is start
        assert kwargs["shared_broker_root"] == Path("/synthetic/shared")
        assert kwargs["capture_root"] == Path("/synthetic/capture")
        assert kwargs["noise_options"]["inputs_id"] == "a" * 64
        return {"status": "STOPPED", "reason": "SIGNAL_SIGTERM", "actual_trades": False}
    monkeypatch.setattr(cli, "run_noise_profile", run)
    result = cli.dispatch(args([*RUN, *(["--start-paper"] if start else [])]))
    assert result["status"] == "STOPPED"
    assert [name for name, _ in events] == ["settings", "run_noise_cli"]


@pytest.mark.parametrize("command", [SEED, PREPARE])
def test_collection_requires_explicit_collect_flag_before_dispatch(monkeypatch, command):
    monkeypatch.setattr(cli, "dispatch", lambda value: pytest.fail("Missing opt-in dispatched collection"))
    with pytest.raises(SystemExit) as exc:
        cli.main([value for value in command if value != "--collect"])
    assert exc.value.code == 2


@pytest.mark.parametrize("failure", [ValueError("private token and account text"), cli.BrokerProcessTerminated()])
def test_main_prints_fixed_failure_or_termination_without_details(monkeypatch, capsys, failure):
    def failed(args):
        raise failure
    monkeypatch.setattr(cli, "dispatch", failed)
    code = cli.main(RUN)
    printed = json.loads(capsys.readouterr().out)
    if isinstance(failure, cli.BrokerProcessTerminated):
        assert code == 130 and printed == {"status": "STOPPED", "reason": "COLLECTION_TERMINATED"}
    else:
        assert code == 1 and printed == {"status": "FAILED", "reason": "NOISE_PAPER_COMMAND_FAILED"}


def test_main_success_is_json_and_does_not_add_activation_claim(monkeypatch, capsys):
    result = {"status": "STOPPED", "phase": "CLEAN", "actual_trades": False}
    monkeypatch.setattr(cli, "dispatch", lambda value: result)
    assert cli.main(RUN) == 0
    assert json.loads(capsys.readouterr().out) == result
