"""NoiseArea restart validation with synthetic data and temporary SQLite only."""
import json
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest

from backend.app.config import Settings
from backend.app.domain import Bar, iso
from backend.app.paper_noise_area import NoiseAreaPaper
from backend.app.paper_noise_context import NoiseAreaContext
from backend.app.portfolio import PaperPortfolio
from backend.app.runtime_noise_area import NoiseAreaError
from backend.app.storage import Store
from tests.test_paper_noise_context import context_payload


def serialized(state):
    return json.dumps(state, sort_keys=True, separators=(",", ":"), allow_nan=False)


def make_case():
    payload, old, clock = context_payload()
    config = Settings(_env_file=None, data_source="toss", initial_capital=10000,
                      toss_client_id="", toss_client_secret="", toss_account_seq="")
    portfolio = PaperPortfolio(config, observe_directional=False)
    portfolio.s["strategy"] = "noise_area"
    context = NoiseAreaContext(payload, as_of=clock["as_of"])
    controller = NoiseAreaPaper(portfolio, context)
    bars = [Bar(b.symbol, b.time, 100. if i == 0 else 103., 104., 99., 103., b.volume, b.source)
            for i, b in enumerate(old)]
    return SimpleNamespace(config=config, portfolio=portfolio, controller=controller,
                           context=context, payload=payload, bars=bars, clock=clock)


def tick(case, second, *, price=103., volume=200.):
    at = case.clock["as_of"] + timedelta(seconds=second)
    return case.controller.on_trade(price=price, volume=volume, event_time=at, received_at=at,
                                    bid=price - .01, ask=price + .01, quote_time=at)


def entered_case(*, pending_exit=False):
    case = make_case()
    assert case.controller.on_prefix(case.bars[:6], received_at=case.clock["as_of"],
                                     entry_ready=True, interval=5)
    assert tick(case, 1)
    assert case.portfolio.s["position"]["quantity"] == 2
    assert case.portfolio.s["orders"][0]["status"] == "CANCELLED"
    if pending_exit:
        assert tick(case, 2, price=101.)
        assert case.portfolio.s["orders"][-1]["side"] == "SELL"
        assert case.portfolio.s["orders"][-1]["filled"] == 0
    return case


def restore(case, state):
    portfolio = PaperPortfolio(case.config, state, observe_directional=False)
    before = serialized(portfolio.s)
    controller = NoiseAreaPaper(portfolio, case.context)
    assert serialized(portfolio.s) == before
    return SimpleNamespace(**{**vars(case), "portfolio": portfolio, "controller": controller})


def persist(store, state):
    rows = [(kind, row["id"], row) for kind in ("orders", "fills", "trades") for row in state[kind]]
    store.save(state, records=[("positions", "SOXL", state["position"]), *rows])


def test_json_restart_preserves_first_buy_attempt_and_does_not_replay_decision_or_trade():
    case = entered_case()
    original = serialized(case.portfolio.s)
    restored = restore(case, json.loads(original))
    assert not restored.controller.on_prefix(restored.bars[:6], received_at=restored.clock["as_of"],
                                              entry_ready=True, interval=5)
    assert not tick(restored, 1)
    assert serialized(restored.portfolio.s) == original
    assert restored.portfolio.s["daily_entries"] == 1


def test_wait_watermark_survives_restart_without_turning_old_signal_into_new_buy():
    case = make_case()
    assert case.controller.on_prefix(case.bars[:6], received_at=case.clock["as_of"],
                                     entry_ready=False, interval=5)
    assert case.portfolio.s["orders"] == []
    restored = restore(case, json.loads(serialized(case.portfolio.s)))
    before = serialized(restored.portfolio.s)
    assert not restored.controller.on_prefix(restored.bars[:6], received_at=restored.clock["as_of"],
                                              entry_ready=True, interval=5)
    assert serialized(restored.portfolio.s) == before


def test_zero_share_buy_attempt_remains_consumed_after_restart():
    case = make_case()
    assert case.controller.on_prefix(case.bars[:6], received_at=case.clock["as_of"],
                                     entry_ready=True, interval=5)
    assert tick(case, 1, volume=1.)
    order = case.portfolio.s["orders"][0]
    assert order["status"] == "CANCELLED" and order["filled"] == 0
    assert order["noise_attempted_at"] is not None
    restored = restore(case, json.loads(serialized(case.portfolio.s)))
    tick(restored, 2)
    assert restored.portfolio.s["position"]["quantity"] == 0
    assert restored.portfolio.s["fills"] == [] and len(restored.portfolio.s["orders"]) == 1


