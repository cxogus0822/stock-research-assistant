"""Persistent PAPER identity and restart accounting, using only isolated SQLite."""

from copy import deepcopy

import httpx
import pytest
from sqlalchemy import text

import backend.app.engine as engine_module
from backend.app.config import Settings
from backend.app.domain import Bar, timestamp
from backend.app.engine import TradingEngine
from backend.app.paper_broker_transport import PaperOnlyLive
from backend.app.paper_price_risk import observe_paper_trade
from backend.app.storage import Store


def config():
    return Settings.model_construct(data_source="toss", initial_capital=739.12)


def forbidden_client(*args, **kwargs):
    pytest.fail("Invalid ledger must be rejected before creating a broker client")


@pytest.mark.parametrize("kind", ["live_orders", "broker_intents", "live_reviews"])
def test_any_live_record_rejects_paper_profile_before_client(kind, monkeypatch):
    db = Store("sqlite:///:memory:")
    try:
        db.record(kind, "old", {"status": "CANCELLED"})
        monkeypatch.setattr(engine_module, "TossClient", forbidden_client)
        with pytest.raises(ValueError, match="PAPER_ONLY_REQUIRES_SEPARATE_LEDGER"):
            TradingEngine(config(), db, paper_only=True, paper_profile_id="one-million")
        assert db.records("live_state") == [] and db.load() is None
    finally:
        db.engine.dispose()


@pytest.mark.parametrize("mutation", [
    {"armed": True}, {"available": True}, {"paused": False}, {"schema_version": True},
    {"paper_profile_id": "another"}, {"phase": "DISARMED"}, {"orders": [{}]},
    {"heartbeat": "2026-10-26T00:00:00"}, {"heartbeat": None}, {"unexpected": "field"},
])
def test_profile_marker_cannot_adopt_an_ambiguous_live_state(mutation):
    db = Store("sqlite:///:memory:")
    try:
        marker = PaperOnlyLive(db, profile_id="one-million").s
        marker.update(mutation)
        db.record("live_state", "main", marker)
        with pytest.raises(ValueError, match="PAPER_ONLY_REQUIRES_SEPARATE_LEDGER"):
            PaperOnlyLive(db, profile_id="one-million")
        assert db.records("live_state") == [marker]
    finally:
        db.engine.dispose()


def test_probe_marker_stays_single_use_and_profile_marker_cannot_be_used_by_probe():
    for profile_id in (None, "one-million"):
        db = Store("sqlite:///:memory:")
        try:
            PaperOnlyLive(db, profile_id=profile_id)
            with pytest.raises(ValueError, match="PAPER_ONLY_REQUIRES_SEPARATE_LEDGER"):
                PaperOnlyLive(db)
        finally:
            db.engine.dispose()


@pytest.mark.parametrize("profile_id", ["../escape", "", True, "a" * 65])
def test_invalid_profile_id_has_no_marker_or_client_side_effect(profile_id, monkeypatch):
    db = Store("sqlite:///:memory:")
    try:
        monkeypatch.setattr(engine_module, "TossClient", forbidden_client)
        with pytest.raises(ValueError, match="PAPER_PROFILE_ID_INVALID"):
            TradingEngine(config(), db, paper_only=True, paper_profile_id=profile_id)
        assert db.records("live_state") == []
    finally:
        db.engine.dispose()


async def test_restart_retains_partial_fill_cash_and_exit_intent_without_network(tmp_path):
    url = "sqlite:///" + str(tmp_path / "persistent-paper.db")
    sent = []

    def transport():
        return httpx.MockTransport(lambda request: sent.append(request))

    db = Store(url)
    e = TradingEngine(config(), db, paper_only=True, paper_profile_id="one-million",
                      broker_transport=transport())
    try:
        e.s.update(running=True, paused=False)
        e.s["broker_account"] = {"calendar": {"today": {
            "date": "2026-10-26", "regularMarket": {
                "startTime": "2026-10-26T13:30:00+00:00", "endTime": "2026-10-26T20:00:00+00:00",
            },
        }}}
        order = e.p.order("BUY", 3, 49.2, "2026-10-26T14:00:00+00:00", ["fixture"], mode="MARKET")
        e.p.execute_pending(Bar("SOXL", "2026-10-26T14:00:01+00:00",
                               49.2, 49.2, 49.2, 49.2, 100, "toss_tick"), bid=49.19, ask=49.2)
        assert order["status"] == "PARTIALLY_FILLED" and order["filled"] == 1
        t = timestamp("2026-10-26T14:00:02+00:00")
        observe_paper_trade(e.p, price=48, volume=100, event_time=t, received_at=t)
        assert e.s["paper_exit_intent"] is not None
        e.s["kill_level"] = 2
        e.persist()
        expected = deepcopy({k: e.s[k] for k in (
            "cash", "initial_capital", "position", "fills", "fees", "paper_exit_intent", "kill_level")})
    finally:
        await e.client.close()
        db.engine.dispose()

    # Reopen the same physical file twice, rather than handing the constructor
    # a shared Python dict or creating a fresh ledger for each boot.
    for _ in range(2):
        db = Store(url)
        e = TradingEngine(config(), db, paper_only=True, paper_profile_id="one-million",
                          broker_transport=transport())
        try:
            assert {k: e.s[k] for k in expected} == expected
            assert e.s["paper_profile_id"] == "one-million"
            assert e.s["running"] is False and e.s["paused"] is True
            assert e.s["reconciled"] is False
            assert e.s["orders"][0]["filled"] == 1
            assert e.s["orders"][0]["status"] == "CANCELLED"
            assert e.live.s["armed"] is False and not hasattr(e.live, "executor")
            e.persist()
            assert len(db.records("fills")) == 1
        finally:
            await e.client.close()
            db.engine.dispose()
    assert sent == []


