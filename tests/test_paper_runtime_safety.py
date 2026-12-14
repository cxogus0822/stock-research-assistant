"""Runtime checks use no credentials, network, running service, or live orders."""

import asyncio
from datetime import timedelta

import pytest

import backend.app.engine as engine_module
from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp
from backend.app.engine import TradingEngine, safe_broker_error_code
from backend.app.storage import Store
from backend.app.toss import BrokerError

T = timestamp("2026-08-03T14:00:00+00:00")


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setattr(engine_module, "TossClient", lambda config: None)
    engine = TradingEngine(Settings(_env_file=None, data_source="toss"), Store("sqlite:///:memory:"))
    engine.s.update(ws_status="CONNECTED", reconciled=True, day="2026-08-03", running=True, paused=False)
    engine.s["broker_account"] = {
        "calendar": {
            "today": {
                "date": "2026-08-03",
                "regularMarket": {
                    "startTime": "2026-08-03T13:30:00+00:00",
                    "endTime": "2026-08-03T20:00:00+00:00",
                },
            }
        }
    }
    engine.history = {
        symbol: [Bar(symbol, iso(T - timedelta(minutes=30 - minute)), 42, 42, 42, 42, 1000, "toss_rest")
                 for minute in range(1, 31)]
        for symbol in engine.c.symbols
    }
    engine.update_entry_history(T)
    return engine


def fresh(engine, now, quote_age=0):
    engine.s["last_tick"] = iso(now)
    qtime = iso(now - timedelta(seconds=quote_age))
    engine.micro.on_quote(
        {
            "timestamp": qtime,
            "bids": [{"price": 41.99, "volume": 1000}],
            "asks": [{"price": 42.01, "volume": 1000}],
        },
        now,
    )
    engine.s["quotes"]["SOXL"] = {
        "price": 42,
        "time": iso(now),
        "bid": 41.99,
        "ask": 42.01,
        "quote_time": qtime,
    }


def position(engine):
    engine.s["cash"] = 9580
    engine.s["position"].update(
        quantity=10, average_price=42, entry_fees=0, entry_time="2026-08-03T13:45:00+00:00", peak_close=42
    )


def tick(engine, now, price=42):
    engine.ws_message(
        {"topic": "trade:us:SOXL", "data": {"price": price, "volume": 10000, "timestamp": iso(now)}}
    )


def test_cold_toss_start_requires_explicit_paper_start(monkeypatch):
    monkeypatch.setattr(engine_module, "TossClient", lambda config: None)
    engine = TradingEngine(Settings(_env_file=None, data_source="toss"), Store("sqlite:///:memory:"))
    assert not engine.s["running"] and engine.s["paused"]
    assert engine.s["last_block"] == "PAPER_START_REQUIRED"
    assert not engine.live.s["armed"]


