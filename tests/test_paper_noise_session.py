"""Noise PAPER session durability using real SQLite and synthetic raw archives."""
import shutil
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text

from backend.app import noise_actions_archive
from backend.app import paper_noise_session as session_module
from backend.app.config import Settings
from backend.app.domain import timestamp
from backend.app.market import calendar
from backend.app.portfolio import PaperPortfolio
from backend.app.storage import Store
from tests import test_paper_noise_inputs as source_fixtures
from tests.test_noise_target_actions import issuer_capture
from tests.test_noise_target_actions_merge import DAY, nyse, yahoo
from tests.test_noise_toss_parser import candle
from tests.test_paper_noise_inputs import publish_minutes

source_case = source_fixtures.source_case
_PREFIX_CACHE = {}


def configuration(**changes):
    values = {name: field.get_default(call_default_factory=True)
              for name, field in Settings.model_fields.items()}
    values.update(data_source="toss", dry_run=True, initial_capital=10000.,
                  participation_rate=.01, paper_execution_mode="MARKET",
                  max_trades_per_day=2, max_order_age_seconds=3600)
    values.update(changes)
    return Settings(_env_file=None, **values)


def session_options(source, *, root=None, as_of=None):
    root = root or source["root"]
    return dict(inputs_base=root / "inputs", inputs_id=source["bundle_id"],
                history_base=root / "history", actions_base=root / "actions",
                as_of=as_of or source["options"]["as_of"])


def make_session(source, tmp_path, *, initialize=True, root=None):
    config = configuration()
    p = PaperPortfolio(config, observe_directional=False)
    p.s.update(strategy="noise_area", enabled_strategies=["noise_area"],
               ws_status="CONNECTED", reconciled=True)
    store = Store("sqlite:///" + str(tmp_path / "paper.db"))
    store.save(p.s, [("positions", "SOXL", p.s["position"])])
    options = session_options(source, root=root)
    session = session_module.NoisePaperSession(p, store, initialize=initialize, **options)
    return SimpleNamespace(p=p, store=store, session=session, config=config,
                           source=source, root=root or source["root"], options=options)


def prefix_archive(case, *, minutes=30, revised=False, missing_minute=False, received=None):
    opening = calendar().session_open(DAY).to_pydatetime()
    received = received or max(case.options["as_of"] + timedelta(seconds=1),
                               opening + timedelta(minutes=minutes, seconds=2))
    rows = [candle(opening + timedelta(minutes=index), openPrice="100" if index == 1 else "105",
                   highPrice="106", lowPrice="99", closePrice="105")
            for index in range(minutes, 0, -1)]
    if revised:
        rows[-2]["volume"] = "1001"
    if missing_minute:
        rows.pop(8)
    key = (minutes, revised, missing_minute, received)
    if key not in _PREFIX_CACHE or not (case.root / "history" / _PREFIX_CACHE[key].archive_id).is_dir():
        saved, _ = publish_minutes(case.root / "history", rows, received=received, as_of=received)
        _PREFIX_CACHE[key] = saved
    return _PREFIX_CACHE[key], received


def submit(case):
    archived, at = prefix_archive(case)
    assert case.session.on_prefix(archived.archive_id, received_at=at, entry_ready=True)
    assert len(case.p.s["orders"]) == 1
    assert case.p.s["orders"][0]["side"] == "BUY"
    return archived, at


def trade(case, at, *, price=105., volume=200., **changes):
    args = dict(price=price, volume=volume, event_time=at, received_at=at,
                bid=price - .01, ask=price + .01, quote_time=at,
                connected=True, entry_ready=True)
    args.update(changes)
    return case.session.on_trade(**args)


def reopen(case, *, as_of):
    p = PaperPortfolio(case.config, case.store.load(), observe_directional=False)
    options = {**case.options, "as_of": as_of}
    session = session_module.NoisePaperSession(p, case.store, **options)
    return SimpleNamespace(**{**vars(case), "p": p, "session": session, "options": options})


def snapshot(store):
    with store.engine.connect() as connection:
        return {table: connection.execute(text("SELECT * FROM " + table + " ORDER BY 1,2")).all()
                for table in ("state", "records", "order_record_history")}


