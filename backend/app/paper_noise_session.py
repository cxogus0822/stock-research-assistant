"""One PAPER NoiseArea aggregate over an already funded, exclusively owned Store.

The profile runtime must hold its writer lock and perform its generic accounting
and lifecycle preflight before constructing this wrapper. This module opens no
Store, creates no capital, and owns no broker. Control changes affect PAPER only.
It verifies raw input/prefix archives and owns all Noise controller/gate writes.
Do not run generic on_bar/execute_pending/safety_sweep/cancel alongside it.

Each successful change commits the state, orders/fills/trades, action checkpoint
and immutable observation records in one Store.save transaction. An exception
poisons this instance: the caller must abort its engine turn and let the profile
runtime preserve the last durable ledger. It must never retry a partly mutated
in-memory portfolio or fall back to a generic engine persist.
"""
from __future__ import annotations

import json
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from sqlalchemy import text

from backend.app.domain import Bar, iso, timestamp, utcnow
from backend.app.market import NY
from backend.app.noise_toss_archive import load_toss_history
from backend.app.orders import ACTIVE
from backend.app.paper_noise_actions_gate import NoiseActionGate
from backend.app.paper_noise_area import NoiseAreaPaper, validate_noise_state
from backend.app.paper_noise_context import BASIS, data_hash
from backend.app.paper_noise_inputs import load_inputs
from backend.app.portfolio import PaperPortfolio, log
from backend.app.storage import Store

VERSION = "noise-paper-session-v1"
ROLLOVER_VERSION = "noise-paper-session-v2"
CLOSE_VERSION = "noise-paper-session-close-v1"
MAX_CLOSED_SESSIONS = 512
MAX_PREFIX_RECORDS = 512
ACTION_KIND = "noise_action_observations"
INPUT_KIND = "noise_input_bindings"
PREFIX_KIND = "noise_prefix_observations"
CLOSE_KIND = "noise_session_closes"
_KINDS = (ACTION_KIND, INPUT_KIND, PREFIX_KIND, CLOSE_KIND)
_RUNTIME_KEYS = {"version", "inputs_archive_id", "context_sha256", "action_checkpoint",
                 "prefix_head", "prefix_count", "last_event_at"}
_ACCOUNT_KEYS = ("mode", "source", "initial_capital", "cash", "position", "orders", "fills", "trades",
                 "day", "day_start_equity", "daily_entries", "daily_halted", "fees", "realized",
                 "consecutive_losses", "paper_exit_intent", "enabled_strategies", "directional_migrated",
                 "running", "paused", "kill_level", "strategy", "execution_mode", "config", "paper_profile_id", "noise_area", "noise_runtime", "history", "bars")


class NoisePaperControlError(ValueError):
    """Rejected user command; no state change and the aggregate remains usable."""


class NoisePaperSessionError(ValueError):
    """Fixed aggregate errors; no provider payloads or credentials."""


def _fail(code):
    raise NoisePaperSessionError("NOISE_SESSION_" + code)


def _time(value):
    try:
        return timestamp(value if isinstance(value, str) else value.isoformat())
    except (ValueError, TypeError, AttributeError, OverflowError):
        _fail("TIME_INVALID")


def _account(state):
    if type(state) is not dict:
        _fail("FUNDED_LEDGER_REQUIRED")
    return data_hash({key: state.get(key) for key in _ACCOUNT_KEYS})


def _indexed(rows):
    result = {}
    for row in rows:
        if type(row) is not dict or type(row.get("id")) is not str or row["id"] in result:
            _fail("RECORDS_INVALID")
        result[row["id"]] = row
    return result


def _stored_records(store, kind, *, position=False):
    # Store.records() omits the durable key. Check it too, rather than silently
    # adopting a record whose SQL key was changed while its payload stayed intact.
    result = {}
    with store.engine.connect() as connection:
        for key, payload in connection.execute(text("SELECT id,payload FROM records WHERE kind=:kind"), {"kind": kind}):
            row = json.loads(payload)
            if type(row) is not dict:
                _fail("RECORD_KEY_INVALID")
            if kind == "bars":
                expected = str(row.get("symbol")) + ":" + str(row.get("time"))
            else:
                expected = "SOXL" if position else row.get("id")
            if key != expected:
                _fail("RECORD_KEY_INVALID")
            result[key] = row
    return result


def _chain(indexed, head, count):
    if type(count) is not int or count < 0 or count != len(indexed):
        _fail("CHECKPOINT_INVALID")
    rows, seen = [], set()
    while head is not None:
        if type(head) is not str or head in seen or head not in indexed:
            _fail("CHECKPOINT_INVALID")
        seen.add(head)
        row = indexed[head]
        rows.append(row)
        head = row.get("parent_id")
    if len(rows) != count:
        _fail("CHECKPOINT_INVALID")
    return list(reversed(rows))


_OPTIONS = {"inputs_base", "inputs_id", "history_base", "actions_base"}
_RECORD_KINDS = (*_KINDS, "orders", "fills", "trades", "positions", "bars")
_CONTROLS = {"start", "stop", "pause", "resume", "cancel", "kill", "reset_kill"}


