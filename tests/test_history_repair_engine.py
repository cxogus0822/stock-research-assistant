"""Historical repairs are inputs for future decisions, never a replay of orders."""

import asyncio
import copy
from datetime import timedelta

import pytest

import backend.app.engine as engine_module
from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp
from backend.app.engine import TradingEngine
from backend.app.entry_history import entry_history_block
from backend.app.storage import Store

START = timestamp("2026-08-03T13:30:00+00:00")
NOW = START + timedelta(minutes=50, seconds=2)


def candles(symbol, count=50):
    return [
        Bar(symbol, iso(START + timedelta(minutes=i)), 100, 101, 99, 100, 1000, "toss_rest")
        for i in range(1, count + 1)
    ]


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: NOW)
    monkeypatch.setattr(engine_module, "TossClient", lambda config: None)
    e = TradingEngine(Settings(_env_file=None, data_source="toss"), Store("sqlite:///:memory:"))
    for symbol in e.c.symbols:
        e.history[symbol] = candles(symbol)
    e.s.update(
        ws_status="CONNECTED", reconciled=True, day="2026-08-03", market_time=e.history["SOXL"][-1].time
    )
    e.s["broker_account"] = {
        "calendar": {
            "today": {
                "date": "2026-08-03",
                "regularMarket": {
                    "startTime": iso(START),
                    "endTime": iso(START + timedelta(minutes=390)),
                },
            }
        }
    }
    del e.history["SOXL"][9]
    e.update_entry_history(NOW)
    e.persist()
    return e


def event_for(e, symbol="SOXL", rows=None, now=NOW):
    request = e.history_repair_request(symbol, now)
    assert request
    e._repair_inflight[symbol] = request
    return {
        "request": request,
        "response": {
            "symbol": symbol,
            "before": request["cutoff"],
            "start": request["start"],
            "started_at": iso(now),
            "completed_at": iso(now),
            "bars": rows if rows is not None else candles(symbol),
            "pages": [{"page": 1, "received_at": iso(now), "payload_sha256": "a" * 64}],
            "stop_reason": "START_REACHED",
        },
    }


def protected_state(e):
    keys = (
        "orders",
        "fills",
        "trades",
        "cash",
        "position",
        "day",
        "day_start_equity",
        "market_time",
        "signal",
        "decision",
        "paper_exit_intent",
        "price_validation",
        "equity_curve",
        "last_tick",
        "quotes",
    )
    return copy.deepcopy({key: e.s.get(key) for key in keys})


def records(e, kind):
    return e.db.records(kind)


def test_repair_does_not_replay_old_stop_signal_or_change_portfolio(engine, monkeypatch):
    e = engine
    rows = candles("SOXL")
    rows[9] = Bar(**{**rows[9].dict(), "low": 10})
    e.s["position"].update(quantity=2, average_price=100, entry_time=iso(NOW - timedelta(minutes=40)))
    e.s["paper_exit_intent"] = {"reason": "existing", "created": iso(NOW - timedelta(seconds=1))}
    before = protected_state(e)
    for method in ("on_bar", "execute_pending", "roll_day"):
        if hasattr(e.p, method):
            monkeypatch.setattr(e.p, method, lambda *a, **k: pytest.fail("past decisions replayed"))
    shared = e.history
    event = event_for(e, rows=rows)
    assert e.apply_history_repair(event, NOW)
    assert protected_state(e) == before
    assert e.history is shared and e.live.history is shared
    assert len(e.history["SOXL"]) == 50
    assert e.s["history_repair"]["SOXL"]["inserted_count"] == 1
    assert not e.apply_history_repair(event, NOW)  # Consumed request cannot be replayed.
    assert len(records(e, "history_repairs")) == 1
    restored = e.db.load()
    assert len([b for b in restored["history"] if b["symbol"] == "SOXL"]) == 50
    assert restored["history_repair_wait_after"] == candles("SOXL")[-1].time


def test_insert_and_state_are_atomic_with_database_failure(engine, monkeypatch):
    event = event_for(engine)
    before_state, before_history = copy.deepcopy(engine.s), copy.deepcopy(engine.history)
    before_db = engine.db.load()
    # Inject after the state write has started to prove the transaction rolls back.
    original = engine.db._write_records

    def fail_after_rows(connection, rows, **kwargs):
        original(connection, rows, **kwargs)
        raise RuntimeError("TEST_COMMIT_FAILURE")

    monkeypatch.setattr(engine.db, "_write_records", fail_after_rows)
    with pytest.raises(RuntimeError, match="TEST_COMMIT_FAILURE"):
        engine.apply_history_repair(event, NOW)
    assert engine.s == before_state and engine.history == before_history
    assert engine.db.load() == before_db
    assert not records(engine, "history_repairs") and not records(engine, "bars")


def test_durable_only_conflicting_bar_is_not_overwritten(engine):
    old = Bar(**{**candles("SOXL")[9].dict(), "close": 100.5})
    engine.db.record("bars", "SOXL:" + old.time, old.dict())
    before = copy.deepcopy(engine.history)
    assert engine.apply_history_repair(event_for(engine), NOW)
    assert engine.history == before
    assert engine.s["history_repair"]["SOXL"]["reason"] == "HISTORY_REVISION_CONFLICT"
    assert records(engine, "bars")[0]["close"] == 100.5
    assert not engine.apply_history_repair(event_for(engine), NOW)
    assert len(records(engine, "history_repairs")) == 1