def spy_save(monkeypatch, store):
    calls = []
    original = store.save
    def checked(state, records=(), command=None, **kwargs):
        calls.append((deepcopy(state), deepcopy(records), kwargs))
        return original(state, records, command, **kwargs)
    monkeypatch.setattr(store, "save", checked)
    return calls


def fresh_actions(case, at):
    values = dict(day=DAY, as_of=at + timedelta(seconds=1),
                  nyse_pages=nyse([], DAY, at), yahoo_capture=yahoo(DAY, received=at),
                  issuer_capture=issuer_capture(received=at))
    return noise_actions_archive.publish_actions(case.root / "actions", **values), values["as_of"]


def test_default_constructor_never_initializes_or_changes_funded_account(source_case, tmp_path):
    config = configuration()
    p = PaperPortfolio(config, observe_directional=False)
    p.s.update(strategy="noise_area", enabled_strategies=["noise_area"])
    p.s["cash"] = 1234.56
    store = Store("sqlite:///" + str(tmp_path / "funded.db"))
    try:
        store.save(p.s, [("positions", "SOXL", p.s["position"])])
        old = snapshot(store)
        memory = deepcopy(p.s)
        with pytest.raises(ValueError):
            session_module.NoisePaperSession(p, store, **session_options(source_case))
        assert p.s == memory and snapshot(store) == old
        assert store.load()["cash"] == 1234.56
    finally:
        store.engine.dispose()


def test_explicit_initialization_preserves_capital_and_saves_binding_and_gate_atomically(source_case, tmp_path, monkeypatch):
    config = configuration(initial_capital=739.12)
    p = PaperPortfolio(config, observe_directional=False)
    p.s.update(strategy="noise_area", enabled_strategies=["noise_area"])
    store = Store("sqlite:///" + str(tmp_path / "initial.db"))
    try:
        store.save(p.s, [("positions", "SOXL", p.s["position"])])
        calls = spy_save(monkeypatch, store)
        session = session_module.NoisePaperSession(p, store, initialize=True, **session_options(source_case))
        assert len(calls) == 1 and calls[0][2] == {"strict_bars": True}
        assert p.s["cash"] == p.s["initial_capital"] == 739.12
        assert p.s["orders"] == p.s["fills"] == p.s["trades"] == []
        assert store.load()["noise_runtime"] == p.s["noise_runtime"]
        assert store.records("noise_action_observations") == session.gate.records()
        assert len(store.records("noise_input_bindings")) == 1
        assert store.records("positions") == [p.s["position"]]
    finally:
        store.engine.dispose()


def test_prefix_buy_and_fill_commit_with_gate_prefix_position_and_audit_in_one_save(source_case, tmp_path, monkeypatch):
    case = make_session(source_case, tmp_path)
    try:
        calls = spy_save(monkeypatch, case.store)
        _, at = submit(case)
        assert len(calls) == 1 and calls[-1][2] == {"strict_bars": True}
        assert case.p.s["orders"][0]["noise_initial_stop"] == pytest.approx(104.04)
        assert len(case.store.records("noise_prefix_observations")) == 1
        assert len(case.store.records("bars")) == 30
        assert case.store.load() == case.p.s
        assert trade(case, at + timedelta(seconds=1))
        assert len(calls) == 2 and calls[-1][2] == {"strict_bars": True}
        assert case.p.s["position"]["quantity"] == 2
        assert case.p.s["orders"][0]["status"] == "CANCELLED"
        assert len(case.p.s["fills"]) == 1
        assert case.store.load() == case.p.s
        for kind in ("orders", "fills", "trades"):
            assert case.store.records(kind) == case.p.s[kind]
        assert case.store.records("positions") == [case.p.s["position"]]
        observed = case.store.order_history("orders", case.p.s["orders"][0]["id"])
        assert [item["snapshot"]["status"] for item in observed] == ["SUBMITTED", "CANCELLED"]
        assert observed[-1]["snapshot"]["noise_attempted_at"] == case.p.s["orders"][0]["noise_attempted_at"]
        assert calls[-1][0]["noise_runtime"]["action_checkpoint"] == case.session.gate.checkpoint()
    finally:
        case.store.engine.dispose()