def _configuration(state, config):
    try:
        valid = (type(state) is dict and config.data_source == "toss" and config.dry_run is True
                 and state["mode"] == "DRY RUN" and state["source"] == "toss"
                 and state["strategy"] == "noise_area" and state["enabled_strategies"] == ["noise_area"]
                 and state["directional_migrated"] is True
                 and state["execution_mode"] == config.paper_execution_mode == "MARKET"
                 and (config.max_position_pct, config.max_risk_per_trade, config.max_daily_loss) == (.20, .005, .02)
                 and type(state["running"]) is bool and type(state["paused"]) is bool
                 and type(state["kill_level"]) is int and state["kill_level"] in (0, 1, 2)
                 and data_hash(state["config"]) == data_hash(config.public()))
    except (KeyError, TypeError, AttributeError):
        valid = False
    if not valid:
        _fail("CONFIGURATION_INVALID")


def _options(options):
    if type(options) is not dict or set(options) != _OPTIONS:
        _fail("OPTIONS_INVALID")
    return dict(options)


def _record_maps(rows):
    """Keep SQL record IDs authoritative; unrelated lifecycle kinds stay untouched."""
    if type(rows) is not dict:
        _fail("RECORDS_INVALID")
    checked = {}
    for kind in _RECORD_KINDS:
        values = rows.get(kind, {})
        if type(values) is not dict:
            _fail("RECORDS_INVALID")
        for key, row in values.items():
            if type(key) is not str or type(row) is not dict:
                _fail("RECORD_KEY_INVALID")
            expected = ("SOXL" if kind == "positions" else
                        str(row.get("symbol")) + ":" + str(row.get("time")) if kind == "bars" else row.get("id"))
            if key != expected:
                _fail("RECORD_KEY_INVALID")
        checked[kind] = values
    return checked


def _account_records(state, rows, *, bars=True, historical_bars=None):
    for kind in ("orders", "fills", "trades"):
        if rows[kind] != _indexed(state[kind]):
            _fail("ACCOUNT_RECORD_MISMATCH")
    if rows["positions"] != {"SOXL": state["position"]}:
        _fail("ACCOUNT_RECORD_MISMATCH")
    expected_bars = {**(historical_bars or {}),
                     **{bar["symbol"] + ":" + bar["time"]: bar for bar in state.get("history", [])}}
    if bars and rows["bars"] != expected_bars:
        _fail("PREFIX_RECORD_MISMATCH")


def _read_records(store):
    return {kind: _stored_records(store, kind, position=kind == "positions") for kind in _RECORD_KINDS}


def _sources(options, cutoff):
    loaded = load_inputs(options["inputs_base"], options["inputs_id"],
                         history_base=options["history_base"], actions_base=options["actions_base"], as_of=cutoff)
    context = loaded.context()
    binding = dict(id=loaded.archive_id, version=VERSION,
                   context_sha256=context.sha256, descriptor=loaded.descriptor())
    return context, binding


def _runtime(inputs_id, context, gate, prefixes, cutoff, previous=None):
    result = dict(version=VERSION, inputs_archive_id=inputs_id,
                context_sha256=context.sha256, action_checkpoint=gate.checkpoint(),
                prefix_head=prefixes[-1]["id"] if prefixes else None,
                prefix_count=len(prefixes), last_event_at=iso(cutoff))
    if previous and previous["version"] == ROLLOVER_VERSION:
        result.update(version=ROLLOVER_VERSION, closed_sessions=deepcopy(previous["closed_sessions"]),
                      decision_not_before=previous["decision_not_before"])
    return result


def _immutable(inputs_id, binding, gate, prefixes):
    return {INPUT_KIND: {inputs_id: binding}, ACTION_KIND: _indexed(gate.records()),
            PREFIX_KIND: _indexed(prefixes), CLOSE_KIND: {}}


def _save_rows(state, immutable):
    rows = [(kind, key, value) for kind, values in immutable.items() for key, value in values.items()]
    for kind in ("orders", "fills", "trades"):
        rows.extend((kind, item["id"], item) for item in state[kind])
    rows.extend(("bars", bar["symbol"] + ":" + bar["time"], bar) for bar in state.get("history", []))
    rows.extend(("risk_events" if item["category"] == "RISK" else "system_events", item["id"], item)
                for item in state["logs"])
    if state.get("signal"):
        rows.append(("strategy_signals", state["signal"]["timestamp"], state["signal"]))
    if state["equity_curve"]:
        rows.append(("account_snapshots", state["equity_curve"][-1]["time"], state["equity_curve"][-1]))
    rows.append(("positions", "SOXL", state["position"]))
    return rows


def _pristine(state, rows):
    if (state.get("noise_runtime") is not None or state.get("noise_area") is not None
            or any(rows.get(kind) for kind in _KINDS)
            or any(state[name] for name in ("orders", "fills", "trades"))
            or state["position"]["quantity"] or state.get("history") or state.get("bars")
            or state["day"] is not None or state["daily_entries"] or state.get("paper_exit_intent")):
        _fail("PRISTINE_LEDGER_REQUIRED")


