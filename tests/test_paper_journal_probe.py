"""Synthetic arrival fixtures only; no broker or actual performance claims."""

import copy
import json
import subprocess
from datetime import timedelta
from types import SimpleNamespace

import pytest

from backend.app.domain import iso, timestamp
from backend.app.paper_journal_probe import (
    ProbeError,
    _run_local,
    _settings,
    probe_protocol,
    run_probes,
)

BASE = timestamp("2026-09-23T14:00:00+00:00")


def stream(events):
    rows = []
    for seq, item in enumerate(events, 1):
        at, kind, payload = item
        rows.append({"seq": seq, "received_at": iso(BASE + timedelta(seconds=at)),
                     "monotonic_seconds": 100 + at, "kind": kind, **payload})
    return rows


def status(at, value="CONNECTED"):
    return at, "status", {"status": value}


def book(at, price=100, *, exchange=None):
    return at, "message", {"message": {"topic": "orderbook:us:SOXL", "data": {
        "timestamp": iso(BASE + timedelta(seconds=at if exchange is None else exchange)),
        "bids": [{"price": price - 0.01, "volume": 1000.0}],
        "asks": [{"price": price + 0.01, "volume": 1000.0}],
    }}}


def trade(at, price=100, volume=1000, *, exchange=None):
    return at, "message", {"message": {"topic": "trade:us:SOXL", "data": {
        "timestamp": iso(BASE + timedelta(seconds=at if exchange is None else exchange)),
        "price": float(price), "volume": float(volume),
    }}}


def seeded(*tail):
    return stream([status(0), book(0.1), trade(0.2), *tail])


def stop_rows(*tail):
    return seeded(book(0.3, 99), trade(0.4, 99), *tail)


def scenarios(rows):
    return _run_local(rows)["scenarios"]


def test_stop_latches_at_trigger_but_only_later_trade_fills():
    rows = stop_rows(trade(0.5, 99))
    original = copy.deepcopy(rows)
    for result in scenarios(rows):
        assert result["seed"]["actual_purchase"] is False
        assert result["seed"]["seq"] == 3
        assert result["seed"]["remaining_cash_usd"] == pytest.approx(639.12)
        assert result["counts"]["triggers"] == result["counts"]["orders"] == result["counts"]["fills"] == 1
        assert result["triggers"][0]["reason"] == "STOP_LOSS_ON_TRADE"
        fill = result["fills"][0]
        assert fill["trigger_seq"] == fill["order_seq"] == 5
        assert fill["seq"] == 6 and fill["preceding_quote_seq"] == 4
        assert fill["trigger_to_fill_arrival_ms"] == pytest.approx(100)
        assert result["end"]["held_quantity"] == 0
        assert all(result["invariants"].values())
    assert rows == original


def test_stop_trigger_end_keeps_unclosed_position_no_invented_fill():
    for result in scenarios(stop_rows()):
        assert result["counts"]["orders"] == 1
        assert result["counts"]["fills"] == 0
        assert result["end"]["held_quantity"] == result["end"]["pending_order_quantity"] == 1


def test_fixed_target_and_trailing_are_fixed_distinct_scenarios_without_winner():
    rows = seeded(book(0.3, 102), trade(0.4, 102), trade(0.5, 102),
                  book(0.6, 101), trade(0.7, 101), trade(0.8, 101))
    report = _run_local(rows)
    fixed, trailing = report["scenarios"]
    assert fixed["triggers"][0]["reason"] == "TAKE_PROFIT_ON_TRADE"
    assert fixed["fills"][0]["seq"] == 6
    assert trailing["triggers"][0]["reason"] == "TRAILING_STOP_ON_TRADE"
    assert trailing["fills"][0]["seq"] == 9
    assert report["execution_verified"] is False
    assert report["strategy_profitability_tested"] is False
    encoded = json.dumps(report)
    assert '"winner"' not in encoded and '"pnl"' not in encoded and '"return_pct"' not in encoded


def test_quiet_slice_is_valid_no_exit_without_threshold_changes():
    for result in scenarios(seeded(trade(0.3, 100.1), trade(0.4, 100.2))):
        assert result["counts"]["orders"] == result["counts"]["triggers"] == 0
        assert result["end"]["held_quantity"] == 1


