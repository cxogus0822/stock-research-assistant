"""Multi-day Noise accounting and evidence retention, using actual raw archives."""
import json
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text

from backend.app import noise_actions_archive
from backend.app import paper_noise_session as module
from backend.app.domain import iso
from backend.app.market import calendar
from backend.app.paper_noise_context import data_hash
from backend.app.portfolio import PaperPortfolio
from backend.app.storage import Store
from tests.noise_rollover_fixtures import (
    build_rollover_sources,
    build_source,
    current_rows,
    prefix_archive,
    session_options,
)
from tests.noise_rollover_fixtures import rollover_case as rollover_case
from tests.test_noise_target_actions import issuer_capture
from tests.test_noise_target_actions_merge import nyse, yahoo
from tests.test_paper_noise_inputs import publish_minutes
from tests.test_paper_noise_session import configuration, snapshot, trade


def records(store):
    result = {}
    with store.engine.connect() as connection:
        for kind, key, raw in connection.execute(text("SELECT kind,id,payload FROM records")):
            result.setdefault(kind, {})[key] = json.loads(raw)
    return result


def merged(rows, additions):
    result = deepcopy(rows)
    for kind, key, value in additions:
        if key in result.setdefault(kind, {}):
            assert result[kind][key] == value
        result[kind][key] = deepcopy(value)
    return result


def tuples(rows):
    return [(kind, key, value) for kind, items in rows.items() for key, value in items.items()]


@pytest.fixture(scope="module")
def flat_first(rollover_case, tmp_path_factory):
    source = rollover_case["first"]
    config = configuration()
    p = PaperPortfolio(config, observe_directional=False)
    p.s.update(strategy="noise_area", enabled_strategies=["noise_area"], paper_profile_id="rollover-unit")
    store = Store("sqlite:///" + str(tmp_path_factory.mktemp("first-account") / "ledger.db"))
    try:
        store.save(p.s, [("positions", "SOXL", p.s["position"])])
        options = session_options(source)
        session = module.NoisePaperSession(p, store, **options, as_of=source["options"]["as_of"], initialize=True)
        case = SimpleNamespace(session=session, p=p)
        archive, at = prefix_archive(source)
        session.on_prefix(archive.archive_id, received_at=at, entry_ready=True)
        assert p.s["orders"][-1]["side"] == "BUY"
        pending_state, pending_rows = deepcopy(p.s), records(store)
        pending_state.update(running=False, paused=True, worker_status="STOPPED", ws_status="DISCONNECTED", reconciled=False)
        trade(case, at + timedelta(seconds=1))
        trade(case, at + timedelta(seconds=2), price=103.)
        trade(case, at + timedelta(seconds=3), price=103., volume=100.)
        held_state, held_rows = deepcopy(p.s), records(store)
        held_state.update(running=False, paused=True, worker_status="STOPPED", ws_status="DISCONNECTED", reconciled=False)
        trade(case, at + timedelta(seconds=4), price=103., volume=100.)
        assert p.s["position"]["quantity"] == 0 and len(p.s["fills"]) == 3
        session.control("kill", as_of=at + timedelta(seconds=5))
        session.control("stop", as_of=at + timedelta(seconds=5))
        p.s.update(worker_status="STOPPED", ws_status="DISCONNECTED", reconciled=False)
        session.persist(at + timedelta(seconds=5))
        return {"state": deepcopy(p.s), "rows": records(store), "config": config,
                "options": options, "source": rollover_case, "first_at": at,
                "held_state": held_state, "held_rows": held_rows,
                "pending_state": pending_state, "pending_rows": pending_rows}
    finally:
        store.engine.dispose()


@pytest.fixture(scope="module")
def second_ready(flat_first):
    old = flat_first
    at = old["source"]["rollover_at"]
    state, additions, binding = module.prepare_noise_rollover(old["state"], old["config"], old["rows"], old["options"],
        next_inputs_id=old["source"]["next_inputs_id"], as_of=at)
    return {**old, "state": state, "rows": merged(old["rows"], additions), "additions": additions,
            "options": session_options(old["source"]["second"]), "binding": binding, "at": at}


