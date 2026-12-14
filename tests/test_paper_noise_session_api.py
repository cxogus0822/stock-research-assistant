"""PAPER session controls, read-only preflight and one-transaction initialization."""
import json
from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy import event, text

from backend.app import paper_noise_session as module
from backend.app.portfolio import PaperPortfolio
from backend.app.storage import Store
from tests.test_paper_noise_session import (
    configuration,
    make_session,
    prefix_archive,
    session_options,
    snapshot,
    source_case,
    submit,
    trade,
)

__all__ = ["source_case"]


def rows_from(store):
    values = {}
    with store.engine.connect() as connection:
        for kind, key, payload in connection.execute(text("SELECT kind,id,payload FROM records")):
            values.setdefault(kind, {})[key] = json.loads(payload)
    return values


def prepared(source, *, capital=739.12):
    config = configuration(initial_capital=capital)
    p = PaperPortfolio(config, observe_directional=False)
    p.s.update(strategy="noise_area", enabled_strategies=["noise_area"],
               running=False, paused=True, worker_status="INITIALIZED", paper_profile_id="noise-test")
    options = session_options(source)
    as_of = options.pop("as_of")
    return p.s, config, options, as_of


def index_rows(rows):
    values = {}
    for kind, key, payload in rows:
        assert key not in values.setdefault(kind, {})
        values[kind][key] = payload
    return values


def test_prepare_opens_no_store_preserves_funding_and_first_save_is_restartable(source_case, tmp_path, monkeypatch):
    state, config, options, at = prepared(source_case)
    previous = deepcopy(state)
    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected Store construction")
    with monkeypatch.context() as scoped:
        scoped.setattr(Store, "__init__", forbidden)
        candidate, rows = module.prepare_noise_initial_state(state, config, options, at)
        binding = module.validate_noise_bundle(candidate, config, index_rows(rows), options, at)
    assert state == previous
    assert candidate["cash"] == candidate["initial_capital"] == 739.12
    assert (candidate["running"], candidate["paused"], candidate["worker_status"]) == (False, True, "INITIALIZED")
    assert candidate["orders"] == candidate["fills"] == candidate["trades"] == []
    assert binding == {"inputs_archive_id": options["inputs_id"],
                       "context_sha256": candidate["noise_runtime"]["context_sha256"], "day": source_case["options"]["day"]}
    store = Store("sqlite:///" + str(tmp_path / "first.db"))
    try:
        store.save(candidate, rows + [("paper_lifecycle", "initial", {"id": "initial"})], strict_bars=True)
        portfolio = PaperPortfolio(config, store.load(), observe_directional=False)
        old = snapshot(store)
        session = module.NoisePaperSession(portfolio, store, **options, as_of=at)
        assert session.binding == binding and snapshot(store) == old
        assert store.records("paper_lifecycle") == [{"id": "initial"}]
    finally:
        store.engine.dispose()