def test_delayed_trade_cannot_fill_an_order_created_after_exchange_time():
    for result in scenarios(stop_rows(trade(0.6, 99, exchange=0.35), trade(0.7, 99, exchange=0.4),
                                      trade(0.8, 99, exchange=0.41))):
        assert [f["seq"] for f in result["fills"]] == [8]
        assert result["fills"][0]["order_created"] == iso(BASE + timedelta(seconds=0.4))


def test_quote_from_later_exchange_time_cannot_fill_delayed_trade():
    for result in scenarios(stop_rows(book(0.5, 99), trade(0.6, 99, exchange=0.45), trade(0.7, 99))):
        assert [f["seq"] for f in result["fills"]] == [8]
        assert result["fills"][0]["preceding_quote_seq"] == 6


def test_preceding_but_stale_received_quote_cannot_fill():
    rows = stop_rows(book(4, 99, exchange=0.5), trade(4.1, 99, exchange=0.6))
    for result in scenarios(rows):
        assert result["counts"]["fills"] == 0
        assert result["end"]["held_quantity"] == 1


def test_duplicate_frame_not_reused_as_liquidity():
    rows = stop_rows(trade(0.5, 99, exchange=0.4), trade(0.6, 99, exchange=0.41))
    for result in scenarios(rows):
        assert result["counts"]["suppressed_duplicate_frames"] == 1
        assert [f["seq"] for f in result["fills"]] == [7]


def test_distinct_same_timestamp_is_accepted_but_not_same_timestamp_execution():
    rows = stop_rows(trade(0.5, 98.99, exchange=0.4), trade(0.6, 98.99))
    for result in scenarios(rows):
        assert result["counts"]["suppressed_duplicate_frames"] == 0
        assert [f["seq"] for f in result["fills"]] == [7]


@pytest.mark.parametrize("reset_event", [status(0.5, "DISCONNECTED"), status(0.5, "RECONNECTING"),
    (0.5, "rejected", {"code": "INVALID_FRAME"}),
    (0.5, "rejected", {"code": "FUTURE_EXCHANGE_TIME"})])
def test_reset_cancels_exit_but_preserves_intent_and_requires_new_depth(reset_event):
    rows = stop_rows(reset_event, status(0.6), trade(0.7, 99),
                     book(0.8, 99), trade(0.9, 99), trade(1.0, 99))
    for result in scenarios(rows):
        assert result["orders"][0]["status"] == "CANCELLED"
        assert result["counts"]["triggers"] == 1
        assert result["counts"]["orders"] == 2
        assert result["counts"]["fills"] == 1
        # A fresh book can submit using the post-reset trade at .7; only .9 fills.
        assert result["fills"][0]["seq"] == 10
        assert result["fills"][0]["trigger_seq"] == 5
        assert result["fills"][0]["preceding_quote_seq"] == 9


def test_long_arrival_gap_clears_old_book_and_never_adds_timer_fills():
    rows = stop_rows(trade(31, 99), book(31.1, 99), trade(31.2, 99))
    for result in scenarios(rows):
        assert any(r["reason"] == "ARRIVAL_GAP" for r in result["resets"])
        assert result["orders"][0]["status"] == "CANCELLED"
        assert [f["seq"] for f in result["fills"]] == [8]
        assert result["fills"][0]["preceding_quote_seq"] == 7


def test_insufficient_observed_volume_does_not_force_one_share():
    for result in scenarios(stop_rows(trade(0.5, 99, volume=99), trade(0.6, 99, volume=50))):
        assert result["counts"]["fills"] == result["counts"]["partial_fills"] == 0
        assert result["end"]["pending_order_quantity"] == 1


def test_unconfirmed_jump_stays_quarantined_without_rest():
    rows = seeded(book(0.3, 90), trade(0.4, 90), trade(0.5, 90))
    for result in scenarios(rows):
        assert result["end"]["price_quarantined"] is True
        assert result["counts"]["fills"] == result["counts"]["triggers"] == 0


@pytest.mark.parametrize("events", [[], [book(0.1), trade(0.2)], [status(0), trade(0.2)],
    [status(0), book(0.1), trade(0.2, volume=0)],
    [status(0), book(0.5), trade(0.6, exchange=0.4)]])
def test_no_eligible_seed_does_not_invent_purchase(events):
    for result in scenarios(stream(events)):
        assert result["seed"] is None
        assert result["seed_status"] == "NO_ELIGIBLE_SEED"
        assert result["counts"]["orders"] == result["counts"]["fills"] == 0