def test_crash_restart_cancels_unfilled_entry_without_erasing_fills(runtime, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    fresh(runtime, T)
    order = runtime.p.order("BUY", 10, 42, iso(T - timedelta(seconds=1)), ["test"])
    order.update(status="PARTIALLY_FILLED", filled=3)
    runtime.s["position"].update(quantity=3, average_price=42, entry_time=iso(T))
    runtime.s["cash"] = 9874
    runtime.persist()  # Mimic the last snapshot before abrupt power loss (no run() cleanup).

    restored = TradingEngine(runtime.c, runtime.db)
    assert not restored.s["running"] and restored.s["paused"]
    assert restored.s["orders"][0]["status"] == "CANCELLED"
    assert restored.s["orders"][0]["filled"] == 3
    assert restored.s["position"]["quantity"] == 3 and restored.s["cash"] == 9874
    restored.s.update(ws_status="CONNECTED", reconciled=True)
    fresh(restored, T)
    tick(restored, T)
    assert restored.s["position"]["quantity"] == 3 and not restored.s["fills"]

    restored.command({"id": "manual-start", "created": iso(T), "payload": {"action": "start"}})
    assert restored.s["running"] and restored.s["paused"]
    restored.command({"id": "manual-resume", "created": iso(T), "payload": {"action": "resume"}})
    assert not restored.s["paused"]
    assert restored.s["orders"][0]["status"] == "CANCELLED"  # Old order must never be reactivated.


def test_crash_restart_preserves_exit_intent_but_waits_for_start(runtime, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    position(runtime)
    fresh(runtime, T)
    old_exit = runtime.p.order("SELL", 10, 42, iso(T - timedelta(seconds=1)), ["STOP_LOSS_ON_CLOSE"])
    runtime.persist()
    restored = TradingEngine(runtime.c, runtime.db)
    assert restored.s["orders"][0]["id"] == old_exit["id"]
    assert restored.s["orders"][0]["status"] == "CANCELLED"
    assert restored.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_CLOSE"
    restored.s.update(ws_status="CONNECTED", reconciled=True)
    fresh(restored, T)
    tick(restored, T)
    assert restored.s["position"]["quantity"] == 10 and not restored.s["fills"]
    assert len(restored.s["orders"]) == 1
    restored.command({"id": "manual-exit-recovery", "created": iso(T), "payload": {"action": "start"}})
    restored.paper_safety_sweep(T)
    assert len(restored.s["orders"]) == 2
    assert restored.s["orders"][-1]["reason"] == ["STOP_LOSS_ON_CLOSE"]
    monkeypatch.setattr(engine_module, "utcnow", lambda: T + timedelta(seconds=1))
    tick(restored, T + timedelta(seconds=1))
    assert restored.s["position"]["quantity"] == 0


def test_demo_replay_keeps_its_existing_start_behavior():
    engine = TradingEngine(Settings(_env_file=None, data_source="demo"), Store("sqlite:///:memory:"))
    assert engine.s["running"] and not engine.s["paused"]


def test_overnight_gap_is_accepted_but_intraday_jump_is_quarantined(runtime, monkeypatch):
    now = T + timedelta(days=1)
    monkeypatch.setattr(engine_module, "utcnow", lambda: now)
    runtime.s["quotes"]["SOXL"] = {"price": 100, "time": iso(T)}
    tick(runtime, now, 110)
    assert runtime.s["quotes"]["SOXL"]["price"] == 110
    monkeypatch.setattr(engine_module, "utcnow", lambda: now + timedelta(seconds=1))
    tick(runtime, now + timedelta(seconds=1), 130)
    assert runtime.s["last_block"] == "PRICE_JUMP_QUARANTINED"
    assert runtime.s["quotes"]["SOXL"]["price"] == 110


def test_stale_quote_cannot_fill_and_pending_buy_is_cancelled(runtime, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    fresh(runtime, T, quote_age=10)
    order = runtime.p.order("BUY", 10, 42, iso(T - timedelta(seconds=11)), ["test"])
    tick(runtime, T)
    assert order["status"] == "CANCELLED"
    assert runtime.s["position"]["quantity"] == 0


def test_valid_quote_and_subsequent_tick_still_fill(runtime, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    fresh(runtime, T)
    order = runtime.p.order("BUY", 10, 42, iso(T - timedelta(seconds=1)), ["test"])
    tick(runtime, T)
    assert order["status"] == "FILLED"
    assert runtime.s["position"]["quantity"] == 10


def test_new_invalid_book_does_not_reuse_previous_valid_quote(runtime, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    fresh(runtime, T)
    order = runtime.p.order("BUY", 10, 42, iso(T - timedelta(seconds=1)), ["test"])
    runtime.ws_message(
        {
            "topic": "orderbook:us:SOXL",
            "data": {
                "timestamp": iso(T),
                "bids": [{"price": 43, "volume": 1000}],
                "asks": [{"price": 42, "volume": 1000}],
            },
        }
    )
    tick(runtime, T)
    assert not runtime.micro.snapshot(T)["quote_valid"]
    assert order["filled"] == 0
    assert "quote_time" not in runtime.s["quotes"]["SOXL"]


def test_clock_sweep_expires_orders_without_a_trade(runtime):
    order = runtime.p.order("BUY", 10, 42, iso(T), ["test"])
    assert runtime.paper_safety_sweep(T + timedelta(seconds=121))
    assert order["status"] == "CANCELLED"
    assert not runtime.s["fills"]


def test_eod_without_new_bars_queues_exit_but_never_fakes_a_fill(runtime):
    now = timestamp("2026-08-03T19:55:00+00:00")
    position(runtime)
    fresh(runtime, now)
    assert runtime.paper_safety_sweep(now)
    assert runtime.s["orders"][-1]["reason"] == ["SESSION_END_EXIT"]
    assert runtime.s["position"]["quantity"] == 10 and not runtime.s["fills"]
    assert not runtime.paper_safety_sweep(now + timedelta(seconds=1))
    assert len(runtime.s["orders"]) == 1


def test_stale_eod_exit_survives_restart_and_only_fills_on_later_trade(runtime, monkeypatch):
    now = timestamp("2026-08-03T19:55:00+00:00")
    position(runtime)
    assert runtime.paper_safety_sweep(now)
    assert runtime.s["paper_exit_intent"]["reason"] == "SESSION_END_EXIT"
    assert not runtime.s["orders"]
    runtime.db.save(runtime.s)
    restored = TradingEngine(runtime.c, runtime.db)
    assert restored.s["paper_exit_intent"] == runtime.s["paper_exit_intent"]
    assert not restored.s["running"] and restored.s["paused"]
    restored.command(
        {"id": "explicit-restart", "created": iso(engine_module.utcnow()), "payload": {"action": "start"}}
    )
    restored.s.update(ws_status="CONNECTED", reconciled=True)
    fresh(restored, now)
    restored.paper_safety_sweep(now)
    monkeypatch.setattr(engine_module, "utcnow", lambda: now + timedelta(seconds=1))
    tick(restored, now + timedelta(seconds=1))
    assert restored.s["position"]["quantity"] == 0
    restored.paper_safety_sweep(now + timedelta(seconds=1))
    assert restored.s["paper_exit_intent"] is None


def test_expired_partial_exit_retains_remainder(runtime):
    position(runtime)
    order = runtime.p.order("SELL", 10, 42, iso(T), ["STOP_LOSS_ON_CLOSE"])
    order.update(status="PARTIALLY_FILLED", filled=3)
    runtime.s["position"]["quantity"] = 7
    now = T + timedelta(seconds=121)
    runtime.paper_safety_sweep(now)
    assert order["status"] == "CANCELLED"
    assert runtime.s["paper_exit_intent"]["reason"] == "STOP_LOSS_ON_CLOSE"
    fresh(runtime, now)
    runtime.paper_safety_sweep(now)
    assert runtime.s["orders"][-1]["quantity"] == 7
    assert runtime.s["orders"][-1]["side"] == "SELL"


def test_daily_halt_latch_still_requests_exit_after_price_recovery(runtime):
    position(runtime)
    fresh(runtime, T)
    runtime.s["daily_halted"] = True
    runtime.paper_safety_sweep(T)
    assert runtime.s["orders"][-1]["reason"] == ["MAX_DAILY_LOSS_EXIT"]


@pytest.mark.parametrize("condition", ["closed", "kill", "stopped", "stale"])
def test_exit_intent_never_overrides_market_control_or_freshness(runtime, condition):
    position(runtime)
    fresh(runtime, T)
    runtime.s["paper_exit_intent"] = {"reason": "STOP_LOSS_ON_CLOSE", "created": iso(T)}
    now = T
    if condition == "closed":
        now = timestamp("2026-08-03T20:01:00+00:00")
    if condition == "kill":
        runtime.s["kill_level"] = 2
    if condition == "stopped":
        runtime.s["running"] = False
    if condition == "stale":
        runtime.micro.reset()
    runtime.paper_safety_sweep(now)
    assert runtime.s["paper_exit_intent"]
    assert not runtime.s["orders"] and not runtime.s["fills"]


def test_demo_clock_is_not_expired_by_real_wall_clock(monkeypatch):
    e = TradingEngine(Settings(_env_file=None), Store("sqlite:///:memory:"))
    order = e.p.order("BUY", 1, 42, iso(T), ["test"])
    assert not e.paper_safety_sweep(T + timedelta(days=1))
    assert order["status"] == "SUBMITTED"


async def test_worker_failure_stops_entries_sanitizes_error_and_cleans_up(monkeypatch):
    e = TradingEngine(Settings(_env_file=None), Store("sqlite:///:memory:"))
    order = e.p.order("BUY", 1, 42, iso(T), ["test"])
    cleaned = asyncio.Event()

    async def bad_feed():
        await asyncio.sleep(0)
        raise ValueError("sensitive remote response must never appear")

    async def companion():
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(e, "demo", bad_feed)
    monkeypatch.setattr(e.live, "run", companion)
    with pytest.raises(RuntimeError, match="ENGINE_WORKER_FAILED: demo_feed \\(ValueError\\)") as caught:
        await asyncio.wait_for(e.run(), 2)
    assert "sensitive" not in str(caught.value)
    assert cleaned.is_set()
    saved = e.db.load()
    assert saved["worker_status"] == "FAILED"
    assert saved["worker_error"] == {"task": "demo_feed", "cause": "ValueError"}
    assert not saved["running"] and saved["paused"] and not saved["reconciled"]
    assert saved["ws_status"] == "DISCONNECTED"
    assert order["status"] == "CANCELLED"
    assert all("sensitive" not in x["message"] for x in saved["logs"])


async def test_unexpected_normal_worker_exit_is_a_failure(monkeypatch):
    e = TradingEngine(Settings(_env_file=None), Store("sqlite:///:memory:"))

    async def finite_demo():
        await e.queue.put(("status", "REPLAY_COMPLETE"))

    async def unexpected_exit():
        return

    monkeypatch.setattr(e, "demo", finite_demo)
    monkeypatch.setattr(e.live, "run", unexpected_exit)
    with pytest.raises(RuntimeError, match="live_worker \\(UnexpectedWorkerExit\\)"):
        await asyncio.wait_for(e.run(), 2)
    assert e.s["worker_status"] == "FAILED"


async def test_expected_demo_completion_leaves_control_loop_running(monkeypatch):
    e = TradingEngine(Settings(_env_file=None), Store("sqlite:///:memory:"))
    companion_started = asyncio.Event()

    async def finite_demo():
        await e.queue.put(("status", "REPLAY_COMPLETE"))

    async def companion():
        companion_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(e, "demo", finite_demo)
    monkeypatch.setattr(e.live, "run", companion)
    runner = asyncio.create_task(e.run())
    try:
        await asyncio.wait_for(companion_started.wait(), 1)
        await asyncio.sleep(0.01)
        assert not runner.done()
        assert e.s["worker_status"] == "RUNNING"
        assert e.s["worker_error"] is None
        assert e.s["ws_status"] == "REPLAY_COMPLETE"
    finally:
        e.stopping = True
        await asyncio.wait_for(runner, 1)
    assert e.db.load()["worker_status"] == "STOPPED"


async def test_unexpected_worker_cancellation_is_not_treated_as_healthy_demo():
    e = TradingEngine(Settings(_env_file=None), Store("sqlite:///:memory:"))
    task = asyncio.create_task(asyncio.sleep(10), name="demo_feed")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    with pytest.raises(RuntimeError, match="CancelledError"):
        e.check_workers([task])
    assert e.db.load()["worker_status"] == "FAILED"


@pytest.mark.parametrize(
    "code",
    [
        "AUTH_HTTP_403",
        "API_HTTP_429",
        "CREDENTIALS_MISSING",
        "ACCOUNT_SEQ_MISSING",
        "API_TIMEOUT_OR_NETWORK",
        "RATE_LIMIT_EXCEEDED",
        "INVALID_API_ENVELOPE",
        "PAGINATION_STALLED",
        "API_RETRY_EXHAUSTED",
    ],
)
def test_only_reviewed_broker_error_codes_are_visible(code):
    assert safe_broker_error_code(BrokerError(code)) == code


@pytest.mark.parametrize(
    "message",
    [
        "AUTH_HTTP_403 token=private",
        "API_HTTP_429\nhttps://private.example/key",
        "AUTH_HTTP_40",
        "API_HTTP_4290",
        "AUTH_HTTP_４０３",
        "private credentials",
        "SUBSCRIPTION_REJECTED",
        "https://private.example/key",
        "",
    ],
)
def test_broker_error_text_outside_allowlist_is_not_visible(message):
    assert safe_broker_error_code(BrokerError(message)) == "BrokerError"


def test_non_broker_error_never_exposes_its_message_even_if_code_looks_allowed():
    assert safe_broker_error_code(ValueError("AUTH_HTTP_403")) == "ValueError"
    assert safe_broker_error_code(RuntimeError("private credentials")) == "RuntimeError"


async def test_bar_poll_queue_exposes_only_sanitized_failure_reason(runtime, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)

    class Client:
        async def candles(self, symbol):
            raise BrokerError("AUTH_HTTP_403")

    runtime.client = Client()
    task = asyncio.create_task(runtime.toss_bars())
    try:
        assert await asyncio.wait_for(runtime.queue.get(), 1) == ("error", "AUTH_HTTP_403")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