def test_prepare_preserves_all_financial_records_and_old_sources_without_store(flat_first, second_ready, monkeypatch):
    old, new = flat_first, second_ready
    for key in ("cash", "initial_capital", "fees", "realized", "position", "orders", "fills", "trades"):
        assert new["state"][key] == old["state"][key]
    assert new["state"]["cash"] < new["state"]["initial_capital"]
    assert new["state"]["daily_entries"] == 0 and new["state"]["daily_halted"] is False
    assert new["state"]["day_start_equity"] == new["state"]["cash"]
    assert new["state"]["noise_area"]["last_flat_at"] == old["state"]["noise_area"]["last_flat_at"]
    assert new["state"]["kill_level"] == 2 and new["state"]["paused"] is True
    assert new["state"]["history"] == new["state"]["bars"] == []
    assert new["rows"]["bars"] == old["rows"]["bars"]
    for kind, values in old["rows"].items():
        for key, value in values.items():
            assert new["rows"][kind][key] == value
    before = deepcopy((new["state"], new["rows"]))
    def forbidden(*args, **kwargs):
        raise AssertionError("readonly catalog opened Store")
    monkeypatch.setattr(Store, "__init__", forbidden)
    catalog = module.validate_noise_catalog(new["state"], new["config"], new["rows"], new["options"], new["at"])
    assert catalog["binding"] == new["binding"]
    assert len(catalog["contexts"]) == 2 and catalog["contexts"][0]["closed_at"] == iso(new["at"])
    assert catalog["contexts"][1]["closed_at"] is None
    assert catalog["contexts"][0]["prefix_checkpoint"]["count"] == 1
    assert (new["state"], new["rows"]) == before
    catalog["contexts"][0]["binding"]["day"] = "corrupted copy"
    assert new["state"]["noise_area"]["day"] != "corrupted copy"


def test_v1_catalog_stays_single_context_and_unchanged(flat_first):
    old = flat_first
    before = deepcopy((old["state"], old["rows"]))
    catalog = module.validate_noise_catalog(old["state"], old["config"], old["rows"], old["options"], old["first_at"] + timedelta(seconds=5))
    assert catalog["closed_sessions"] == {"head": None, "count": 0}
    assert catalog["close_records"] == [] and len(catalog["contexts"]) == 1
    assert old["state"]["noise_runtime"]["version"] == module.VERSION
    assert (old["state"], old["rows"]) == before