class _SingleBundle:
    """Shared read-only raw evidence rederivation for session and profile preflight."""

    def __init__(self, state, config, rows, options, cutoff, *, historical=False):
        _configuration(state, config)
        options = _options(options)
        self.s = deepcopy(state)
        checked = _record_maps(deepcopy(rows))
        _account_records(self.s, checked, bars=not historical)
        self._historical = historical
        self._stored = {kind: checked[kind] for kind in _KINDS}
        self._history_base = options["history_base"]
        self._actions_base = options["actions_base"]
        self._inputs_id = options["inputs_id"]
        self.context, self._input = _sources(options, cutoff)
        runtime = self.s.get("noise_runtime")
        if (type(runtime) is not dict or set(runtime) != _RUNTIME_KEYS
                or runtime["version"] != VERSION or runtime["inputs_archive_id"] != self._inputs_id
                or runtime["context_sha256"] != self.context.sha256
                or _time(runtime["last_event_at"]) > cutoff or "noise_area" not in self.s):
            _fail("STATE_BINDING_INVALID")
        if self._stored[INPUT_KIND] != {self._inputs_id: self._input}:
            _fail("INPUT_BINDING_INVALID")
        point = runtime["action_checkpoint"]
        if (type(point) is not dict or set(point) != {"context_sha256", "head", "count"}
                or point["context_sha256"] != self.context.sha256):
            _fail("CHECKPOINT_INVALID")
        nodes = _chain(self._stored[ACTION_KIND], point["head"], point["count"])
        self.gate = NoiseActionGate(self.context, actions_base=self._actions_base, as_of=cutoff, records=nodes,
                                    expected_head=point["head"], expected_count=point["count"])
        if _time(nodes[-1]["evaluated_at"]) > _time(runtime["last_event_at"]):
            _fail("STATE_BINDING_INVALID")
        self._prefixes, self._bars = [], []
        self._restore_prefixes(runtime, cutoff)
        _account_records(self.s, checked)
        validate_noise_state(SimpleNamespace(s=self.s, c=config), self.context)

    @property
    def binding(self):
        return dict(inputs_archive_id=self._inputs_id, context_sha256=self.context.sha256, day=self.context.day)

    def _prefix(self, archive_id, cutoff, parent):
        report = load_toss_history(self._history_base, archive_id, as_of=cutoff).report()
        start, end, receipt = (_time(report[key]) for key in ("start", "before", "received_at"))
        if (report["symbol"] != self.context.symbol or report["interval"] != "1m"
                or report["price_basis"] != BASIS or report["complete"] is not True
                or start != self.context.opening + timedelta(minutes=1)
                or not start <= end <= self.context.closing or not end <= receipt <= cutoff
                or len(report["sessions"]) != 1 or report["sessions"][0]["day"] != self.context.day):
            _fail("PREFIX_ARCHIVE_INVALID")
        bars = [Bar(**value) for value in report["rows"]]
        # Validates exact regular minute ends/OHLC and all context receipt bounds.
        self.context.row(bars, as_of=cutoff, interval=1)
        node = dict(version=VERSION, parent_id=parent, context_sha256=self.context.sha256,
            archive_id=archive_id, source_received_at=iso(receipt), evaluated_at=iso(cutoff),
            count=len(bars), interval=1, prefix_sha256=data_hash([bar.dict() for bar in bars]))
        node["id"] = data_hash(node)
        return bars, node

    def _restore_prefixes(self, runtime, cutoff):
        records = _chain(self._stored[PREFIX_KIND], runtime["prefix_head"], runtime["prefix_count"])
        if len(records) > MAX_PREFIX_RECORDS:
            _fail("PREFIX_LIMIT")
        previous = None
        for node in records:
            at = _time(node["evaluated_at"])
            if at > cutoff or at > _time(runtime["last_event_at"]) or previous is not None and at < previous:
                _fail("PREFIX_TIME_INVALID")
            bars, derived = self._prefix(node["archive_id"], at, self._prefixes[-1]["id"] if self._prefixes else None)
            if node != derived or self._bars and [b.dict() for b in bars[:len(self._bars)]] != [b.dict() for b in self._bars]:
                _fail("PREFIX_DERIVATION_MISMATCH")
            self._bars, previous = bars, at
            self._prefixes.append(node)
        if self._historical:
            self.s["history"] = [bar.dict() for bar in self._bars]
            self.s["bars"] = self.s["history"][-400:]
        self._prefix_ledger()

    def _prefix_ledger(self):
        raw = [bar.dict() for bar in self._bars]
        n = self.s["noise_area"]
        if (self.s.get("history") != raw or self.s.get("bars") != raw[-400:]
                or n["prefix_count"] != len(raw)):
            _fail("PREFIX_LEDGER_MISMATCH")
        if raw and (n["prefix_sha256"] != data_hash(raw) or n["prefix_interval"] != 1):
            _fail("PREFIX_LEDGER_MISMATCH")



_V2_KEYS = _RUNTIME_KEYS | {"closed_sessions", "decision_not_before"}
_CLOSE_KEYS = {"id", "version", "parent_id", "profile_id", "sealed_at", "from_binding", "to_binding",
               "from_runtime", "to_initial_action_checkpoint", "closed_account", "carry_account_sha256"}
_CLOSE_ACCOUNT = {"cash", "fees", "realized", "position", "day", "day_start_equity", "daily_entries",
                  "daily_halted", "consecutive_losses", "paper_exit_intent", "noise_area"}
_CLOSE_ACCOUNT |= {kind + suffix for kind in ("orders", "fills", "trades") for suffix in ("_count", "_sha256")}
_CARRY = ("initial_capital", "cash", "fees", "realized", "position", "orders", "fills", "trades")


def _point(rows):
    return {"head": rows[-1]["id"] if rows else None, "count": len(rows)}