def test_restart_deduplicates_the_same_prefix_and_trade_without_new_transaction(source_case, tmp_path, monkeypatch):
    case = make_session(source_case, tmp_path)
    try:
        archive, at = submit(case)
        assert trade(case, at + timedelta(seconds=1))
        reopened = reopen(case, as_of=at + timedelta(seconds=1))
        calls = spy_save(monkeypatch, case.store)
        original = snapshot(case.store)
        assert not reopened.session.on_prefix(archive.archive_id, received_at=at + timedelta(seconds=1), entry_ready=True)
        assert not trade(reopened, at + timedelta(seconds=1))
        assert calls == [] and snapshot(case.store) == original
        assert reopened.p.s["daily_entries"] == 1
    finally:
        case.store.engine.dispose()


def test_action_expiry_cancels_pending_buy_before_its_age_limit_and_persists(source_case, tmp_path, monkeypatch):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        expiry = timestamp(case.session.context.action_evidence["valid_until"])
        assert (expiry - at).total_seconds() < case.config.max_order_age_seconds
        calls = spy_save(monkeypatch, case.store)
        assert case.session.sweep(expiry + timedelta(microseconds=1), entry_ready=True)
        assert len(calls) == 1
        assert case.p.s["orders"][0]["status"] == "CANCELLED"
        assert case.p.s["fills"] == [] and case.p.s["cash"] == 10000
        assert case.store.load() == case.p.s
    finally:
        case.store.engine.dispose()


def test_expired_actions_preserve_exit_and_partial_sell_fills_across_restart(source_case, tmp_path):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        assert trade(case, at + timedelta(seconds=1))
        assert trade(case, at + timedelta(seconds=2), price=103.)
        assert trade(case, at + timedelta(seconds=3), price=103., volume=100., connected=False)
        assert case.p.s["position"]["quantity"] == 2
        assert case.p.s["orders"][-1]["status"] == "SUBMITTED"
        assert trade(case, at + timedelta(seconds=4), price=103., volume=100.)
        assert case.p.s["position"]["quantity"] == 1
        intent = deepcopy(case.p.s["paper_exit_intent"])
        assert intent is not None
        expiry = timestamp(case.session.context.action_evidence["valid_until"]) + timedelta(seconds=1)
        restored = reopen(case, as_of=expiry)
        assert restored.p.s["paper_exit_intent"] == intent
        assert restored.session.gate.status(as_of=expiry)["entry_ready"] is False
        assert trade(restored, expiry, price=103., volume=100.)
        assert restored.p.s["position"]["quantity"] == 0
        assert restored.p.s["paper_exit_intent"] is None
        assert restored.p.s["orders"][-1]["status"] == "FILLED"
        assert [item["side"] for item in restored.p.s["fills"]] == ["BUY", "SELL", "SELL"]
        assert len(case.store.records("fills")) == 3
        assert case.store.load() == restored.p.s
    finally:
        case.store.engine.dispose()


def test_external_readiness_blocks_buy_and_cannot_reinterpret_the_same_decision(source_case, tmp_path):
    case = make_session(source_case, tmp_path)
    try:
        archived, at = prefix_archive(case)
        assert case.session.on_prefix(archived.archive_id, received_at=at, entry_ready=False)
        assert case.p.s["orders"] == []
        assert not case.session.on_prefix(archived.archive_id, received_at=at, entry_ready=True)
        assert case.p.s["orders"] == []
    finally:
        case.store.engine.dispose()


def test_failed_refresh_and_recovery_save_action_checkpoint_with_buy_cancellation(source_case, tmp_path, monkeypatch):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        calls = spy_save(monkeypatch, case.store)
        failed_at = at + timedelta(seconds=1)
        assert case.session.actions_failed(as_of=failed_at)
        assert len(calls) == 1
        assert case.p.s["orders"][0]["status"] == "CANCELLED"
        assert case.store.load()["noise_runtime"]["action_checkpoint"] == case.session.gate.checkpoint()
        assert {row["id"]: row for row in case.store.records("noise_action_observations")} == {
            row["id"]: row for row in case.session.gate.records()}
        old = deepcopy(case.p.s)
        assert not case.session.actions_failed(as_of=failed_at)
        assert len(calls) == 1 and case.p.s == old
        archive, recovered_at = fresh_actions(case, failed_at + timedelta(seconds=1))
        assert case.session.refresh_actions(archive.archive_id, as_of=recovered_at, entry_ready=True)
        assert len(calls) == 2
        assert case.session.gate.status(as_of=recovered_at)["entry_ready"] is True
        assert case.p.s["orders"][0]["status"] == "CANCELLED"
        assert case.store.load() == case.p.s
        restored = reopen(case, as_of=recovered_at)
        assert restored.session.gate.checkpoint() == case.session.gate.checkpoint()
    finally:
        case.store.engine.dispose()