def test_v2_restore_keeps_old_bars_and_fence_blocks_prior_decision_then_allows_next(second_ready, tmp_path):
    case = second_ready
    store = Store("sqlite:///" + str(tmp_path / "second.db"))
    try:
        store.save(case["state"], tuples(case["rows"]), strict_bars=True)
        p = PaperPortfolio(case["config"], store.load(), observe_directional=False)
        session = module.NoisePaperSession(p, store, **case["options"], as_of=case["at"])
        session.control("reset_kill", as_of=case["at"])
        session.control("start", as_of=case["at"])
        session.control("resume", as_of=case["at"])
        first, at = prefix_archive(case["source"]["second"], 30)
        old_orders = deepcopy(p.s["orders"])
        assert session.on_prefix(first.archive_id, received_at=at, entry_ready=True)
        assert p.s["orders"] == old_orders  # 30m row predates the rollover fence.
        assert len(store.records("bars")) == 60
        p = PaperPortfolio(case["config"], store.load(), observe_directional=False)
        session = module.NoisePaperSession(p, store, **case["options"], as_of=at)
        assert not session.on_prefix(first.archive_id, received_at=at, entry_ready=True)
        second, later = prefix_archive(case["source"]["second"], 35)
        assert session.on_prefix(second.archive_id, received_at=later, entry_ready=True)
        assert p.s["orders"] == old_orders and p.s["signal"]["reason"] == "band_time"
        source = case["source"]["second"]
        at60 = source["opening"] + timedelta(minutes=60)
        fresh = noise_actions_archive.publish_actions(source["root"] / "actions", day=source["day"],
            as_of=at60 + timedelta(seconds=1), nyse_pages=nyse([], source["day"], at60),
            yahoo_capture=yahoo(source["day"], received=at60), issuer_capture=issuer_capture(received=at60))
        session.refresh_actions(fresh.archive_id, as_of=at60 + timedelta(seconds=1), entry_ready=True)
        later = at60 + timedelta(seconds=2)
        minute60, _ = publish_minutes(source["root"] / "history",
            current_rows(source["day"], opening_price="105", price="110", minutes=60), received=later, as_of=later)
        session.on_prefix(minute60.archive_id, received_at=later, entry_ready=True)
        assert len(p.s["orders"]) == len(old_orders) + 1
        assert p.s["orders"][-1]["side"] == "BUY"
        tick_case = SimpleNamespace(session=session, p=p)
        trade(tick_case, later + timedelta(seconds=1), price=110.)
        assert p.s["position"]["quantity"] == 2 and p.s["daily_entries"] == 1
        assert p.s["orders"][:len(old_orders)] == old_orders
        assert len(store.records("bars")) == 90
        assert p.s["noise_runtime"]["version"] == module.ROLLOVER_VERSION
        catalog = module.validate_noise_catalog(p.s, case["config"], records(store), case["options"], later + timedelta(seconds=1))
        assert len(catalog["contexts"]) == 2 and catalog["closed_sessions"]["count"] == 1
        altered, changed_rows = deepcopy(p.s), records(store)
        altered["orders"][-1] = deepcopy(altered["orders"][-1])
        buy = altered["orders"][-1]
        blocked_at = iso(source["prefixes"][30]["last_row_at"])
        buy["client_order_id"] = "noise:" + buy["noise_context_sha256"] + ":" + blocked_at
        buy["strategy_signal"]["timestamp"] = blocked_at
        changed_rows["orders"][buy["id"]] = deepcopy(buy)
        with pytest.raises(module.NoisePaperSessionError, match="ORDER_DECISION_FENCE_INVALID"):
            module.validate_noise_catalog(altered, case["config"], changed_rows, case["options"], later + timedelta(seconds=1))
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("change", ["old_bar", "old_action", "orphan_input", "close_hash", "old_order", "fence"])
def test_old_evidence_and_record_drift_is_rejected_on_v2_restore(second_ready, change):
    case = second_ready
    state, rows = deepcopy(case["state"]), deepcopy(case["rows"])
    close = next(iter(rows[module.CLOSE_KIND].values()))
    old_sha = close["from_binding"]["context_sha256"]
    if change == "old_bar":
        rows["bars"].pop(next(iter(rows["bars"])))
    elif change == "old_action":
        key = next(key for key, value in rows[module.ACTION_KIND].items() if value["context_sha256"] == old_sha)
        del rows[module.ACTION_KIND][key]
    elif change == "orphan_input":
        rows[module.INPUT_KIND]["f" * 64] = {"id": "f" * 64, "context_sha256": "f" * 64}
    elif change == "close_hash":
        close["closed_account"]["cash"] += 1
    elif change == "old_order":
        state["orders"][0]["reason"] = ["edited terminal order"]
        rows["orders"][state["orders"][0]["id"]] = deepcopy(state["orders"][0])
    else:
        state["noise_runtime"]["decision_not_before"] = iso(case["at"] - timedelta(seconds=1))
    before = deepcopy((state, rows))
    with pytest.raises(ValueError):
        module.validate_noise_catalog(state, case["config"], rows, case["options"], case["at"])
    assert (state, rows) == before


def test_rehashed_false_closing_cash_is_rederived_not_trusted(second_ready):
    case = second_ready
    state, rows = deepcopy(case["state"]), deepcopy(case["rows"])
    old_key, close = next(iter(rows[module.CLOSE_KIND].items()))
    close["closed_account"]["cash"] += 10
    close["id"] = data_hash({key: value for key, value in close.items() if key != "id"})
    del rows[module.CLOSE_KIND][old_key]
    rows[module.CLOSE_KIND][close["id"]] = close
    state["noise_runtime"]["closed_sessions"]["head"] = close["id"]
    with pytest.raises(ValueError, match="CLOSED_ACCOUNT_INVALID"):
        module.validate_noise_catalog(state, case["config"], rows, case["options"], case["at"])


