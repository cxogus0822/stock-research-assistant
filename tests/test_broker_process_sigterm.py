"""CLI SIGTERM ownership with fake handlers; no OS signals, broker or messaging."""
import asyncio
from types import SimpleNamespace

import pytest

from backend.app import broker_process as process
from scripts import morning_briefing, us_briefing
from tests.test_shared_broker_process import scheduler_setup


class Signals:
    SIGTERM = 15

    def __init__(self):
        self.original = lambda *_: None
        self.current = self.original
        self.calls = []

    def getsignal(self, signum):
        assert signum == self.SIGTERM
        return self.current

    def signal(self, signum, handler):
        assert signum == self.SIGTERM
        old, self.current = self.current, handler
        self.calls.append(handler)
        return old

    def terminate(self):
        self.current(self.SIGTERM, None)


@pytest.fixture
def signals(monkeypatch):
    value = Signals()
    monkeypatch.setattr(process, "signal", value)
    return value


def test_normal_result_and_existing_handler_restoration(signals):
    async def operation():
        assert signals.current is not signals.original
        return 42
    assert process.run_cli(operation) == 42
    assert signals.current is signals.original and len(signals.calls) == 2


def test_operation_error_preserved_and_handler_restored(signals):
    error = ValueError("private error content")
    async def operation():
        raise error
    with pytest.raises(ValueError) as caught:
        process.run_cli(operation)
    assert caught.value is error and signals.current is signals.original


def test_does_not_replace_new_handler_owned_elsewhere(signals):
    def replacement(*_):
        pass
    async def operation():
        signals.signal(signals.SIGTERM, replacement)
    process.run_cli(operation)
    assert signals.current is replacement
    assert len(signals.calls) == 2


def test_setup_failure_never_constructs_operation(signals, monkeypatch):
    def fail(*_):
        raise OSError("private setup detail")
    monkeypatch.setattr(signals, "signal", fail)
    with pytest.raises(OSError):
        process.run_cli(lambda: pytest.fail("Operation created before signal setup"))
    assert signals.current is signals.original


def test_term_before_loop_start_never_constructs_operation(signals, monkeypatch):
    install = signals.signal
    def early(signum, handler):
        previous = install(signum, handler)
        if handler is not signals.original:
            handler(signum, None)
        return previous
    monkeypatch.setattr(signals, "signal", early)
    with pytest.raises(process.BrokerProcessTerminated):
        process.run_cli(lambda: pytest.fail("Terminated before starting operation"))
    assert signals.current is signals.original


async def test_cannot_borrow_or_mutate_an_existing_running_loop(signals):
    with pytest.raises(RuntimeError, match="BROKER_PROCESS_RUNNING_LOOP"):
        process.run_cli(lambda: pytest.fail("Cannot nest asyncio.run"))
    assert signals.calls == []


def test_unrelated_task_cancellation_not_relabelled_as_sigterm(signals):
    async def operation():
        raise asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        process.run_cli(operation)
    assert signals.current is signals.original


def test_term_is_failure_even_when_operation_swallows_cancel(signals):
    async def operation():
        signals.terminate()
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            return "must not be reported as successful"
    with pytest.raises(process.BrokerProcessTerminated):
        process.run_cli(operation)


def test_repeated_sigterm_waits_for_session_then_owner_cleanup(signals, monkeypatch, tmp_path):
    events = []
    config = SimpleNamespace(dry_run=True, data_source="toss")
    class Owner:
        def __init__(self, root, config, *, guardian):
            assert guardian is True
        async def __aenter__(self):
            events.append("owner_enter")
            return self
        async def close(self):
            events.append("owner_closing")
            signals.terminate()
            await asyncio.sleep(0)
            signals.terminate()
            await asyncio.sleep(0)
            events.append("owner_closed")
    monkeypatch.setattr(process, "BrokerRuntime", Owner)
    async def operation():
        async with process.broker_process_scope(shared_broker_root=tmp_path, config=config):
            events.append("session_enter")
            try:
                signals.terminate()
                signals.terminate()
                await asyncio.Event().wait()
            finally:
                events.append("session_closing")
                signals.terminate()
                await asyncio.sleep(0)
                signals.terminate()
                await asyncio.sleep(0)
                assert asyncio.current_task().cancelling() == 1
                events.append("session_closed")
    with pytest.raises(process.BrokerProcessTerminated):
        process.run_cli(operation)
    assert events == ["owner_enter", "session_enter", "session_closing", "session_closed",
                      "owner_closing", "owner_closed"]
    assert signals.current is signals.original