def test_first_eligible_unaffordable_trade_skips_instead_of_cherry_picking():
    rows = stream([status(0), book(0.1, 740), trade(0.2, 740), book(0.3, 738), trade(0.4, 738)])
    for result in scenarios(rows):
        assert result["seed_status"] == "SKIPPED_UNAFFORDABLE"
        assert result["seed"] is None


@pytest.mark.parametrize("change", ["seq", "clock", "mono", "future", "invalid", "nan"])
def test_invalid_input_is_fail_closed(change):
    rows = seeded()
    if change == "seq":
        rows[1]["seq"] = 7
    elif change == "clock":
        rows[2]["received_at"] = rows[0]["received_at"]
    elif change == "mono":
        rows[2]["monotonic_seconds"] = 0
    elif change == "future":
        rows[2]["message"]["data"]["timestamp"] = iso(BASE + timedelta(seconds=1))
    elif change == "invalid":
        rows[2]["message"]["data"]["price"] = -1
    else:
        rows[2]["message"]["data"]["price"] = float("nan")
    with pytest.raises(ProbeError, match="PROBE_INPUT_INVALID"):
        _run_local(rows)


def test_settings_ignore_environment_and_credentials(monkeypatch):
    monkeypatch.setenv("TOSS_CLIENT_ID", "must-not-be-read")
    monkeypatch.setenv("TOSS_CLIENT_SECRET", "must-not-be-read")
    monkeypatch.setenv("INITIAL_CAPITAL", "987654321")
    monkeypatch.setenv("STOP_LOSS_PCT", "0.4")
    monkeypatch.setenv("DRY_RUN", "false")
    settings = _settings("fixed")
    assert settings.initial_capital == 739.12 and settings.stop_loss_pct == .008
    assert settings.dry_run is True
    assert settings.toss_client_id.get_secret_value() == settings.toss_client_secret.get_secret_value() == ""
    assert settings.toss_account_seq == ""
    assert "must-not-be-read" not in json.dumps(probe_protocol())
    assert scenarios(stop_rows(trade(.5, 99)))[0]["counts"]["fills"] == 1


def test_never_constructs_engine_or_broker_database_and_restores_clocks(monkeypatch):
    import socket
    import sqlite3

    import backend.app.engine as engine
    import backend.app.portfolio as portfolio

    def forbidden(*args, **kwargs):
        pytest.fail("External constructor was reached")

    monkeypatch.setattr(engine.TradingEngine, "__init__", forbidden)
    for cls in (engine.TossClient, engine.TossStream, engine.LiveEngine, engine.Store):
        monkeypatch.setattr(cls, "__init__", forbidden)
    old_engine, old_portfolio = engine.utcnow, portfolio.utcnow
    old_socket, old_sqlite = socket.socket, sqlite3.connect
    _run_local(stop_rows(trade(.5, 99)))
    assert engine.utcnow is old_engine and portfolio.utcnow is old_portfolio
    assert socket.socket is old_socket and sqlite3.connect is old_sqlite


def test_exception_restores_all_global_patches(monkeypatch):
    import socket

    import backend.app.engine as engine
    import backend.app.portfolio as portfolio

    old_engine, old_portfolio, old_socket = engine.utcnow, portfolio.utcnow, socket.socket
    def failure(*args, **kwargs):
        raise RuntimeError("injected")
    monkeypatch.setattr(engine.TradingEngine, "ws_message", failure)
    with pytest.raises(RuntimeError, match="injected"):
        _run_local(seeded())
    assert engine.utcnow is old_engine and portfolio.utcnow is old_portfolio
    assert socket.socket is old_socket


def test_public_api_isolates_process_and_returns_same_finite_report():
    rows = stop_rows(trade(.5, 99))
    assert run_probes(rows) == _run_local(rows)


@pytest.mark.parametrize("failure", ["exit", "timeout", "bad_json", "nonfinite", "wrong_input"])
def test_worker_failure_never_returns_partial_success(monkeypatch, failure):
    def fake(*args, **kwargs):
        assert args[0][1:4] == ["-B", "-m", "backend.app.paper_journal_probe"]
        assert kwargs["timeout"] == 120
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args[0], 120)
        output = {"exit": b"{}", "bad_json": b"{", "nonfinite": b'{"x":NaN}',
                  "wrong_input": b'{"input":{"sha256":"wrong"}}'}[failure]
        return SimpleNamespace(returncode=1 if failure == "exit" else 0, stdout=output)
    monkeypatch.setattr(subprocess, "run", fake)
    with pytest.raises(ProbeError):
        run_probes(seeded())