def test_sqlite_restart_preserves_partial_sell_and_exit_intent_until_flat(tmp_path):
    case = entered_case(pending_exit=True)
    assert tick(case, 3, price=101., volume=100.)
    assert case.portfolio.s["position"]["quantity"] == 1
    assert case.portfolio.s["orders"][-1]["status"] == "PARTIALLY_FILLED"
    store = Store("sqlite:///" + str(tmp_path / "noise.db"))
    try:
        persist(store, case.portfolio.s)
        original = serialized(case.portfolio.s)
        buy = case.portfolio.s["orders"][0]
        observed = store.order_history("orders", buy["id"])[0]["snapshot"]
        for key in ("noise_context_sha256", "noise_initial_stop", "noise_attempted_at", "noise_attempt_received_at"):
            assert observed[key] == buy[key]
        restored = restore(case, store.load())
        assert serialized(restored.portfolio.s) == original
        assert restored.portfolio.s["paper_exit_intent"]
        assert len(store.order_history("orders", restored.portfolio.s["orders"][-1]["id"])) == 1
        assert tick(restored, 4, price=101., volume=100.)
        assert restored.portfolio.s["position"]["quantity"] == 0
        assert restored.portfolio.s["paper_exit_intent"] is None
        assert restored.controller.n["initial_stop"] is None
        persist(store, restored.portfolio.s)
        flat = restore(restored, store.load())
        assert flat.controller.n["last_flat_at"] == iso(case.clock["as_of"] + timedelta(seconds=4))
        assert flat.portfolio.s["daily_entries"] == 1
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("change", [
    "missing_state", "extra_state_key", "missing_state_key", "wrong_version", "context_hash", "config_hash",
    "context_day", "opening_price", "prefix_count_bool", "prefix_interval", "prefix_hash",
    "watermark_off_grid", "watermark_missing", "trade_keys_duplicate", "trade_clock_missing",
    "daily_entries_bool", "daily_entries_mismatch", "daily_halt_not_bool", "day_start_negative",
    "day_start_changed", "day_mismatch",
    "stop_missing", "stop_mismatch", "entry_order_missing", "flat_timestamp", "order_strategy",
    "buy_attempt_missing", "attempt_at_creation", "attempt_receipt_before_event", "attempt_still_active",
    "filled_status", "sell_intent_missing", "sell_intent_version", "duplicate_client_id",
    "order_context_changed", "exit_negative_price", "exit_future_trigger", "last_trade_before_fill",
])
def test_corrupted_noise_ledger_cannot_be_adopted_or_mutated_on_restart(change):
    case = entered_case(pending_exit=True)
    state = json.loads(serialized(case.portfolio.s))
    n, buy, sell = state["noise_area"], state["orders"][0], state["orders"][-1]
    if change == "missing_state":
        state.pop("noise_area")
    elif change == "extra_state_key":
        n["unexpected"] = True
    elif change == "missing_state_key":
        n.pop("last_flat_at")
    elif change == "wrong_version":
        n["version"] = "unknown"
    elif change == "context_hash":
        n["context_sha256"] = "a" * 64
    elif change == "config_hash":
        n["config_sha256"] = "a" * 64
    elif change == "context_day":
        n["day"] = "2026-08-04"
    elif change == "opening_price":
        n["opening_price"] = -1
    elif change == "prefix_count_bool":
        n["prefix_count"] = True
    elif change == "prefix_interval":
        n["prefix_interval"] = 2
    elif change == "prefix_hash":
        n["prefix_sha256"] = "not-a-hash"
    elif change == "watermark_off_grid":
        n["last_row_at"] = iso(case.clock["as_of"] + timedelta(seconds=1))
    elif change == "watermark_missing":
        n["last_row_at"] = None
    elif change == "trade_keys_duplicate":
        n["trade_keys"].append(n["trade_keys"][0])
    elif change == "trade_clock_missing":
        n["last_trade_at"] = None
    elif change == "daily_entries_bool":
        state["daily_entries"] = True
    elif change == "daily_entries_mismatch":
        state["daily_entries"] = 0
    elif change == "daily_halt_not_bool":
        state["daily_halted"] = "false"
    elif change == "day_start_negative":
        state["day_start_equity"] = -1
    elif change == "day_start_changed":
        state["day_start_equity"] += 1
    elif change == "day_mismatch":
        state["day"] = "2026-08-04"
    elif change == "stop_missing":
        n["initial_stop"] = None
    elif change == "stop_mismatch":
        n["initial_stop"] += 1
    elif change == "entry_order_missing":
        n["entry_order_id"] = "missing"
    elif change == "flat_timestamp":
        n["last_flat_at"] = iso(case.clock["as_of"])
    elif change == "order_strategy":
        buy["strategy"] = "multifactor"
    elif change == "buy_attempt_missing":
        buy["noise_attempted_at"] = buy["noise_attempt_received_at"] = None
    elif change == "attempt_at_creation":
        buy["noise_attempted_at"] = buy["created"]
    elif change == "attempt_receipt_before_event":
        buy["noise_attempt_received_at"] = buy["created"]
    elif change == "attempt_still_active":
        buy["status"] = "PARTIALLY_FILLED"
    elif change == "filled_status":
        buy["status"] = "FILLED"
    elif change == "sell_intent_missing":
        state["paper_exit_intent"] = None
    elif change == "sell_intent_version":
        state["paper_exit_intent"]["risk_version"] = "unknown"
    elif change == "duplicate_client_id":
        sell["client_order_id"] = buy["client_order_id"]
    elif change == "order_context_changed":
        sell["noise_context_sha256"] = "a" * 64
    elif change == "exit_negative_price":
        state["paper_exit_intent"]["trigger_price"] = -1
    elif change == "exit_future_trigger":
        state["paper_exit_intent"]["trigger_time"] = iso(case.clock["closing"] + timedelta(days=1))
    elif change == "last_trade_before_fill":
        n["last_trade_at"] = iso(case.clock["as_of"])
    portfolio = PaperPortfolio(case.config, state, observe_directional=False)
    before = serialized(portfolio.s)
    with pytest.raises(NoiseAreaError, match="^NOISE_PAPER_(LEDGER_INVALID|NEW_LEDGER_REQUIRED)$"):
        NoiseAreaPaper(portfolio, case.context)
    assert serialized(portfolio.s) == before