def test_handler_survives_runner_async_generator_shutdown(signals):
    events, retained = [], []
    async def generator():
        try:
            yield 1
        finally:
            assert signals.current is not signals.original
            signals.terminate()
            await asyncio.sleep(0)
            signals.terminate()
            await asyncio.sleep(0)
            events.append("generator_closed")
    async def operation():
        value = generator()
        retained.append(value)
        assert await anext(value) == 1
    with pytest.raises(process.BrokerProcessTerminated):
        process.run_cli(operation)
    assert events == ["generator_closed"]
    assert signals.current is signals.original


def test_cleanup_error_is_not_hidden_by_termination(signals):
    async def operation():
        try:
            signals.terminate()
            await asyncio.Event().wait()
        finally:
            raise OSError("private cleanup detail")
    with pytest.raises(OSError, match="private cleanup detail"):
        process.run_cli(operation)
    assert signals.current is signals.original


@pytest.mark.parametrize("module", [morning_briefing, us_briefing])
def test_real_preparation_main_drains_runtime_before_fixed_error(
        signals, monkeypatch, tmp_path, capsys, module):
    scheduler_setup(tmp_path, monkeypatch, module)
    events = []
    config = SimpleNamespace(dry_run=True, data_source="toss")
    monkeypatch.setattr(process, "Settings", lambda: config)
    class Owner:
        def __init__(self, root, config, *, guardian):
            assert guardian is True
        async def __aenter__(self):
            events.append("owner_enter")
            return self
        async def close(self):
            events.append("owner_closing")
            signals.terminate()
            await asyncio.sleep(0)
            events.append("owner_closed")
    monkeypatch.setattr(process, "BrokerRuntime", Owner)
    async def prepare(*_, **kwargs):
        assert isinstance(kwargs["runtime"], Owner)
        events.append("prepare")
        try:
            signals.terminate()
            await asyncio.Event().wait()
        finally:
            signals.terminate()
            await asyncio.sleep(0)
            events.append("preparation_cleaned")
    monkeypatch.setattr(module, "timed_prepare" if module is morning_briefing else "prepare_us", prepare)
    monkeypatch.setattr(module.logging, "disable", lambda *_: None)
    monkeypatch.setattr("sys.argv", ["entrypoint", "prepare", "--shared-broker-root", str(tmp_path / "shared")])
    assert module.main() == 1
    assert events == ["owner_enter", "prepare", "preparation_cleaned", "owner_closing", "owner_closed"]
    assert signals.current is signals.original
    expected = ("MORNING_PREPARE_FAILED (BrokerProcessTerminated)" if module is morning_briefing
                else "US_BRIEFING_FAILED (BrokerProcessTerminated)")
    assert capsys.readouterr().out.strip() == expected


@pytest.mark.parametrize("module", [morning_briefing, us_briefing])
def test_help_and_invalid_parser_do_not_install_handler(signals, monkeypatch, capsys, module):
    monkeypatch.setattr("sys.argv", ["entrypoint", "--help"])
    with pytest.raises(SystemExit) as caught:
        module.main()
    assert caught.value.code == 0 and "--shared-broker-root" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["entrypoint", "invalid-action"])
    with pytest.raises(SystemExit) as caught:
        module.main()
    assert caught.value.code == 2
    assert signals.calls == []
