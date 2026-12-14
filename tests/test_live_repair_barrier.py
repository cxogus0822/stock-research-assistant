"""Strategy exits cannot reuse recovered historical inputs; all broker I/O is fake."""

import copy
from datetime import timedelta
from types import SimpleNamespace

import pytest

import backend.app.live as live_module
from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp
from backend.app.entry_history import evaluate_entry_history
from backend.app.live import LiveEngine, LiveLimits, identity
from backend.app.live_broker import WriteRejected
from backend.app.storage import Store

NOW = timestamp("2026-09-22T14:00:10+00:00")


class FakeBroker:
    def __init__(self):
        self.on_read = lambda: None

    async def get(self, path, params, account):
        assert (path, params, account) == ("sellable-quantity", {"symbol": "SOXL"}, True)
        self.on_read()
        return {"sellableQuantity": "1"}


class FakeExecution:
    def __init__(self, engine):
        self.engine, self.submits, self.attempts = engine, [], []
        self.on_dispatch = lambda: None

    async def submit(self, order):
        self.attempts.append(copy.deepcopy(order))
        self.on_dispatch()
        if not self.engine.write_gate(order, "submit"):
            raise WriteRejected("LIVE_NOT_AUTHORIZED")
        self.submits.append(copy.deepcopy(order))
        return {"orderId": "fixture-sell"}