@pytest.mark.parametrize("invalid", ["revision", "missing_minute"])
def test_invalid_raw_prefix_never_changes_durable_ledger(source_case, tmp_path, invalid):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        before = snapshot(case.store)
        raw, received = prefix_archive(case, minutes=31, revised=invalid == "revision",
                                        missing_minute=invalid == "missing_minute")
        with pytest.raises(ValueError):
            case.session.on_prefix(raw.archive_id, received_at=received, entry_ready=True)
        assert snapshot(case.store) == before
        assert len(case.store.records("noise_prefix_observations")) == 1
        assert case.p.s["fills"] == []
    finally:
        case.store.engine.dispose()


def test_restore_rechecks_current_prefix_raw_archive_instead_of_trusting_saved_bars(source_case, tmp_path):
    root = tmp_path / "sources"
    shutil.copytree(source_case["root"], root)
    case = make_session(source_case, tmp_path, root=root)
    try:
        archive, at = submit(case)
        before = snapshot(case.store)
        raw = next((root / "history" / archive.archive_id / "raw").iterdir())
        raw.unlink()
        with pytest.raises(ValueError):
            reopen(case, as_of=at)
        assert snapshot(case.store) == before
        assert len(case.store.records("bars")) == 30
    finally:
        case.store.engine.dispose()


def test_fill_record_failure_rolls_back_full_sqlite_transaction_and_poisons_wrapper(source_case, tmp_path):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        before = snapshot(case.store)
        executed = []
        def fail_after_state(connection, cursor, statement, parameters, context, executemany):
            executed.append(statement)
            if statement.startswith("INSERT INTO records"):
                raise OSError("synthetic durable record failure")
        event.listen(case.store.engine, "before_cursor_execute", fail_after_state)
        try:
            with pytest.raises(OSError, match="synthetic durable record failure"):
                trade(case, at + timedelta(seconds=1))
        finally:
            event.remove(case.store.engine, "before_cursor_execute", fail_after_state)
        assert any(statement.startswith("INSERT INTO state") for statement in executed)
        assert snapshot(case.store) == before
        for call in (lambda: trade(case, at + timedelta(seconds=2)),
                     lambda: case.session.sweep(at + timedelta(seconds=2), entry_ready=True),
                     lambda: case.session.on_prefix(case.session.s["noise_runtime"]["inputs_archive_id"],
                                                    received_at=at + timedelta(seconds=2), entry_ready=True),
                     lambda: case.session.refresh_actions(source_case["options"]["actions_id"],
                                                          as_of=at + timedelta(seconds=2), entry_ready=True),
                     lambda: case.session.actions_failed(as_of=at + timedelta(seconds=2))):
            with pytest.raises(ValueError, match="FATAL"):
                call()
            assert snapshot(case.store) == before
        restored = reopen(case, as_of=at + timedelta(seconds=2))
        assert restored.p.s["position"]["quantity"] == 0
        assert restored.p.s["fills"] == []
        assert restored.p.s["orders"][0]["status"] == "SUBMITTED"
    finally:
        case.store.engine.dispose()


def test_extended_prefix_is_checkpointed_without_reusing_last_decision_and_restores_full_chain(source_case, tmp_path):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        assert trade(case, at + timedelta(seconds=1))
        extended, received = prefix_archive(case, minutes=31)
        assert case.session.on_prefix(extended.archive_id, received_at=received, entry_ready=True)
        assert len(case.p.s["orders"]) == len(case.p.s["fills"]) == 1
        assert case.p.s["noise_runtime"]["prefix_count"] == 2
        assert case.p.s["noise_area"]["prefix_count"] == 31
        assert case.p.s["noise_area"]["last_row_at"] == case.p.s["history"][29]["time"]
        assert len(case.store.records("noise_prefix_observations")) == 2
        assert len(case.store.records("bars")) == 31
        restored = reopen(case, as_of=received)
        assert restored.p.s == case.p.s
        assert not restored.session.on_prefix(extended.archive_id, received_at=received, entry_ready=True)
        assert len(case.store.records("noise_prefix_observations")) == 2
    finally:
        case.store.engine.dispose()