def _base_runtime(runtime):
    if type(runtime) is not dict:
        _fail("STATE_BINDING_INVALID")
    if runtime.get("version") == VERSION and set(runtime) == _RUNTIME_KEYS:
        return deepcopy(runtime)
    if runtime.get("version") != ROLLOVER_VERSION or set(runtime) != _V2_KEYS:
        _fail("STATE_BINDING_INVALID")
    _time(runtime["decision_not_before"])
    result = {key: deepcopy(runtime[key]) for key in _RUNTIME_KEYS}
    result["version"] = VERSION
    return result


def _binding(context, inputs_id):
    return {"inputs_archive_id": inputs_id, "context_sha256": context.sha256, "day": context.day}


def _carry(state):
    return data_hash({key: state[key] for key in _CARRY})


def _flat(state):
    if (state["position"]["quantity"] or state.get("paper_exit_intent")
            or any(order["status"] in ACTIVE for order in state["orders"])):
        _fail("UNFINISHED_SESSION")


def _closed_state(current, closed):
    if type(closed) is not dict or set(closed) != _CLOSE_ACCOUNT:
        _fail("CLOSED_ACCOUNT_INVALID")
    result = deepcopy(current)
    for key in _CLOSE_ACCOUNT - {kind + suffix for kind in ("orders", "fills", "trades")
                                for suffix in ("_count", "_sha256")}:
        result[key] = deepcopy(closed[key])
    for kind in ("orders", "fills", "trades"):
        count = closed[kind + "_count"]
        if type(count) is not int or not 0 <= count <= len(current[kind]):
            _fail("CLOSED_ACCOUNT_INVALID")
        result[kind] = deepcopy(current[kind][:count])
        if data_hash(result[kind]) != closed[kind + "_sha256"]:
            _fail("CLOSED_ACCOUNT_CHANGED")
    _flat(result)
    # The profile proves the full fill/trade accounting. Also rederive each
    # historical prefix's monetary totals instead of trusting a closing hash.
    try:
        cash = Decimal(str(current["initial_capital"]))
        fees = Decimal(0)
        for fill in result["fills"]:
            notional = Decimal(str(fill["price"])) * fill["quantity"]
            fee = Decimal(str(fill["fees"]))
            cash += -notional - fee if fill["side"] == "BUY" else notional - fee
            fees += fee
        realized = sum((Decimal(str(trade["net_pnl"])) for trade in result["trades"]), Decimal(0))
        for name, expected in (("cash", cash), ("fees", fees), ("realized", realized)):
            actual = Decimal(str(result[name]))
            if not actual.is_finite() or not expected.is_finite() or abs(actual - expected) > Decimal("0.000001"):
                _fail("CLOSED_ACCOUNT_INVALID")
        if result["position"]["average_price"] or result["position"]["entry_fees"] or result["position"]["entry_time"]:
            _fail("CLOSED_ACCOUNT_INVALID")
    except (InvalidOperation, TypeError, KeyError):
        _fail("CLOSED_ACCOUNT_INVALID")
    return result


def _context_rows(all_rows, context, inputs_id, state):
    selected = {kind: {} for kind in _RECORD_KINDS}
    selected[INPUT_KIND] = {inputs_id: all_rows[INPUT_KIND][inputs_id]}
    for kind in (ACTION_KIND, PREFIX_KIND):
        selected[kind] = {key: row for key, row in all_rows[kind].items()
                          if row.get("context_sha256") == context.sha256}
    for kind in ("orders", "fills", "trades"):
        selected[kind] = _indexed(state[kind])
    selected["positions"] = {"SOXL": state["position"]}
    selected["bars"] = {key: row for key, row in all_rows["bars"].items()
                        if _time(row["time"]).astimezone(NY).date().isoformat() == context.day}
    return selected


def _order_contexts(state, contexts, fences):
    known = {context.sha256: (context, fence) for context, fence in zip(contexts, fences)}
    orders = {}
    for order in state["orders"]:
        pair = known.get(order.get("noise_context_sha256"))
        if pair is None:
            _fail("ORDER_CONTEXT_INVALID")
        context, fence = pair
        created = _time(order["created"])
        if created < context.opening:
            _fail("ORDER_CONTEXT_INVALID")
        if order["side"] == "BUY":
            prefix = "noise:" + context.sha256 + ":"
            key = order["client_order_id"]
            if not key.startswith(prefix):
                _fail("ORDER_CONTEXT_INVALID")
            signal = _time(key[len(prefix):])
            minutes = (signal - context.opening).total_seconds() / 60
            if (key != prefix + iso(signal) or not 0 < minutes <= (context.closing - context.opening).total_seconds() / 60
                    or minutes % 5 or not signal <= created < context.closing
                    or fence is not None and signal <= _time(fence)
                    or type(order.get("strategy_signal")) is not dict
                    or order["strategy_signal"].get("timestamp") != iso(signal)):
                _fail("ORDER_DECISION_FENCE_INVALID")
        orders[order["id"]] = context
    for fill in state["fills"]:
        context = orders[fill["order_id"]]
        if not context.opening <= _time(fill["time"]) < context.closing:
            _fail("FILL_CONTEXT_INVALID")


def _catalog_context(bundle, *, closed_at=None):
    return {"binding": bundle.binding, "action_checkpoint": bundle.gate.checkpoint(),
            "action_records": bundle.gate.records(), "prefix_checkpoint": _point(bundle._prefixes),
            "closed_at": closed_at}