def test_new_observations_arriving_during_request_are_retained(engine):
    event = event_for(engine)
    next_bar = candles("SOXL", 51)[-1]
    engine.history["SOXL"].append(next_bar)
    assert engine.apply_history_repair(event, NOW + timedelta(minutes=1))
    assert len(engine.history["SOXL"]) == 51 and engine.history["SOXL"][-1] == next_bar
    assert engine.s["history_repair_wait_after"] == next_bar.time


@pytest.mark.parametrize(
    "change", ["new_day", "quarantine", "future_receipt", "stale_receipt", "mismatched_range"]
)
def test_changed_or_invalid_response_cannot_change_history(engine, change):
    event = event_for(engine)
    before = copy.deepcopy(engine.history)
    now = NOW
    if change == "new_day":
        now += timedelta(days=1)
    elif change == "quarantine":
        engine.s["price_validation"]["SOXL"] = {"status": "QUARANTINED"}
    elif change == "future_receipt":
        event["response"]["completed_at"] = iso(NOW + timedelta(seconds=1))
    elif change == "stale_receipt":
        now += timedelta(seconds=121)
    else:
        event["response"]["before"] = iso(START + timedelta(minutes=49))
    protected = protected_state(engine)
    assert engine.apply_history_repair(event, now)
    assert engine.history == before and protected_state(engine) == protected
    assert engine.s["history_repair"]["SOXL"]["status"] == "BLOCKED"


def test_completed_repair_waits_for_strictly_new_soxl_minute(engine):
    assert engine.apply_history_repair(event_for(engine), NOW)
    # Rechecking coverage/context in the same minute is not a new decision.
    engine.update_entry_history(NOW)
    assert engine.s["entry_history"]["status"] == "READY"
    assert entry_history_block(engine.s, NOW, 30) == "HISTORY_REPAIR_WAIT_NEW_BAR"
    future = NOW + timedelta(minutes=1)
    for symbol in engine.c.symbols:
        if symbol != "SOXL":
            engine.history[symbol].append(candles(symbol, 51)[-1])
    engine.update_entry_history(future)
    assert entry_history_block(engine.s, future, 30)
    engine.history["SOXL"].append(candles("SOXL", 51)[-1])
    engine.update_entry_history(future)
    assert entry_history_block(engine.s, future, 30) is None


def test_producer_one_request_per_cycle_throttles_before_await_and_never_emits_quote(engine, monkeypatch):
    del engine.history["QQQ"][9]
    calls = []

    class Client:
        async def candle_history(self, symbol, **kwargs):
            assert engine._repair_not_before[symbol] > engine_module.time.monotonic()
            calls.append(symbol)
            raise RuntimeError("PRIVATE_ERROR_MUST_NOT_BE_PERSISTED")

    engine.client = Client()

    async def run():
        assert await engine.queue_history_repair()
        assert len(calls) == 1
        kind, event = await engine.queue.get()
        assert kind == "history_repair" and "PRIVATE_ERROR" not in str(event)
        assert engine.apply_history_repair(event, NOW)
        assert await engine.queue_history_repair()
        assert calls == ["SOXL", "QQQ"]
        assert engine.queue.qsize() == 1
        assert not await engine.queue_history_repair()

    asyncio.run(run())


def test_complete_or_previous_session_history_has_no_repair_request(engine):
    engine.history["SOXL"] = candles("SOXL")
    assert engine.history_repair_request("SOXL", NOW) is None
    assert engine.history_repair_request("SOXL", NOW + timedelta(days=1)) is None


def test_processing_completion_cannot_refresh_old_page_receipt(engine):
    event = event_for(engine)
    event["response"]["pages"][0]["received_at"] = iso(NOW + timedelta(seconds=1))
    event["response"]["completed_at"] = iso(NOW + timedelta(seconds=123))
    before = copy.deepcopy(engine.history)
    assert engine.apply_history_repair(event, NOW + timedelta(seconds=123))
    assert engine.history == before
    assert engine.s["history_repair"]["SOXL"]["reason"] == "INVALID_OR_STALE_RECEIPT"


@pytest.mark.parametrize(
    "pages", [None, [], [{}], [{"page": 1, "received_at": iso(NOW), "payload_sha256": "bad"}]]
)
def test_absent_or_invalid_real_receipts_fail_closed(engine, pages):
    event = event_for(engine)
    event["response"]["pages"] = pages
    before = copy.deepcopy(engine.history)
    assert engine.apply_history_repair(event, NOW)
    assert engine.history == before
    assert engine.s["history_repair"]["SOXL"]["reason"] == "HISTORY_RESPONSE_INVALID"


def test_failed_earlier_symbols_cannot_starve_later_symbols(engine, monkeypatch):
    for symbol in engine.c.symbols:
        if symbol != "SOXL":
            del engine.history[symbol][9]
    elapsed, calls = [0.0], []
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: elapsed[0])

    class Client:
        async def candle_history(self, symbol, **kwargs):
            calls.append(symbol)
            raise RuntimeError("test")

    engine.client = Client()

    async def run():
        for _ in range(len(engine.c.symbols)):
            assert await engine.queue_history_repair()
            _, event = await engine.queue.get()
            engine.apply_history_repair(event, NOW)
            elapsed[0] += 13  # First symbol becomes eligible before the sixth.

    asyncio.run(run())
    assert calls == list(engine.c.symbols)