@pytest.mark.parametrize("paper_only,profile_id", [(False, None), (True, None), (True, "other")])
async def test_saved_profile_cannot_be_loaded_under_a_different_identity(paper_only, profile_id, monkeypatch):
    db = Store("sqlite:///:memory:")
    e = TradingEngine(config(), db, paper_only=True, paper_profile_id="one-million",
                      broker_transport=httpx.MockTransport(lambda r: pytest.fail("No HTTP")))
    try:
        e.persist()
        before = db.load()
        monkeypatch.setattr(engine_module, "TossClient", forbidden_client)
        with pytest.raises(ValueError, match="PAPER_PROFILE_LEDGER_MISMATCH"):
            TradingEngine(config(), db, paper_only=paper_only, paper_profile_id=profile_id)
        assert db.load() == before
    finally:
        await e.client.close()
        db.engine.dispose()


async def test_missing_snapshot_does_not_reset_an_existing_ledger(monkeypatch):
    db = Store("sqlite:///:memory:")
    e = TradingEngine(config(), db, paper_only=True, paper_profile_id="one-million",
                      broker_transport=httpx.MockTransport(lambda r: pytest.fail("No HTTP")))
    try:
        e.persist()  # Includes the durable position, even before the first trade.
        with db.engine.begin() as c:
            c.execute(text("DELETE FROM state"))
        monkeypatch.setattr(engine_module, "TossClient", forbidden_client)
        with pytest.raises(ValueError, match="PAPER_PROFILE_STATE_MISSING"):
            TradingEngine(config(), db, paper_only=True, paper_profile_id="one-million")
        assert db.load() is None
    finally:
        await e.client.close()
        db.engine.dispose()


def test_profile_id_is_not_a_live_engine_option(monkeypatch):
    monkeypatch.setattr(engine_module, "TossClient", forbidden_client)
    with pytest.raises(ValueError, match="PAPER_PROFILE_REQUIRES_PAPER_ONLY"):
        TradingEngine(config(), None, paper_profile_id="one-million")


@pytest.mark.parametrize("payload", [
    {"action": "strategy", "strategy": "directional"},
    {"action": "execution_mode", "execution_mode": "MARKET"},
    {"action": "toggle_strategy", "strategy": "directional"},
])
async def test_profile_rejects_policy_changes_but_preserves_pause_and_kill(payload):
    db = Store("sqlite:///:memory:")
    e = TradingEngine(config(), db, paper_only=True, paper_profile_id="one-million",
                      broker_transport=httpx.MockTransport(lambda r: pytest.fail("No HTTP")))
    try:
        before = deepcopy({key: e.s[key] for key in (
            "strategy", "execution_mode", "enabled_strategies", "cash", "initial_capital")})
        db.enqueue("policy-change", payload)
        e.command(db.pending()[0])
        assert db.command("policy-change")["status"] == "FAILED"
        assert db.command("policy-change")["result"] == "PAPER_PROFILE_POLICY_FROZEN"
        assert {key: e.s[key] for key in before} == before
        for action in ("pause", "kill"):
            db.enqueue(action, {"action": action})
            e.command(db.pending()[0])
            assert db.command(action)["status"] == "APPLIED"
        assert e.s["paused"] is True and e.s["kill_level"] == 2
        assert e.live.s["armed"] is False
    finally:
        await e.client.close()
        db.engine.dispose()