class _NoiseBundle(_SingleBundle):
    """Revalidate every sealed context and its retained evidence before the active day."""

    def __init__(self, state, config, rows, options, cutoff):
        _configuration(state, config)
        options = _options(options)
        checked = _record_maps(deepcopy(rows))
        _account_records(state, checked, bars=False)
        runtime = state.get("noise_runtime")
        base_runtime = _base_runtime(runtime)
        if runtime["version"] == VERSION:
            if checked[CLOSE_KIND]:
                _fail("CLOSE_CHECKPOINT_INVALID")
            super().__init__(state, config, checked, options, cutoff)
            self._closed_rows, self._historical_bars = [], {}
            self._catalog_contexts = [_catalog_context(self)]
            self._contexts, self._fences = [self.context], [None]
            _order_contexts(state, self._contexts, self._fences)
            return
        point = runtime["closed_sessions"]
        if type(point) is not dict or set(point) != {"head", "count"}:
            _fail("CLOSE_CHECKPOINT_INVALID")
        closes = _chain(checked[CLOSE_KIND], point["head"], point["count"])
        if not 1 <= len(closes) <= MAX_CLOSED_SESSIONS:
            _fail("CLOSE_LIMIT")
        previous_binding, previous_at = None, None
        contexts, context_objects, consumed = [], [], {kind: set() for kind in _KINDS}
        historical_bars, previous_counts = {}, (0, 0, 0)
        for index, close in enumerate(closes):
            if (type(close) is not dict or set(close) != _CLOSE_KEYS or close["version"] != CLOSE_VERSION
                    or close["id"] != data_hash({key: value for key, value in close.items() if key != "id"})
                    or close["profile_id"] != state.get("paper_profile_id")):
                _fail("CLOSE_RECORD_INVALID")
            sealed = _time(close["sealed_at"])
            if (iso(sealed) != close["sealed_at"] or sealed > cutoff
                    or previous_at is not None and sealed <= previous_at
                    or previous_binding is not None and close["from_binding"] != previous_binding):
                _fail("CLOSE_SEQUENCE_INVALID")
            old_runtime = close["from_runtime"]
            old_base = _base_runtime(old_runtime)
            if (index == 0 and old_runtime["version"] != VERSION
                    or index and (old_runtime["version"] != ROLLOVER_VERSION
                                  or old_runtime["closed_sessions"] != _point(closes[:index])
                                  or old_runtime["decision_not_before"] != closes[index - 1]["sealed_at"])):
                _fail("CLOSE_CHECKPOINT_INVALID")
            if _time(old_runtime["last_event_at"]) > sealed:
                _fail("CLOSE_SEQUENCE_INVALID")
            old_id = old_base["inputs_archive_id"]
            old_options = {**options, "inputs_id": old_id}
            old_context, _ = _sources(old_options, sealed)
            if (sealed < old_context.closing or close["from_binding"] != _binding(old_context, old_id)
                    or previous_at is not None and old_context.day <= contexts[-1]["binding"]["day"]):
                _fail("CLOSE_BINDING_INVALID")
            closed_state = _closed_state(state, close["closed_account"])
            if _carry(closed_state) != close["carry_account_sha256"]:
                _fail("CLOSED_ACCOUNT_INVALID")
            counts = tuple(len(closed_state[kind]) for kind in ("orders", "fills", "trades"))
            if any(new < old for new, old in zip(counts, previous_counts)):
                _fail("CLOSED_ACCOUNT_INVALID")
            previous_counts = counts
            closed_state["noise_runtime"] = old_base
            selected = _context_rows(checked, old_context, old_id, closed_state)
            old = _SingleBundle(closed_state, config, selected, old_options, sealed, historical=True)
            contexts.append(_catalog_context(old, closed_at=close["sealed_at"]))
            context_objects.append(old_context)
            for kind in (INPUT_KIND, ACTION_KIND, PREFIX_KIND):
                if consumed[kind] & set(selected[kind]):
                    _fail("CLOSE_BINDING_INVALID")
                consumed[kind].update(selected[kind])
            historical_bars.update(selected["bars"])
            previous_binding, previous_at = close["to_binding"], sealed
        current_context, _ = _sources(options, cutoff)
        if (previous_binding != _binding(current_context, options["inputs_id"])
                or current_context.day <= contexts[-1]["binding"]["day"]
                or runtime["decision_not_before"] != closes[-1]["sealed_at"]
                or _time(runtime["last_event_at"]) < previous_at):
            _fail("CLOSE_BINDING_INVALID")
        current = deepcopy(state)
        current["noise_runtime"] = base_runtime
        selected = _context_rows(checked, current_context, options["inputs_id"], current)
        super().__init__(current, config, selected, options, cutoff)
        self.s["noise_runtime"] = deepcopy(runtime)
        contexts.append(_catalog_context(self))
        context_objects.append(current_context)
        for kind in (INPUT_KIND, ACTION_KIND, PREFIX_KIND):
            consumed[kind].update(selected[kind])
            if consumed[kind] != set(checked[kind]):
                _fail("ORPHAN_EVIDENCE")
        for index, close in enumerate(closes):
            following = contexts[index + 1]
            first = following["action_records"][0]
            sealed = _time(close["sealed_at"])
            next_context = context_objects[index + 1]
            if (next_context.day != sealed.astimezone(NY).date().isoformat()
                    or not next_context.opening <= sealed < next_context.closing
                    or first["reason"] != "ACTION_OBSERVATION_READY" or first["review_required"] is not False
                    or _time(first["valid_until"]) < sealed
                    or close["to_initial_action_checkpoint"] != {"context_sha256": following["binding"]["context_sha256"],
                                                         "head": first["id"], "count": 1}
                    or first["evaluated_at"] != close["sealed_at"]):
                _fail("CLOSE_GATE_INVALID")
        _order_contexts(state, context_objects, [None, *(close["sealed_at"] for close in closes)])
        _account_records(state, checked, historical_bars=historical_bars)
        self._closed_rows, self._historical_bars = closes, historical_bars
        self._catalog_contexts = contexts
        self._contexts, self._fences = context_objects, [None, *(close["sealed_at"] for close in closes)]
        self._stored = {kind: checked[kind] for kind in _KINDS}

    def catalog(self):
        return deepcopy({"binding": self.binding, "closed_sessions": _point(self._closed_rows),
                         "close_records": self._closed_rows,
                         "contexts": [*self._catalog_contexts[:-1], _catalog_context(self)]})