def test_initial_save_failure_has_no_funded_or_noise_half_ledger(source_case, tmp_path):
    state, config, options, at = prepared(source_case)
    candidate, rows = module.prepare_noise_initial_state(state, config, options, at)
    store = Store("sqlite:///" + str(tmp_path / "first-failure.db"))
    def reject(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("INSERT INTO records"):
            raise RuntimeError("injected record failure")
    event.listen(store.engine, "before_cursor_execute", reject)
    try:
        with pytest.raises(RuntimeError, match="injected record failure"):
            store.save(candidate, rows, strict_bars=True)
        assert store.load() is None and store.records(module.INPUT_KIND) == []
        assert store.records("positions") == []
    finally:
        event.remove(store.engine, "before_cursor_execute", reject)
        store.engine.dispose()


def test_prepare_rejects_existing_bundle_without_mutating_input(source_case):
    state, config, options, at = prepared(source_case)
    candidate, rows = module.prepare_noise_initial_state(state, config, options, at)
    old = deepcopy(candidate)
    with pytest.raises(module.NoisePaperSessionError, match="PRISTINE_LEDGER_REQUIRED"):
        module.prepare_noise_initial_state(candidate, config, options, at)
    assert candidate == old
    assert module.validate_noise_bundle(candidate, config, index_rows(rows), options, at)


def test_readonly_validation_rederives_prefix_and_never_changes_arguments(source_case, tmp_path, monkeypatch):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        trade(case, at + timedelta(seconds=1))
        state, rows = case.store.load(), rows_from(case.store)
        options = {key: value for key, value in case.options.items() if key != "as_of"}
        old = deepcopy((state, rows, options))
        calls = []
        real = module.load_toss_history
        def read(*args, **kwargs):
            calls.append(args[1])
            return real(*args, **kwargs)
        monkeypatch.setattr(module, "load_toss_history", read)
        bound = module.validate_noise_bundle(state, case.config, rows, options, at + timedelta(seconds=2))
        assert bound == case.session.binding
        assert calls == [case.session._prefixes[-1]["archive_id"]]
        assert (state, rows, options) == old
    finally:
        case.store.engine.dispose()


@pytest.mark.parametrize("change", ["sql_key", "prefix_truncation", "account_record", "configuration"])
def test_readonly_validation_rejects_durable_bindings_before_store(source_case, tmp_path, change, monkeypatch):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        state, rows = case.store.load(), rows_from(case.store)
        options = {key: value for key, value in case.options.items() if key != "as_of"}
        if change == "sql_key":
            row = rows[module.ACTION_KIND].pop(next(iter(rows[module.ACTION_KIND])))
            rows[module.ACTION_KIND]["different-sql-key"] = row
        elif change == "prefix_truncation":
            rows[module.PREFIX_KIND].clear()
        elif change == "account_record":
            rows["orders"].clear()
        else:
            state["config"]["commission_rate"] = .1
        before = deepcopy((state, rows))
        def forbidden(*args, **kwargs):
            raise AssertionError("Store opened during preflight")
        monkeypatch.setattr(Store, "__init__", forbidden)
        with pytest.raises(ValueError):
            module.validate_noise_bundle(state, case.config, rows, options, at)
        assert (state, rows) == before
    finally:
        case.store.engine.dispose()


def test_pause_cancels_only_pending_buy_and_command_ack_is_same_transaction(source_case, tmp_path):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        case.store.enqueue("pause-1", {"action": "pause"})
        assert case.session.control("pause", as_of=at, command=("pause-1", "APPLIED", "OK"))
        state = case.store.load()
        assert state["paused"] is True and state["running"] is True
        assert state["orders"][0]["status"] == "CANCELLED"
        assert state["fills"] == [] and state["cash"] == 10000
        assert case.store.records("orders") == state["orders"]
        assert case.store.command("pause-1") == {"id": "pause-1", "status": "APPLIED", "result": "OK"}
    finally:
        case.store.engine.dispose()


def test_stop_kill_cancel_preserve_partial_sell_and_reset_does_not_resume(source_case, tmp_path, monkeypatch):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        trade(case, at + timedelta(seconds=1))
        trade(case, at + timedelta(seconds=2), price=103.)
        trade(case, at + timedelta(seconds=3), price=103., volume=100.)
        assert case.p.s["position"]["quantity"] == 1
        sell, intent = deepcopy(case.p.s["orders"][-1]), deepcopy(case.p.s["paper_exit_intent"])
        def generic_forbidden(*args, **kwargs):
            raise AssertionError("generic portfolio controls must not run")
        monkeypatch.setattr(case.p, "cancel", generic_forbidden)
        monkeypatch.setattr(case.p, "kill", generic_forbidden)
        for action, level in [("pause", None), ("cancel", None), ("stop", None), ("kill", 1), ("kill", 2), ("reset_kill", None)]:
            case.session.control(action, as_of=at + timedelta(seconds=4), level=level)
            assert case.store.load()["orders"][-1] == sell
            assert case.store.load()["paper_exit_intent"] == intent
        assert case.p.s["kill_level"] == 0 and case.p.s["paused"] is True and case.p.s["running"] is False
        case.session.control("start", as_of=at + timedelta(seconds=5))
        assert case.p.s["running"] is True and case.p.s["paused"] is True
        # A protective SELL executes while entries remain paused.
        assert trade(case, at + timedelta(seconds=6), price=103., volume=100.)
        assert case.p.s["position"]["quantity"] == 0 and case.p.s["paper_exit_intent"] is None
    finally:
        case.store.engine.dispose()


@pytest.mark.parametrize("action,level", [("live_start", None), ("strategy", None), ("execution_mode", None),
    ("toggle_strategy", None), ("kill", 3), ("kill", True), ("pause", 2), (None, None)])
def test_rejected_controls_are_side_effect_free_and_failed_ack_can_persist(source_case, tmp_path, action, level):
    case = make_session(source_case, tmp_path)
    try:
        state, old = deepcopy(case.p.s), snapshot(case.store)
        with pytest.raises(module.NoisePaperControlError):
            case.session.control(action, level=level, as_of=case.options["as_of"])
        assert case.p.s == state and snapshot(case.store) == old
        case.store.enqueue("invalid", {"action": action, "level": level})
        assert case.session.persist(case.options["as_of"], ("invalid", "FAILED", "REJECTED"))
        assert case.store.command("invalid")["status"] == "FAILED"
    finally:
        case.store.engine.dispose()


def test_resume_requires_reset_and_explicit_resume(source_case, tmp_path):
    case = make_session(source_case, tmp_path)
    try:
        at = case.options["as_of"]
        case.session.control("kill", as_of=at)
        old = snapshot(case.store)
        with pytest.raises(module.NoisePaperControlError, match="RESET_KILL_FIRST"):
            case.session.control("resume", as_of=at)
        assert snapshot(case.store) == old
        case.session.control("reset_kill", as_of=at)
        assert case.p.s["paused"] is True
        case.session.control("resume", as_of=at)
        assert case.p.s["paused"] is False
    finally:
        case.store.engine.dispose()


def test_command_update_failure_rolls_back_control_buy_and_ack_and_poison_instance(source_case, tmp_path):
    case = make_session(source_case, tmp_path)
    try:
        _, at = submit(case)
        case.store.enqueue("stop-fail", {"action": "stop"})
        before = snapshot(case.store)
        def reject(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith("UPDATE commands"):
                raise RuntimeError("ack failure")
        event.listen(case.store.engine, "before_cursor_execute", reject)
        try:
            with pytest.raises(RuntimeError, match="ack failure"):
                case.session.control("stop", as_of=at, command=("stop-fail", "APPLIED", "OK"))
        finally:
            event.remove(case.store.engine, "before_cursor_execute", reject)
        assert snapshot(case.store) == before
        assert case.store.command("stop-fail")["status"] == "PENDING"
        with pytest.raises(module.NoisePaperSessionError, match="FATAL"):
            case.session.persist(at)
    finally:
        case.store.engine.dispose()


def test_persist_saves_health_and_trade_dedup_watermark_and_command_together(source_case, tmp_path):
    case = make_session(source_case, tmp_path)
    try:
        at = case.options["as_of"]
        # No order exists, so an accepted print updates only the dedup watermark.
        assert not trade(case, at)
        case.p.s.update(worker_status="STOPPED", ws_status="DISCONNECTED", reconciled=False,
                        running=False, paused=True, last_block="PAPER_START_REQUIRED")
        case.store.enqueue("health", {"action": "stop"})
        case.session.persist(at, ("health", "APPLIED", "OK"))
        state = case.store.load()
        assert state["noise_area"]["last_trade_at"] == at.isoformat()
        assert state["worker_status"] == "STOPPED" and state["paused"] is True
        assert case.store.command("health")["status"] == "APPLIED"
        p = PaperPortfolio(case.config, state, observe_directional=False)
        reopened = module.NoisePaperSession(p, case.store, **case.options)
        assert not reopened.on_trade(price=105., volume=200., event_time=at, received_at=at,
            bid=104.99, ask=105.01, quote_time=at, connected=True, entry_ready=True)
    finally:
        case.store.engine.dispose()


def test_persist_rejects_foreign_durable_controls_without_overwriting(source_case, tmp_path):
    case = make_session(source_case, tmp_path)
    try:
        other = case.store.load()
        other["paused"] = True
        case.store.save(other)
        before = snapshot(case.store)
        with pytest.raises(module.NoisePaperSessionError, match="LEDGER_CHANGED"):
            case.session.persist(case.options["as_of"])
        assert snapshot(case.store) == before
    finally:
        case.store.engine.dispose()


def test_persist_rejects_generic_history_replacement(source_case, tmp_path):
    case = make_session(source_case, tmp_path)
    try:
        archive, at = prefix_archive(case)
        case.session.on_prefix(archive.archive_id, received_at=at, entry_ready=False)
        before = snapshot(case.store)
        case.p.s["history"] = []
        case.p.s["bars"] = []
        with pytest.raises(module.NoisePaperSessionError, match="PREFIX_LEDGER_MISMATCH"):
            case.session.persist(at)
        assert snapshot(case.store) == before
    finally:
        case.store.engine.dispose()