def test_repeated_connected_marker_is_conservative_reset():
    rows = stop_rows(status(.5), trade(.6, 99), book(.7, 99), trade(.8, 99))
    for result in scenarios(rows):
        assert result["orders"][0]["status"] == "CANCELLED"
        assert [f["seq"] for f in result["fills"]] == [9]
        assert result["fills"][0]["preceding_quote_seq"] == 8


def test_hypothetical_daily_loss_uses_fixed_seed_capital_basis():
    rows = stream([status(0), book(.1, 700), trade(.2, 700),
                   book(.3, 679), trade(.4, 679), trade(.5, 679)])
    for result in scenarios(rows):
        assert result["triggers"][0]["reason"] == "MAX_DAILY_LOSS_EXIT"
        assert result["counts"]["fills"] == 1


@pytest.mark.parametrize("start", ["2026-11-27T18:01:00+00:00", "2026-11-03T14:00:00+00:00",
                                  "2026-09-26T14:00:00+00:00"])
def test_local_calendar_respects_early_close_dst_and_weekend(monkeypatch, start):
    monkeypatch.setattr(__import__(__name__, fromlist=["BASE"]), "BASE", timestamp(start))
    for result in scenarios(seeded()):
        assert result["seed_status"] == "NO_ELIGIBLE_SEED"


def test_expired_flow_pruning_preserves_snapshot_outputs(monkeypatch):
    from backend.app.microstructure import Microstructure

    original_snapshot = Microstructure.snapshot
    reference_prints = {}
    original_trade = Microstructure.on_trade
    def keep_full_history(self, *args):
        accepted = original_trade(self, *args)
        if accepted:
            reference_prints.setdefault(id(self), []).append(copy.deepcopy(self.prints[-1]))
        return accepted
    def compare_snapshot(self, now):
        observed = original_snapshot(self, now)
        pruned = self.prints
        full = reference_prints.get(id(self), [])[-10000:]
        try:
            self.prints = full
            assert original_snapshot(self, now) == observed
        finally:
            self.prints = pruned
        return observed
    monkeypatch.setattr(Microstructure, "on_trade", keep_full_history)
    monkeypatch.setattr(Microstructure, "snapshot", compare_snapshot)
    rows = seeded(*[trade(.3 + i * 20, 100 + (i % 3) * .01) for i in range(10)])
    scenarios(rows)


def test_both_scenarios_reject_any_input_mutation(monkeypatch):
    import backend.app.engine as engine
    original = engine.TradingEngine.ws_message
    def mutate(self, message):
        result = original(self, message)
        message["extra"] = "invalid mutation"
        return result
    monkeypatch.setattr(engine.TradingEngine, "ws_message", mutate)
    with pytest.raises(ProbeError, match="PROBE_INPUT_MUTATED"):
        _run_local(seeded())


def test_cached_snapshots_match_uncached_after_every_mutation_and_reset(monkeypatch):
    import backend.app.engine as engine
    from backend.app.microstructure import Microstructure

    original_message = engine.TradingEngine.ws_message
    original_sweep = engine.TradingEngine.paper_safety_sweep
    def checked_message(self, message):
        result = original_message(self, message)
        assert self.micro.snapshot(engine.utcnow()) == Microstructure.snapshot(self.micro, engine.utcnow())
        return result
    def checked_sweep(self, now=None):
        result = original_sweep(self, now)
        now = now or engine.utcnow()
        assert self.micro.snapshot(now) == Microstructure.snapshot(self.micro, now)
        return result
    monkeypatch.setattr(engine.TradingEngine, "ws_message", checked_message)
    monkeypatch.setattr(engine.TradingEngine, "paper_safety_sweep", checked_sweep)
    rows = seeded(book(.3, 100), book(.3, 99), trade(.4, 99),
                  trade(.5, 99, exchange=.4), book(.6, 99, exchange=.2),
                  (0.7, "rejected", {"code": "INVALID_ORDERBOOK"}),
                  status(.8, "DISCONNECTED"), status(.9), book(1, 99), trade(1.1, 99),
                  trade(1.2, 99), trade(35, 99), book(35.1, 99))
    scenarios(rows)