def test_replayed_prefix_hash_must_match_durable_prefix_before_any_new_decision():
    case = entered_case()
    state = json.loads(serialized(case.portfolio.s))
    state["noise_area"]["prefix_sha256"] = "a" * 64
    restored = restore(case, state)
    before = serialized(restored.portfolio.s)
    with pytest.raises(NoiseAreaError, match="^NOISE_PAPER_PREFIX_CHANGED$"):
        restored.controller.on_prefix(restored.bars[:7], received_at=restored.clock["as_of"] + timedelta(minutes=5),
                                      entry_ready=True, interval=5)
    assert serialized(restored.portfolio.s) == before


@pytest.mark.parametrize("change", [
    "demo", "dry_run_false", "dry_run_truthy", "directional_observer", "wrong_strategy",
    "state_execution", "config_execution", "position_limit", "risk_limit", "daily_loss_limit",
    "foreign_context", "foreign_portfolio", "wrong_symbol_context",
])
def test_constructor_rejects_wrong_runtime_configuration_without_initializing_state(change):
    case = make_case()
    case.portfolio.s.pop("noise_area")
    portfolio, context = case.portfolio, case.context
    if change == "demo":
        portfolio.c.data_source = "demo"
    elif change == "dry_run_false":
        portfolio.c.dry_run = False
    elif change == "dry_run_truthy":
        portfolio.c.dry_run = 1
    elif change == "directional_observer":
        portfolio.observe_directional = True
    elif change == "wrong_strategy":
        portfolio.s["strategy"] = "multifactor"
    elif change == "state_execution":
        portfolio.s["execution_mode"] = "LIMIT_PASSIVE"
    elif change == "config_execution":
        portfolio.c.paper_execution_mode = "LIMIT_PASSIVE"
    elif change == "position_limit":
        portfolio.c.max_position_pct = .5
    elif change == "risk_limit":
        portfolio.c.max_risk_per_trade = .01
    elif change == "daily_loss_limit":
        portfolio.c.max_daily_loss = .1
    elif change == "foreign_context":
        context = SimpleNamespace(**vars(context))
    elif change == "foreign_portfolio":
        portfolio = SimpleNamespace(**vars(portfolio))
    elif change == "wrong_symbol_context":
        payload, _, clock = context_payload(symbol="TQQQ")
        context = NoiseAreaContext(payload, as_of=clock["as_of"])
    before = serialized(portfolio.s)
    with pytest.raises(NoiseAreaError, match="^NOISE_PAPER_CONFIGURATION_INVALID$"):
        NoiseAreaPaper(portfolio, context)
    assert serialized(portfolio.s) == before