def validate_noise_catalog(state, config, rows, options, as_of):
    """Read-only verified context/chain catalog for per-boot historical binding checks."""
    return _NoiseBundle(state, config, rows, options, _time(as_of)).catalog()


def prepare_noise_rollover(state, config, rows, options, *, next_inputs_id, as_of):
    """Prepare one flat day transition; never open Store, fund, or touch lifecycle rows.

    The profile runtime must independently prove CLEAN ownership, no pending
    commands and the full financial ledger, then compare-and-save these records
    once while retaining the same writer lock. All caller arguments stay intact.
    """
    cutoff = _time(as_of)
    old = _NoiseBundle(state, config, rows, options, cutoff)
    _flat(state)
    if (state["running"] is not False or state["paused"] is not True
            or state.get("worker_status") not in {"INITIALIZED", "STOPPED"}
            or state.get("ws_status") != "DISCONNECTED" or state.get("reconciled") is not False
            or state["cash"] <= 0):
        _fail("ROLLOVER_STOP_REQUIRED")
    if len(old._closed_rows) >= MAX_CLOSED_SESSIONS:
        _fail("CLOSE_LIMIT")
    next_options = {**_options(options), "inputs_id": next_inputs_id}
    context, binding = _sources(next_options, cutoff)
    if (context.day <= old.context.day or context.day != cutoff.astimezone(NY).date().isoformat()
            or cutoff < old.context.closing or not context.opening <= cutoff < context.closing):
        _fail("ROLLOVER_DAY_INVALID")
    gate = NoiseActionGate(context, actions_base=options["actions_base"], as_of=cutoff)
    if not gate.status(as_of=cutoff)["entry_ready"]:
        _fail("ROLLOVER_ACTIONS_REQUIRED")
    candidate = deepcopy(state)
    closed = {key: deepcopy(state.get(key) if key == "paper_exit_intent" else state[key]) for key in _CLOSE_ACCOUNT
              if key not in {kind + suffix for kind in ("orders", "fills", "trades") for suffix in ("_count", "_sha256")}}
    for kind in ("orders", "fills", "trades"):
        closed[kind + "_count"], closed[kind + "_sha256"] = len(state[kind]), data_hash(state[kind])
    target = _binding(context, next_inputs_id)
    close = dict(version=CLOSE_VERSION, parent_id=_point(old._closed_rows)["head"],
                 profile_id=state.get("paper_profile_id"), sealed_at=iso(cutoff),
                 from_binding=old.binding, to_binding=target, from_runtime=deepcopy(state["noise_runtime"]),
                 to_initial_action_checkpoint=gate.checkpoint(), closed_account=closed,
                 carry_account_sha256=_carry(state))
    close["id"] = data_hash(close)
    portfolio = PaperPortfolio(config, candidate, observe_directional=False)
    controller = NoiseAreaPaper(portfolio, old.context)
    controller.advance_session(context)
    candidate.update(history=[], bars=[], signal=None, quotes={}, last_tick=None, market_time=None,
                     worker_status="STOPPED", entry_history={"ready": False, "reason": "NEW_NOISE_SESSION"})
    candidate.pop("noise_status", None)
    candidate["noise_runtime"] = _runtime(next_inputs_id, context, gate, [], cutoff)
    candidate["noise_runtime"].update(version=ROLLOVER_VERSION,
        closed_sessions=_point([*old._closed_rows, close]), decision_not_before=iso(cutoff))
    if _carry(candidate) != _carry(state):
        _fail("ROLLOVER_ACCOUNT_CHANGED")
    merged = _record_maps(deepcopy(rows))
    incoming = _immutable(next_inputs_id, binding, gate, [])
    incoming[CLOSE_KIND][close["id"]] = close
    for kind in _KINDS:
        for key, value in incoming[kind].items():
            if key in merged[kind] and merged[kind][key] != value:
                _fail("IMMUTABLE_RECORD_CHANGED")
            merged[kind][key] = value
    # The complete raw/account/close proof precedes any caller-owned write.
    validate_noise_catalog(candidate, config, merged, next_options, cutoff)
    records = [(kind, key, deepcopy(value)) for kind in _RECORD_KINDS
               for key, value in merged[kind].items()]
    return candidate, records, target


def validate_noise_bundle(state, config, rows, options, as_of):
    """Validate copies before opening Store; return the verified engine binding.

    rows is the read-only SQLite snapshot {kind: {SQL_id: decoded_payload}}.
    options has exactly inputs_base, inputs_id, history_base and actions_base.
    This verifies Noise records/raw evidence; generic accounting, lifecycle and
    exclusive profile ownership checks remain the profile runtime's responsibility.
    No Store is constructed and caller state/records are never mutated.
    """
    return _NoiseBundle(state, config, rows, options, _time(as_of)).binding