@pytest.fixture
def rig(monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(live_module, "utcnow", lambda: clock[0])
    config = Settings(_env_file=None, data_source="toss", toss_account_seq="3")
    history = {
        symbol: [
            Bar(symbol, iso(NOW - timedelta(minutes=30 - i, seconds=10)), 50, 50, 50, 50, 1000, "toss_rest")
            for i in range(1, 31)
        ]
        for symbol in config.symbols
    }
    market = {
        "source": "toss",
        "kill_level": 0,
        "ws_status": "CONNECTED",
        "reconciled": True,
        "quotes": {"SOXL": {"bid": 50, "ask": 50.01, "time": iso(NOW), "quote_time": iso(NOW)}},
        "broker_account": {
            "calendar": {
                "today": {
                    "date": "2026-09-22",
                    "regularMarket": {
                        "startTime": "2026-09-22T13:30:00Z",
                        "endTime": "2026-09-22T20:00:00Z",
                    },
                }
            }
        },
        "history_repair_wait_after": history["SOXL"][-1].time,
    }
    market["entry_history"] = evaluate_entry_history(
        history,
        symbols=config.symbols,
        now=NOW,
        stale_seconds=config.stale_seconds,
    )
    db, broker = Store("sqlite:///:memory:"), FakeBroker()
    engine = LiveEngine(config, db, broker, market, history)
    engine.executor = FakeExecution(engine)
    # Seed only an already-owned mock position; this fixture never authenticates or arms a real account.
    engine.s.update(
        armed=True,
        synced=True,
        sync_at=iso(NOW),
        paused=False,
        stop_requested=False,
        session_day="2026-09-22",
        account_verified=True,
        account_hash=identity("3"),
        commission_rate=0.001,
        available_usd=1000,
        limits=LiveLimits(budget_usd=1000, max_order_usd=100, max_daily_loss_usd=10).model_dump(),
        last_signal={"signal": "before-repair"},
    )
    engine.s["orders"] = [
        {
            "id": "fixture-owned",
            "side": "BUY",
            "filled": 1,
            "filled_amount": 50,
            "quantity": 1,
            "status": "FILLED",
            "created": iso(NOW - timedelta(minutes=1)),
            "commission": 0,
            "tax": 0,
        }
    ]
    engine.recompute()
    engine.save()
    generated = []

    def generate_signal(*_):
        generated.append(engine.history["SOXL"][-1].time)
        return SimpleNamespace(signal="SELL", reason=["fixture"], dict=lambda: {"signal": "SELL"})

    monkeypatch.setitem(
        live_module.STRATEGIES, "multifactor", SimpleNamespace(generate_signal=generate_signal)
    )
    yield engine, broker, clock, generated
    db.engine.dispose()


@pytest.mark.parametrize("held", [True, False])
async def test_repaired_current_bar_does_not_generate_or_record_strategy_decision(rig, held):
    engine, _, _, generated = rig
    if not held:
        engine.s["orders"] = []
    await engine.decide()
    assert not generated and not engine.executor.attempts
    assert engine.s["last_signal"] == {"signal": "before-repair"}
    assert engine.s["last_decision"] is None
    assert engine.s["block"] == "HISTORY_REPAIR_WAIT_NEW_BAR"


async def test_persisted_barrier_survives_live_restart_and_explicit_mock_rearming(rig):
    engine, broker, _, generated = rig
    engine.db.save({**engine.market, "heartbeat": iso(NOW)})
    restarted = LiveEngine(engine.c, engine.db, broker, engine.db.load(), engine.history)
    assert not restarted.s["armed"]
    restarted.s.update(armed=True, synced=True, sync_at=iso(NOW), stop_requested=False, account_verified=True)
    restarted.executor = FakeExecution(restarted)
    await restarted.decide()
    assert not generated and not restarted.executor.attempts
    assert restarted.s["last_signal"] == {"signal": "before-repair"}
    assert restarted.s["block"] == "HISTORY_REPAIR_WAIT_NEW_BAR"


async def test_strategy_exit_becomes_eligible_only_on_strictly_later_soxl_bar(rig):
    engine, _, clock, generated = rig
    await engine.decide()
    clock[0] += timedelta(minutes=1)
    for symbol in engine.c.symbols:
        old = engine.history[symbol][-1]
        engine.history[symbol].append(
            Bar(**{**old.dict(), "time": iso(timestamp(old.time) + timedelta(minutes=1))})
        )
    engine.market["quotes"]["SOXL"].update(time=iso(clock[0]), quote_time=iso(clock[0]))
    engine.s["sync_at"] = iso(clock[0])
    await engine.decide()
    assert generated == [engine.history["SOXL"][-1].time]
    assert len(engine.executor.submits) == 1
    assert engine.executor.submits[0]["reason"] == ["STRATEGY_EXIT"]
    assert engine.executor.submits[0]["decision_time"] == generated[0]


@pytest.mark.parametrize(
    "reason", ["STOP_LOSS_ON_CLOSE", "TAKE_PROFIT_ON_CLOSE", "MAX_DAILY_LOSS_EXIT", "SESSION_END_EXIT"]
)
async def test_protective_exits_do_not_require_strategy_history_after_repair(rig, reason):
    engine, _, clock, generated = rig
    price = 49 if reason == "STOP_LOSS_ON_CLOSE" else 51 if reason == "TAKE_PROFIT_ON_CLOSE" else 50
    if reason == "SESSION_END_EXIT":
        clock[0] = timestamp("2026-09-22T19:56:10+00:00")
    old = engine.history["SOXL"][-1]
    bar_time = iso(clock[0] - timedelta(seconds=10))
    engine.history["SOXL"][-1] = Bar("SOXL", bar_time, price, price, price, price, old.volume, old.source)
    engine.market["history_repair_wait_after"] = bar_time
    engine.market["quotes"]["SOXL"].update(
        bid=price, ask=price + 0.01, time=iso(clock[0]), quote_time=iso(clock[0])
    )
    engine.s["sync_at"] = iso(clock[0])
    if reason == "MAX_DAILY_LOSS_EXIT":
        engine.s["day_start_pnl"] = 20
    await engine.decide()
    assert not generated and len(engine.executor.submits) == 1
    assert engine.executor.submits[0]["reason"] == [reason]
    assert engine.s["last_signal"] == {"signal": "before-repair"}


@pytest.mark.parametrize("stage", ["sellable", "dispatch"])
async def test_repair_during_async_wait_rejects_stale_strategy_exit_at_dispatch(rig, stage):
    engine, broker, _, generated = rig
    bar_time = engine.history["SOXL"][-1].time
    engine.market["history_repair_wait_after"] = iso(timestamp(bar_time) - timedelta(minutes=1))

    def repair_arrives():
        engine.market["history_repair_wait_after"] = bar_time

    if stage == "sellable":
        broker.on_read = repair_arrives
    else:
        engine.executor.on_dispatch = repair_arrives
    await engine.decide()
    assert generated == [bar_time]  # Valid when calculated; invalidated before dispatch.
    assert len(engine.executor.attempts) == 1 and not engine.executor.submits
    order = engine.s["orders"][-1]
    assert order["decision_time"] == bar_time and order["status"] == "REJECTED"


async def test_malformed_persisted_barrier_cannot_enable_strategy_evaluation(rig):
    engine, _, _, generated = rig
    engine.market["history_repair_wait_after"] = "invalid"
    await engine.decide()
    assert not generated and not engine.executor.attempts
    assert engine.s["block"] == "HISTORY_REPAIR_WAIT_NEW_BAR"