def test_same_day_replacement_provenance_cannot_be_adopted_at_restart():
    case = entered_case()
    changed = deepcopy(case.payload)
    changed["daily"]["source"]["dataset"] = "test.changed-source"
    context = NoiseAreaContext(changed, as_of=case.clock["as_of"])
    assert context.sha256 != case.context.sha256
    before = serialized(case.portfolio.s)
    with pytest.raises(NoiseAreaError, match="^NOISE_PAPER_LEDGER_INVALID$"):
        NoiseAreaPaper(case.portfolio, context)
    assert serialized(case.portfolio.s) == before


def test_pending_buy_must_match_the_frozen_current_context_on_restart():
    case = make_case()
    assert case.controller.on_prefix(case.bars[:6], received_at=case.clock["as_of"],
                                     entry_ready=True, interval=5)
    case.portfolio.s["orders"][0]["noise_context_sha256"] = "a" * 64
    before = serialized(case.portfolio.s)
    with pytest.raises(NoiseAreaError, match="^NOISE_PAPER_LEDGER_INVALID$"):
        NoiseAreaPaper(case.portfolio, case.context)
    assert serialized(case.portfolio.s) == before


def test_next_session_restart_preserves_old_fills_and_cooldown_without_old_trade_watermark():
    case = entered_case(pending_exit=True)
    assert tick(case, 3, price=101., volume=200.)
    assert case.portfolio.s["position"]["quantity"] == 0
    ledger = deepcopy({key: case.portfolio.s[key] for key in ("cash", "orders", "fills", "trades", "fees", "realized")})
    payload, _, clock = context_payload(day="2026-08-04")
    context = NoiseAreaContext(payload, as_of=clock["as_of"])
    assert case.controller.advance_session(context)
    advanced = SimpleNamespace(**{**vars(case), "context": context, "clock": clock})
    restored = restore(advanced, json.loads(serialized(case.portfolio.s)))
    assert {key: restored.portfolio.s[key] for key in ledger} == ledger
    assert restored.controller.n["last_flat_at"] == iso(case.clock["as_of"] + timedelta(seconds=3))
    assert restored.controller.n["last_trade_at"] is None
    assert restored.controller.n["trade_keys"] == []
    assert restored.portfolio.s["day"] is None
    assert restored.portfolio.s["daily_entries"] == 0
    assert restored.portfolio.s["daily_halted"] is False
    assert restored.portfolio.s["day_start_equity"] == restored.portfolio.s["cash"]


@pytest.mark.parametrize("field", ["position_quantity", "prefix_count", "daily_entries", "order_filled", "order_quantity"])
def test_raw_integer_counters_reject_bool_even_when_its_numeric_value_would_fit(field):
    case = make_case()
    if field.startswith("order_"):
        assert case.controller.on_prefix(case.bars[:6], received_at=case.clock["as_of"],
                                         entry_ready=True, interval=5)
    state = case.portfolio.s
    if field == "position_quantity":
        state["position"]["quantity"] = False
    elif field == "prefix_count":
        state["noise_area"]["prefix_count"] = False
    elif field == "daily_entries":
        state["daily_entries"] = False
    elif field == "order_filled":
        state["orders"][0]["filled"] = False
    else:
        state["orders"][0]["quantity"] = True
    before = serialized(state)
    with pytest.raises(NoiseAreaError, match="^NOISE_PAPER_LEDGER_INVALID$"):
        NoiseAreaPaper(case.portfolio, case.context)
    assert serialized(state) == before