def test_initial_rollover_save_failure_preserves_previous_day_and_all_records(flat_first, second_ready, tmp_path):
    old, new = flat_first, second_ready
    store = Store("sqlite:///" + str(tmp_path / "rollback.db"))
    try:
        store.save(old["state"], tuples(old["rows"]), strict_bars=True)
        previous = snapshot(store)
        def reject(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith("INSERT INTO records"):
                raise RuntimeError("synthetic append failure")
        event.listen(store.engine, "before_cursor_execute", reject)
        try:
            with pytest.raises(RuntimeError, match="synthetic append failure"):
                store.save(new["state"], new["additions"], strict_bars=True)
        finally:
            event.remove(store.engine, "before_cursor_execute", reject)
        assert snapshot(store) == previous
        assert store.load()["noise_runtime"]["version"] == module.VERSION
        assert store.records(module.CLOSE_KIND) == []
    finally:
        store.engine.dispose()


def test_second_rollover_extends_chain_without_rewriting_previous_close(second_ready):
    case = second_ready
    sources = case["source"]
    third_day = str(calendar().next_session(sources["second"]["day"]).date())
    third = build_source(sources["root"], third_day, historical_rows={
        sources["first"]["day"]: sources["first"]["current_complete_rows"],
        sources["second"]["day"]: sources["second"]["current_complete_rows"]})
    state, additions, binding = module.prepare_noise_rollover(case["state"], case["config"], case["rows"], case["options"],
        next_inputs_id=third["bundle_id"], as_of=third["options"]["as_of"])
    rows = merged(case["rows"], additions)
    catalog = module.validate_noise_catalog(state, case["config"], rows, session_options(third), third["options"]["as_of"])
    assert catalog["binding"] == binding and catalog["closed_sessions"]["count"] == 2
    assert len(catalog["contexts"]) == 3
    assert catalog["close_records"][1]["parent_id"] == catalog["close_records"][0]["id"]
    for key, value in case["rows"][module.CLOSE_KIND].items():
        assert rows[module.CLOSE_KIND][key] == value
    assert state["cash"] == case["state"]["cash"] and state["fills"] == case["state"]["fills"]


@pytest.mark.parametrize("change", ["running", "paused", "worker", "same_day", "stale_actions"])
def test_rollover_refuses_unstopped_wrong_day_and_stale_inputs_without_mutation(flat_first, change):
    case = flat_first
    state, options = deepcopy(case["state"]), case["options"]
    target, at = case["source"]["next_inputs_id"], case["source"]["rollover_at"]
    if change == "running":
        state["running"] = True
    elif change == "paused":
        state["paused"] = False
    elif change == "worker":
        state["worker_status"] = "RUNNING"
    elif change == "same_day":
        target = options["inputs_id"]
    else:
        at += timedelta(minutes=16)
    before = deepcopy((state, case["rows"]))
    with pytest.raises(ValueError):
        module.prepare_noise_rollover(state, case["config"], case["rows"], options, next_inputs_id=target, as_of=at)
    assert (state, case["rows"]) == before


@pytest.mark.parametrize("which", ["pending", "held"])
def test_active_buy_or_partial_sell_blocks_rollover_with_all_evidence_preserved(flat_first, which):
    case = flat_first
    state, rows = deepcopy(case[which + "_state"]), deepcopy(case[which + "_rows"])
    before = deepcopy((state, rows))
    with pytest.raises(module.NoisePaperSessionError, match="UNFINISHED_SESSION"):
        module.prepare_noise_rollover(state, case["config"], rows, case["options"],
            next_inputs_id=case["source"]["next_inputs_id"], as_of=case["source"]["rollover_at"])
    assert (state, rows) == before


def test_terminal_order_unknown_context_rejected_even_before_first_rollover(flat_first):
    case = flat_first
    state, rows = deepcopy(case["state"]), deepcopy(case["rows"])
    state["orders"][0]["noise_context_sha256"] = "f" * 64
    rows["orders"][state["orders"][0]["id"]] = deepcopy(state["orders"][0])
    with pytest.raises(module.NoisePaperSessionError, match="ORDER_CONTEXT_INVALID"):
        module.validate_noise_catalog(state, case["config"], rows, case["options"], case["first_at"] + timedelta(seconds=5))


def test_friday_to_tuesday_accepts_skipped_session_without_fabricating_day_ledger(tmp_path):
    (tmp_path / "skipped").mkdir(mode=0o700)
    sources = build_rollover_sources(tmp_path / "skipped", first_day="2026-10-23", second_day="2026-10-27")
    config = configuration()
    p = PaperPortfolio(config, observe_directional=False)
    p.s.update(strategy="noise_area", enabled_strategies=["noise_area"], running=False, paused=True,
               worker_status="INITIALIZED", paper_profile_id="skip-unit")
    options = session_options(sources["first"])
    initial, saved = module.prepare_noise_initial_state(p.s, config, options, sources["first"]["options"]["as_of"])
    rows = merged({}, saved)
    candidate, additions, _ = module.prepare_noise_rollover(initial, config, rows, options,
        next_inputs_id=sources["next_inputs_id"], as_of=sources["rollover_at"])
    catalog = module.validate_noise_catalog(candidate, config, merged(rows, additions),
        session_options(sources["second"]), sources["rollover_at"])
    assert [item["binding"]["day"] for item in catalog["contexts"]] == ["2026-10-23", "2026-10-27"]
    assert catalog["closed_sessions"]["count"] == 1
    assert candidate["cash"] == initial["cash"] and candidate["fills"] == []
    assert candidate["worker_status"] == "STOPPED"