def test_initialization_rejects_hidden_order_record_without_changing_any_durable_rows(source_case, tmp_path):
    p = PaperPortfolio(configuration(), observe_directional=False)
    p.s.update(strategy="noise_area", enabled_strategies=["noise_area"])
    store = Store("sqlite:///" + str(tmp_path / "hidden.db"))
    try:
        store.save(p.s, [("positions", "SOXL", p.s["position"])])
        with store.engine.begin() as connection:
            connection.execute(text("INSERT INTO records(kind,id,payload) VALUES(:kind,:id,:payload)"),
                               dict(kind="orders", id="hidden-order", payload='{"id":"hidden-order"}'))
        before = snapshot(store)
        memory = deepcopy(p.s)
        with pytest.raises(ValueError, match="ACCOUNT_RECORD"):
            session_module.NoisePaperSession(p, store, initialize=True, **session_options(source_case))
        assert snapshot(store) == before and p.s == memory
        assert "noise_runtime" not in store.load()
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("kind", ["fills", "positions"])
def test_record_only_account_drift_is_not_overwritten_and_poisons_next_event(source_case, tmp_path, kind):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        with case.store.engine.begin() as connection:
            if kind == "fills":
                connection.execute(text("INSERT INTO records(kind,id,payload) VALUES(:kind,:id,:payload)"),
                                   dict(kind="fills", id="foreign-fill", payload='{"id":"foreign-fill"}'))
            else:
                connection.execute(text("UPDATE records SET payload=:payload WHERE kind='positions' AND id='SOXL'"),
                                   dict(payload='{"quantity":777,"source":"external-state"}'))
        tampered = snapshot(case.store)
        with pytest.raises(ValueError, match="ACCOUNT_RECORD"):
            trade(case, at + timedelta(seconds=1))
        assert snapshot(case.store) == tampered
        with pytest.raises(ValueError, match="FATAL"):
            case.session.sweep(at + timedelta(seconds=2), entry_ready=True)
        assert snapshot(case.store) == tampered
    finally:
        case.store.engine.dispose()


def test_sql_key_only_action_drift_is_rejected_on_restore_and_commit_without_repair(source_case, tmp_path):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        with case.store.engine.begin() as connection:
            connection.execute(text("UPDATE records SET id='changed-sql-key' WHERE kind='noise_action_observations'"))
        tampered = snapshot(case.store)
        with pytest.raises(ValueError):
            reopen(case, as_of=at)
        assert snapshot(case.store) == tampered
        with pytest.raises(ValueError):
            trade(case, at + timedelta(seconds=1))
        assert snapshot(case.store) == tampered
        with pytest.raises(ValueError, match="FATAL"):
            case.session.actions_failed(as_of=at + timedelta(seconds=2))
        assert snapshot(case.store) == tampered
    finally:
        case.store.engine.dispose()


def test_exit_intent_only_state_change_is_not_overwritten_by_later_sell_fill(source_case, tmp_path):
    import json

    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        assert trade(case, at + timedelta(seconds=1))
        assert trade(case, at + timedelta(seconds=2), price=103.)
        altered = case.store.load()
        assert altered["paper_exit_intent"] is not None
        altered["paper_exit_intent"]["reason"] = "daily_loss_guard"
        with case.store.engine.begin() as connection:
            connection.execute(text("UPDATE state SET payload=:payload WHERE id=1"),
                               dict(payload=json.dumps(altered, allow_nan=False)))
        tampered = snapshot(case.store)
        with pytest.raises(ValueError, match="LEDGER_CHANGED"):
            trade(case, at + timedelta(seconds=3), price=103., volume=100.)
        assert snapshot(case.store) == tampered
        with pytest.raises(ValueError, match="FATAL"):
            case.session.sweep(at + timedelta(seconds=4), entry_ready=True)
        assert snapshot(case.store) == tampered
    finally:
        case.store.engine.dispose()