def prepare_noise_initial_state(state, config, options, as_of):
    """Return (copied_state, record_tuples) for the first atomic funding save.

    The caller supplies an already funded pristine state and its PAPER controls.
    This adds no capital, does not change those controls, and opens no Store.
    Save these rows together with the profile/runtime/PAPER_ONLY marker rows.
    """
    _configuration(state, config)
    options = _options(options)
    cutoff = _time(as_of)
    candidate = deepcopy(state)
    _pristine(candidate, {})
    context, binding = _sources(options, cutoff)
    gate = NoiseActionGate(context, actions_base=options["actions_base"], as_of=cutoff)
    portfolio = PaperPortfolio(config, candidate, observe_directional=False)
    NoiseAreaPaper(portfolio, context)
    candidate["history"], candidate["bars"] = [], []
    candidate["noise_runtime"] = _runtime(options["inputs_id"], context, gate, [], cutoff)
    immutable = _immutable(options["inputs_id"], binding, gate, [])
    return candidate, deepcopy(_save_rows(candidate, immutable))


class NoisePaperSession(_NoiseBundle):
    """Single-writer adapter; all readiness arguments describe external inputs.

    Action freshness is ANDed with external entry readiness at each event.
    connected/quote validity remain separate so expired action evidence cannot
    suppress an otherwise executable protective SELL. Prefixes are complete
    opening-to-current 1-minute raw archives, consumed once at decision time.
    """

    def __init__(self, portfolio, store, *, inputs_base, inputs_id, history_base,
                 actions_base, as_of, initialize=False):
        if (type(portfolio) is not PaperPortfolio or type(store) is not Store
                or type(initialize) is not bool or portfolio.observe_directional):
            _fail("CONFIGURATION_INVALID")
        _configuration(portfolio.s, portfolio.c)
        options = dict(inputs_base=inputs_base, inputs_id=inputs_id,
                       history_base=history_base, actions_base=actions_base)
        cutoff = _time(as_of)
        durable = store.load()
        if _account(durable) != _account(portfolio.s):
            _fail("LEDGER_CHANGED")
        rows = _read_records(store)
        _account_records(durable, rows, bars=False)
        self.p, self.s, self.store = portfolio, portfolio.s, store
        self._poisoned = False
        self._durable_account = _account(durable)
        self._configuration = data_hash(portfolio.c.public())
        if initialize:
            _pristine(self.s, rows)
            candidate, prepared = prepare_noise_initial_state(self.s, portfolio.c, options, cutoff)
            prepared_rows = {kind: {} for kind in _RECORD_KINDS}
            for kind, key, value in prepared:
                prepared_rows.setdefault(kind, {})[key] = value
            bundle = _NoiseBundle(candidate, portfolio.c, prepared_rows, options, cutoff)
        else:
            bundle = _NoiseBundle(self.s, portfolio.c, rows, options, cutoff)
        for name in ("context", "_input", "_inputs_id", "_history_base", "_actions_base", "gate", "_bars", "_prefixes",
                     "_closed_rows", "_historical_bars", "_catalog_contexts", "_contexts", "_fences"):
            setattr(self, name, getattr(bundle, name))
        self._stored = {kind: rows[kind] for kind in _KINDS}
        if initialize:
            try:
                self.s.clear()
                self.s.update(candidate)
                self.controller = NoiseAreaPaper(portfolio, self.context)
                self._commit(cutoff)
            except BaseException:
                self._poisoned = True
                raise
        else:
            self.controller = NoiseAreaPaper(portfolio, self.context)

    def _check(self, cutoff, entry_ready):
        if self._poisoned:
            _fail("FATAL")
        if (self.p.s is not self.s or data_hash(self.p.c.public()) != self._configuration
                or data_hash(self.s["config"]) != self._configuration
                or self.s["enabled_strategies"] != ["noise_area"]
                or self.s["directional_migrated"] is not True or type(entry_ready) is not bool):
            _fail("BINDING_INVALID")
        if cutoff < _time(self.s["noise_runtime"]["last_event_at"]):
            _fail("TIME_REGRESSION")
        return entry_ready and self.gate.status(as_of=cutoff)["entry_ready"]

    def _event(self, cutoff, entry_ready, operation):
        try:
            allowed = self._check(cutoff, entry_ready)
            changed = operation(allowed)
            if changed:
                self._commit(cutoff)
            return changed
        except BaseException:
            self._poisoned = True
            raise

    def _commit(self, cutoff, command=None):
        # Cooperative profile lock owns this Store. Detect stale local writers
        # and changed immutable evidence instead of overwriting their state.
        durable = self.store.load()
        if _account(durable) != self._durable_account:
            _fail("LEDGER_CHANGED")
        rows = _read_records(self.store)
        _account_records(durable, rows, historical_bars=self._historical_bars)
        for kind in _KINDS:
            if rows[kind] != self._stored[kind]:
                _fail("IMMUTABLE_RECORD_CHANGED")
        _configuration(self.s, self.p.c)
        self.controller._binding()
        self._prefix_ledger()
        _order_contexts(self.s, self._contexts, self._fences)
        self.s["noise_runtime"] = _runtime(self._inputs_id, self.context, self.gate, self._prefixes, cutoff, self.s["noise_runtime"])
        validate_noise_state(self.p, self.context)
        self.s["heartbeat"] = iso(utcnow())
        immutable = deepcopy(self._stored)
        fresh = _immutable(self._inputs_id, self._input, self.gate, self._prefixes)
        for kind in _KINDS:
            immutable[kind].update(fresh[kind])
        self.store.save(self.s, _save_rows(self.s, immutable), command, strict_bars=True)
        self._durable_account = _account(self.s)
        self._stored = deepcopy(immutable)

    @staticmethod
    def _command(command):
        if command is not None and (type(command) is not tuple or len(command) != 3
                or type(command[0]) is not str or not command[0]
                or command[1] not in ("APPLIED", "FAILED") or type(command[2]) is not str):
            raise NoisePaperControlError("NOISE_SESSION_COMMAND_INVALID")

    def persist(self, as_of, command=None):
        """Save validated aggregate/health and optional command acknowledgement atomically."""
        self._command(command)
        try:
            cutoff = _time(as_of)
            self._check(cutoff, False)
            self._commit(cutoff, command)
            return True
        except BaseException:
            self._poisoned = True
            raise

    def control(self, action, *, as_of, level=None, command=None):
        """Apply PAPER controls. BUYs may cancel; SELLs and exit intent are preserved.

        Rejected command values do not mutate or poison the aggregate. The engine
        may persist a FAILED acknowledgement. Validation/storage failures remain
        fatal, and must never be caught as an ordinary rejected command.
        """
        if self._poisoned:
            _fail("FATAL")
        self._command(command)
        if type(action) is not str or action not in _CONTROLS:
            raise NoisePaperControlError("NOISE_SESSION_CONTROL_UNSUPPORTED")
        if action == "kill":
            level = 2 if level is None else level
            if type(level) is not int or level not in (1, 2):
                raise NoisePaperControlError("NOISE_SESSION_KILL_LEVEL_UNSUPPORTED")
        elif level is not None:
            raise NoisePaperControlError("NOISE_SESSION_CONTROL_LEVEL_INVALID")
        if action == "resume" and self.s["kill_level"]:
            raise NoisePaperControlError("RESET_KILL_FIRST")
        try:
            cutoff = _time(as_of)
            self._check(cutoff, False)
            self.controller._binding()
            if action == "start":
                self.s["running"] = True
            elif action == "stop":
                self.s["running"] = False
            elif action == "pause":
                self.s["paused"] = True
            elif action == "resume":
                self.s["paused"] = False
            elif action == "kill":
                self.s["kill_level"], self.s["paused"] = level, True
            elif action == "reset_kill":
                self.s["kill_level"], self.s["paused"] = 0, True
            if action in {"stop", "pause", "cancel", "kill", "reset_kill"}:
                self.controller._cancel_buys()
            log(self.s, "SYSTEM", "Control applied: " + action, iso(cutoff))
            self._commit(cutoff, command)
            return True
        except BaseException:
            self._poisoned = True
            raise

    def on_prefix(self, archive_id, *, received_at, entry_ready):
        cutoff = _time(received_at)

        def apply(allowed):
            bars, node = self._prefix(archive_id, cutoff, self._prefixes[-1]["id"] if self._prefixes else None)
            novel = not self._prefixes or archive_id != self._prefixes[-1]["archive_id"]
            if novel and len(self._prefixes) >= MAX_PREFIX_RECORDS:
                _fail("PREFIX_LIMIT")
            fence = self.s["noise_runtime"].get("decision_not_before")
            if fence is not None:
                row = self.context.row(bars, as_of=cutoff, interval=1)
                allowed = allowed and row is not None and _time(row["bar"].time) > _time(fence)
            changed = self.controller.on_prefix(bars, received_at=cutoff, entry_ready=allowed, interval=1)
            if novel:
                self._prefixes.append(node)
            self._bars = bars
            self.s["history"] = [bar.dict() for bar in bars]
            self.s["bars"] = self.s["history"][-400:]
            return changed or novel

        return self._event(cutoff, entry_ready, apply)

    def on_trade(self, *, entry_ready, connected, **trade):
        cutoff = _time(trade["received_at"])
        return self._event(cutoff, entry_ready, lambda allowed: self.controller.on_trade(
            **trade, connected=connected, entry_ready=allowed))

    def sweep(self, now, *, entry_ready):
        cutoff = _time(now)
        return self._event(cutoff, entry_ready, lambda allowed: self.controller.sweep(cutoff, entry_ready=allowed))

    def refresh_actions(self, archive_id, *, as_of, entry_ready):
        cutoff = _time(as_of)

        def apply(_):
            changed = self.gate.refresh(archive_id, as_of=cutoff)
            allowed = entry_ready and self.gate.status(as_of=cutoff)["entry_ready"]
            return self.controller.sweep(cutoff, entry_ready=allowed) or changed

        return self._event(cutoff, entry_ready, apply)

    def actions_failed(self, *, as_of, code="ACTION_REFRESH_FAILED"):
        cutoff = _time(as_of)

        def apply(_):
            changed = self.gate.failed(as_of=cutoff, code=code)
            return self.controller.sweep(cutoff, entry_ready=False) or changed

        return self._event(cutoff, False, apply)

    def status(self, *, as_of):
        """Action-observation status only; this never grants full entry permission."""
        if self._poisoned:
            _fail("FATAL")
        return self.gate.status(as_of=as_of)
