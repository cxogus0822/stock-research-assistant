"""Connection-probe boundaries with fake time, credentials, worker and sockets."""

import asyncio
import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from backend.app.config import Settings
from backend.app.domain import iso, timestamp
from scripts import paper_session as probe

T = timestamp("2026-10-26T14:00:00+00:00")


@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity", "1e999", "bad"])
def test_invalid_reference_fx_cannot_initialize_capital(value):
    with pytest.raises(probe.ProbeError):
        probe.reference_capital(value)


def test_capital_is_explicit_and_ambient_risk_settings_do_not_override_it(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "ROOT", tmp_path)
    (tmp_path / ".env").write_text(
        "TOSS_CLIENT_ID=fake-client\nTOSS_CLIENT_SECRET=fake-secret\n"
        "TOSS_ACCOUNT_SEQ=fake-account\nINITIAL_CAPITAL=10000\nMAX_POSITION_PCT=1\nDRY_RUN=false\n")
    monkeypatch.setenv("INITIAL_CAPITAL", "500000")
    monkeypatch.setenv("MAX_RISK_PER_TRADE", "0.1")
    fx, usd = probe.reference_capital("1352.95")
    assert fx == Decimal("1352.95") and usd == Decimal("739.12")
    config = probe.build_settings(tmp_path / "isolated.db", usd)
    assert config.initial_capital == 739.12 and config.dry_run and config.data_source == "toss"
    assert config.max_position_pct == .2 and config.max_risk_per_trade == .005
    public = json.dumps(config.public())
    assert "fake-secret" not in public and "fake-account" not in public


def argv(monkeypatch, minutes="2"):
    monkeypatch.setattr("sys.argv", ["paper_session", "--reference-fx", "1352.95",
                        "--fx-as-of", iso(T), "--fx-source", "test assumption", "--minutes", minutes])


def test_busy_token_owner_is_rejected_before_credentials_or_files(tmp_path, monkeypatch, capsys):
    closed = []

    def busy(*args):
        raise OSError("sensitive underlying message")

    lock = SimpleNamespace(bind=busy, setsockopt=lambda *a: None, close=lambda: closed.append(True))
    monkeypatch.setattr(probe.socket, "socket", lambda: lock)
    monkeypatch.setattr(probe, "build_settings", lambda *a: pytest.fail("Credentials must not be read"))
    monkeypatch.setattr(probe, "PROBES", tmp_path / "probes")
    argv(monkeypatch)
    assert probe.main() == 2 and closed == [True]
    assert json.loads(capsys.readouterr().out) == {"status": "REJECTED", "reason": "TOKEN_OWNER_BUSY"}
    assert not (tmp_path / "probes").exists()


@pytest.mark.parametrize("mode", ["deadline", "signal", "worker_failure", "unpaused"])
async def test_probe_records_only_health_and_cleans_up(mode, tmp_path, monkeypatch):
    elapsed, closed, disposed = [0.], [], []
    stopped = {"reason": None}
    real_sleep = asyncio.sleep
    monkeypatch.setattr(probe, "now", lambda: T + timedelta(seconds=elapsed[0]))
    monkeypatch.setattr(probe, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))

    async def sleep(seconds):
        elapsed[0] += seconds
        if mode == "signal":
            stopped["reason"] = "SIGNAL_SIGTERM"
        await real_sleep(0)

    monkeypatch.setattr(probe.asyncio, "sleep", sleep)
    monkeypatch.setattr(probe, "Store", lambda url: SimpleNamespace(
        load=lambda: None, engine=SimpleNamespace(dispose=lambda: disposed.append(True))))

    class Worker:
        def __init__(self, config, store, *, paper_only):
            assert paper_only is True
            self.stopping = False
            self.s = dict(heartbeat=iso(T), worker_status="STARTING", ws_status="DISCONNECTED",
                          reconciled=False, running=mode == "unpaused", paused=mode != "unpaused", quotes={})
            self.live = SimpleNamespace(s={"armed": False})

            async def close():
                closed.append(True)
                self.client.http.is_closed = True

            self.client = SimpleNamespace(http=SimpleNamespace(is_closed=False), close=close)

        async def run(self):
            if mode == "worker_failure":
                raise RuntimeError("secret broker response")
            self.s.update(worker_status="RUNNING", ws_status="CONNECTED", reconciled=True)
            while not self.stopping:
                await real_sleep(0)

    monkeypatch.setattr(probe, "TradingEngine", Worker)
    result = await probe.run_probe(Settings.model_construct(), tmp_path, T + timedelta(seconds=3), 3, stopped)
    assert closed == [True] and disposed == [True]
    assert result["paper_execution_sessions_verified"] == result["market_sessions_verified"] == 0
    assert result["performance_claim"] is False and result["capital_reinitialized"] is True
    raw = (tmp_path / "result.json").read_text()
    assert "secret broker response" not in raw and result["live_armed_observed"] is False
    if mode == "deadline":
        assert result["status"] == "COMPLETED" and result["connected_reconciled_samples"] > 0
    elif mode == "signal":
        assert result["status"] == "STOPPED" and result["reason"] == "SIGNAL_SIGTERM"
    else:
        assert result["status"] == "FAILED"


def test_main_restores_handlers_and_seals_only_its_new_private_run(tmp_path, monkeypatch, capsys):
    closed, restored, handlers = [], [], {}
    lock = SimpleNamespace(bind=lambda *a: None, setsockopt=lambda *a: None, close=lambda: closed.append(True))
    monkeypatch.setattr(probe.socket, "socket", lambda: lock)

    def install(signum, handler):
        if signum in handlers:
            restored.append(signum)
        previous = handlers.get(signum, probe.signal.SIG_DFL)
        handlers[signum] = handler
        return previous

    monkeypatch.setattr(probe.signal, "signal", install)
    monkeypatch.setattr(probe, "PROBES", tmp_path / "probes")
    monkeypatch.setattr(probe, "build_settings", lambda db, usd: Settings.model_construct(initial_capital=float(usd)))
    monkeypatch.setattr(probe, "preserve_code", lambda directory: {})

    async def run(config, directory, *args):
        result = dict(status="COMPLETED", reason="PROBE_DEADLINE", sample_count=0, connected_reconciled_samples=0)
        probe.write_new(directory / "result.json", result)
        (directory / "observations.jsonl").write_text("")
        return result

    monkeypatch.setattr(probe, "run_probe", run)
    # Avoid creating an event-loop socket under the deliberately fake socket factory.
    def run_coroutine(coroutine):
        try:
            coroutine.send(None)
        except StopIteration as done:
            return done.value
        raise AssertionError("Fake run must not perform asynchronous work")

    monkeypatch.setattr(probe.asyncio, "run", run_coroutine)
    argv(monkeypatch)
    assert probe.main() == 0
    result = json.loads(capsys.readouterr().out)
    run = tmp_path / "probes" / result["run"]
    assert run.stat().st_mode & 0o777 == 0o700
    assert closed == [True] and len(restored) == 2
    seal = json.loads((run / "seal.json").read_bytes())
    for name, expected in seal["sha256"].items():
        assert probe.hashlib.sha256((run / name).read_bytes()).hexdigest() == expected
