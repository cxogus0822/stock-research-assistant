"""Offline hypothetical risk probes, never strategy returns or an exact engine replay.

Only ``run_probes`` is public execution API. It starts a separate, network-disabled
Python process; no broker, live engine, database, or worker constructor is called.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import subprocess
import sys
from contextlib import ExitStack
from unittest.mock import patch

from backend.app.config import Settings
from backend.app.domain import iso, timestamp
from backend.app.market_journal import ALLOWED_SYMBOLS, REJECTIONS, STATUSES, sanitize_message

VERSION = 1
MAX_INPUT_BYTES = 16 * 1024 * 1024 + 1024  # JSON-list overhead over bounded JSONL prefix.
SCENARIOS = ("fixed", "trailing")


class ProbeError(ValueError):
    """A bounded, non-sensitive offline probe failure."""


def _settings(policy):
    # model_construct never invokes BaseSettings sources, including OS env or .env.
    # All values come from code defaults, followed by these fixed safe overrides.
    defaults = {name: field.get_default(call_default_factory=True)
                for name, field in Settings.model_fields.items()}
    defaults.update(dry_run=True, data_source="toss", database_url="sqlite:///:memory:",
                    initial_capital=739.12, toss_client_id="", toss_client_secret="",
                    toss_account_seq="", symbols=("SOXL",), paper_execution_mode="MARKET",
                    paper_exit_policy=policy)
    # Credential defaults remain their declared SecretStr type, but contain nothing.
    from pydantic import SecretStr

    defaults["toss_client_id"] = SecretStr("")
    defaults["toss_client_secret"] = SecretStr("")
    return Settings.model_construct(**defaults)


def probe_protocol():
    """Serializable fixed assumptions, suitable for archiving before execution."""
    return {
        "version": VERSION,
        "kind": "HYPOTHETICAL_OBSERVED_PAPER_RISK_PROBE",
        "scenarios": [{"name": policy, "settings": _settings(policy).public()} for policy in SCENARIOS],
        "seed": {"symbol": "SOXL", "quantity": 1, "initial_capital_usd": 739.12,
                 "entry": "First accepted positive-volume regular-session trade after CONNECTED with a preceding fresh quote",
                 "price": "Observed trade price; hypothetical allocation, not an executed buy",
                 "entry_fees_usd": 0, "entry_slippage_usd": 0,
                 "unaffordable": "Skip the scenario; do not select a later cheaper seed"},
        "calendar": "Local XNYS session substituted for absent broker calendar; hypothetical assumption",
        "reconciliation": "Assumed locally only after an observed CONNECTED marker; no account reconciliation",
        "clock": "Callback received_at is the scenario processing clock, not measured runtime processing time",
        "sweeps": "Only at recorded arrivals; no invented timer events in quiet intervals",
        "reset": "Every status marker, rejected row, or arrival gap >30s clears depth/flow and cancels paper orders; exit intent survives",
        "duplicates": "Runtime conservative exact timestamp/price/volume suppression; no trade IDs, not proof of duplicate trades",
        "daily_basis": "739.12 USD on hypothetical seed day only; no invented later-day account baseline",
        "selection": "Both fixed scenarios; no winner, return ranking, or outcome-based threshold changes",
        "limitations": [
            "Normalized callback prefix may omit market events and is not a complete market feed.",
            "No REST bars, actual strategy entries, original holdings, broker calendar, or runtime queue delays are replayed.",
            "No real entry, broker execution, strategy return, or profitability is verified.",
            "One integer share cannot produce a fractional partial fill; insufficient observed volume can leave it unfilled.",
            "Unconfirmed price jumps stay quarantined because the prefix has no REST confirmation channel.",
        ],
    }


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def _validated_rows(rows):
    """Defend the local API boundary; hash-chain verification belongs to caller."""
    try:
        raw = _encode(list(rows))
        if len(raw) > MAX_INPUT_BYTES:
            raise ProbeError("PROBE_INPUT_TOO_LARGE")
        values = json.loads(raw)
        previous_at = previous_mono = None
        for expected, row in enumerate(values, 1):
            if type(row) is not dict or type(row.get("seq")) is not int or row["seq"] != expected:
                raise ValueError
            at = timestamp(row["received_at"])
            mono = row["monotonic_seconds"]
            if (type(mono) not in (int, float) or not math.isfinite(mono)
                    or previous_at is not None and (at < previous_at or mono < previous_mono)):
                raise ValueError
            kind = row.get("kind")
            if kind == "message":
                message = row["message"]
                if sanitize_message(message, ALLOWED_SYMBOLS) != message:
                    raise ValueError
                if timestamp(message["data"]["timestamp"]) > at:
                    raise ValueError  # Validated journals represent this as a rejected row.
            elif kind == "status":
                if row.get("status") not in STATUSES:
                    raise ValueError
            elif kind == "rejected":
                if row.get("code") not in REJECTIONS:
                    raise ValueError
            else:
                raise ValueError
            previous_at, previous_mono = at, mono
        return values, raw
    except ProbeError:
        raise
    except (TypeError, ValueError, KeyError, OverflowError, AttributeError):
        raise ProbeError("PROBE_INPUT_INVALID") from None


def _forbidden(*args, **kwargs):
    raise ProbeError("PROBE_EXTERNAL_ACCESS_FORBIDDEN")


def _offline_context(stack):
    # Import classes without constructing them, then forbid every external path.
    import socket
    import sqlite3

    import httpx

    import backend.app.engine as engine
    import backend.app.portfolio as portfolio

    for target in ("TossClient", "TossStream", "LiveEngine", "Store"):
        stack.enter_context(patch.object(engine, target, _forbidden))
    stack.enter_context(patch.object(Settings, "__init__", _forbidden))
    for owner, name in ((socket, "socket"), (socket, "create_connection"),
                        (httpx, "Client"), (httpx, "AsyncClient"), (sqlite3, "connect")):
        stack.enter_context(patch.object(owner, name, _forbidden))
    return engine, portfolio


def _scenario(rows, policy, engine_module, portfolio_module):
    from backend.app.market import NY, market_for_state, session
    from backend.app.microstructure import Microstructure
    from backend.app.orders import ACTIVE
    from backend.app.price_validation import PriceValidation

    c = _settings(policy)
    clock = [timestamp(rows[0]["received_at"]) if rows else timestamp("2026-09-23T13:30:00+00:00")]
    with ExitStack() as clocks:
        clocks.enter_context(patch.object(engine_module, "utcnow", lambda: clock[0]))
        clocks.enter_context(patch.object(portfolio_module, "utcnow", lambda: clock[0]))
        # Never call TradingEngine.__init__: it constructs real adapters.
        e = object.__new__(engine_module.TradingEngine)
        e.noise = e._noise_adapter = None
        e.c = c
        e.p = portfolio_module.PaperPortfolio(c, observe_directional=False)
        e.s, e.micro = e.p.s, Microstructure(c)
        e.price_validation = PriceValidation(e.s.setdefault("price_validation", {}), c.micro_quote_age_seconds)
        e.s.update(paused=True, running=True, reconciled=False, paper_exit_intent=None)
        e.s["strategy"] = "hypothetical_one_share_probe"
        e.history = {"SOXL": []}
        e.client = e.live = e.db = None
        e.persist = lambda *args, **kwargs: None  # In-memory only, not even a SQLite connection.
        report = {"name": policy, "seed_status": "NO_ELIGIBLE_SEED", "seed": None,
                  "triggers": [], "orders": [], "fills": [], "resets": []}
        active_trigger = None
        trigger_keys, order_meta = {}, {}
        quote_seq = None
        current = None
        accepted = False
        suppressed = 0
        old_on_trade, old_on_quote = e.micro.on_trade, e.micro.on_quote
        old_snapshot = e.micro.snapshot
        snapshot_cache = {}

        def cached_snapshot(now):
            # ws_message and sweeps ask repeatedly at the identical receipt clock.
            # Reuse only until any depth/flow mutation; never reuse across arrivals.
            if snapshot_cache.get("time") != now:
                snapshot_cache.update(time=now, value=old_snapshot(now))
            return copy.deepcopy(snapshot_cache["value"])

        def observe_quote(data, received):
            snapshot_cache.clear()
            return old_on_quote(data, received)

        e.micro.snapshot = cached_snapshot
        e.micro.on_quote = observe_quote

        def observe_acceptance(price, volume, event_time):
            nonlocal accepted, suppressed
            snapshot_cache.clear()
            duplicate = (iso(event_time), price, volume) in e.micro.seen_set
            accepted = old_on_trade(price, volume, event_time)
            suppressed += int(duplicate and not accepted)
            return accepted

        e.micro.on_trade = observe_acceptance

        def capture_trigger():
            nonlocal active_trigger
            intent = e.s.get("paper_exit_intent")
            if not intent:
                return
            key = (intent["created"], intent["reason"])
            if key not in trigger_keys:
                trigger = {"id": len(report["triggers"]) + 1, "seq": current["seq"],
                           "received_at": current["received_at"], **copy.deepcopy(intent)}
                report["triggers"].append(trigger)
                trigger_keys[key] = trigger
            active_trigger = trigger_keys[key]

        original_order = e.p.order

        def record_order(*args, **kwargs):
            capture_trigger()
            order = original_order(*args, **kwargs)
            if order:
                order_meta[order["id"]] = {
                    "id": len(order_meta) + 1, "seq": current["seq"],
                    "received_at": current["received_at"],
                    "trigger_id": active_trigger["id"] if active_trigger else None,
                }
            return order

        e.p.order = record_order

        def reset(reason):
            nonlocal quote_seq
            # Disable readiness before sweeping so a reset cannot submit an exit.
            e.s["last_tick"] = None
            snapshot_cache.clear()
            e.micro.reset()
            q = e.s["quotes"].get("SOXL", {})
            for key in ("bid", "ask", "quote_time"):
                q.pop(key, None)
            quote_seq = None
            e.paper_safety_sweep(clock[0])
            capture_trigger()
            e.p.cancel()
            report["resets"].append({"seq": current["seq"], "reason": reason,
                                     "received_at": current["received_at"]})

        prior = None
        for current in rows:
            clock[0] = timestamp(current["received_at"])
            accepted = False
            snapshot_cache.clear()
            # Monotonic receipt clocks mean these prints can never re-enter the
            # snapshot's inclusive trailing window. Direction/seen state is kept.
            while (e.micro.prints and
                   (clock[0] - timestamp(e.micro.prints[0]["time"])).total_seconds() > c.micro_flow_window_seconds):
                e.micro.prints.popleft()
            local = session(clock[0])
            regular = ({"startTime": local["start"], "endTime": local["end"]}
                       if local.get("start") else None)
            e.s["broker_account"] = {"source": "HYPOTHETICAL_LOCAL_CALENDAR",
                                     "calendar": {"today": {"date": local["day"], "regularMarket": regular}}}
            if prior and (max((clock[0] - timestamp(prior["received_at"])).total_seconds(),
                              current["monotonic_seconds"] - prior["monotonic_seconds"]) > c.stale_seconds):
                reset("ARRIVAL_GAP")
            prior = current
            before_fills = len(e.s["fills"])
            kind = current["kind"]
            if kind == "status":
                status = current["status"]
                reset(status)  # Every status marker is a conservative stream boundary.
                e.s["ws_status"] = status
                e.s["reconciled"] = status == "CONNECTED"  # Explicit local scenario assumption.
            elif kind == "rejected":
                reset("REJECTED_" + current["code"])
            else:
                message = current["message"]
                e.ws_message(message)
                if message["topic"] == "orderbook:us:SOXL":
                    quote_seq = current["seq"] if e.micro.book is not None else None
                if (report["seed_status"] == "NO_ELIGIBLE_SEED" and accepted
                        and message["topic"] == "trade:us:SOXL"):
                    data = message["data"]
                    event_time = timestamp(data["timestamp"])
                    q = e.s["quotes"]["SOXL"]
                    quote_time = timestamp(q["quote_time"]) if q.get("quote_time") else None
                    eligible = (
                        data["volume"] > 0 and e.s["ws_status"] == "CONNECTED" and e.s["reconciled"]
                        and market_for_state(e.s, event_time)["open"] and local["open"]
                        and e.micro.snapshot(clock[0])["quote_valid"] and quote_seq is not None
                        and quote_time is not None
                        and 0 <= (event_time - quote_time).total_seconds() <= c.micro_quote_age_seconds
                        and not e.price_validation.quarantined("SOXL")
                    )
                    if eligible:
                        price = data["price"]
                        if price > c.initial_capital:
                            report["seed_status"] = "SKIPPED_UNAFFORDABLE"
                        else:
                            e.s["position"].update(quantity=1, average_price=price, entry_time=iso(event_time),
                                                     strategy="hypothetical_one_share_probe",
                                                     reason=["HYPOTHETICAL_SEED_NOT_AN_EXECUTED_BUY"])
                            e.s.update(cash=c.initial_capital - price,
                                       day=event_time.astimezone(NY).date().isoformat())
                            report["seed_status"] = "HYPOTHETICAL_POSITION_SEEDED"
                            report["seed"] = {"seq": current["seq"], "received_at": current["received_at"],
                                              "exchange_time": iso(event_time), "quantity": 1,
                                              "price": price, "remaining_cash_usd": c.initial_capital - price,
                                              "preceding_quote_seq": quote_seq,
                                              "actual_purchase": False, "entry_fees_usd": 0}
            capture_trigger()
            for fill in e.s["fills"][before_fills:]:
                metadata = order_meta[fill["order_id"]]
                order = next(o for o in e.s["orders"] if o["id"] == fill["order_id"])
                trigger = next(t for t in report["triggers"] if t["id"] == metadata["trigger_id"])
                q = e.s["quotes"]["SOXL"]
                report["fills"].append({
                    "seq": current["seq"], "received_at": current["received_at"],
                    "exchange_time": fill["time"], "order_id": metadata["id"],
                    "order_seq": metadata["seq"], "order_created": order["created"],
                    "trigger_id": trigger["id"], "trigger_seq": trigger["seq"],
                    "trigger_to_fill_arrival_ms": (clock[0] - timestamp(trigger["received_at"])).total_seconds() * 1000,
                    "preceding_quote_seq": quote_seq, "quote_exchange_time": q.get("quote_time"),
                    "quote_age_at_fill_arrival_ms": (clock[0] - timestamp(q["quote_time"])).total_seconds() * 1000,
                    "side": fill["side"], "quantity": fill["quantity"], "price": fill["price"],
                    "fees": fill["fees"], "partial": order["status"] == "PARTIALLY_FILLED",
                    "reason": fill["reason"], "broker_execution_verified": False,
                })
            # No additional timers or prices are inserted between recorded arrivals.
            e.paper_safety_sweep(clock[0])
            capture_trigger()

        for order in e.s["orders"]:
            report["orders"].append({**order_meta[order["id"]], **{
                key: copy.deepcopy(order[key]) for key in
                ("created", "side", "quantity", "filled", "status", "reason", "execution_mode")}})
        fills = report["fills"]
        report["counts"] = {"triggers": len(report["triggers"]), "orders": len(report["orders"]),
                            "fills": len(fills), "partial_fills": sum(f["partial"] for f in fills),
                            "resets": len(report["resets"]), "suppressed_duplicate_frames": suppressed}
        report["end"] = {
            "held_quantity": e.s["position"]["quantity"],
            "pending_order_quantity": sum(o["quantity"] - o["filled"] for o in e.s["orders"] if o["status"] in ACTIVE),
            "exit_intent": copy.deepcopy(e.s.get("paper_exit_intent")),
            "price_quarantined": e.price_validation.quarantined("SOXL"),
            "unclosed_hypothetical_position": bool(e.s["position"]["quantity"]),
        }
        report["invariants"] = {
            "no_same_trigger_fill": all(f["seq"] > f["trigger_seq"] and f["seq"] > f["order_seq"] for f in fills),
            "no_future_quote_fill": all(f["preceding_quote_seq"] is not None
                and f["preceding_quote_seq"] < f["seq"]
                and timestamp(f["quote_exchange_time"]) <= timestamp(f["exchange_time"])
                and 0 <= f["quote_age_at_fill_arrival_ms"] <= c.micro_quote_age_seconds * 1000 for f in fills),
            "no_retroactive_exchange_fill": all(timestamp(f["order_created"]) < timestamp(f["exchange_time"]) for f in fills),
            "no_buy_orders": all(o["side"] == "SELL" for o in report["orders"]),
            "one_share_conserved": sum(f["quantity"] for f in fills) + report["end"]["held_quantity"] == int(report["seed"] is not None),
        }
        if not all(report["invariants"].values()):
            raise ProbeError("PROBE_CAUSAL_INVARIANT_FAILED")
        return report


def _run_local(rows):
    """Private worker core; global patches are always context-bound and restored."""
    rows, raw = _validated_rows(rows)
    with ExitStack() as stack:
        engine, portfolio = _offline_context(stack)
        scenarios = []
        for policy in SCENARIOS:
            scenarios.append(_scenario(rows, policy, engine, portfolio))
            if _encode(rows) != raw:
                raise ProbeError("PROBE_INPUT_MUTATED")
    result = {"version": VERSION, "kind": "HYPOTHETICAL_OBSERVED_PAPER_RISK_PROBE",
              "execution_verified": False, "strategy_profitability_tested": False,
              "input": {"events": len(rows), "first_seq": rows[0]["seq"] if rows else None,
                        "last_seq": rows[-1]["seq"] if rows else None,
                        "sha256": hashlib.sha256(raw).hexdigest()},
              "protocol": probe_protocol(), "scenarios": scenarios}
    _encode(result)  # Fail closed on any nonfinite or nonserializable output.
    return result


def run_probes(rows):
    """Run fixed hypothetical probes in an isolated process, returning finite JSON.

    Caller must first verify the original MarketJournal prefix and archive its
    exact bytes. This function never opens source files, a DB, or a network socket.
    """
    _, raw = _validated_rows(rows)
    try:
        completed = subprocess.run(
            [sys.executable, "-B", "-m", "backend.app.paper_journal_probe", "--worker"],
            input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120, check=False,
        )
        if completed.returncode:
            raise ProbeError("PROBE_WORKER_FAILED")
        result = json.loads(completed.stdout)
        _encode(result)
        if result.get("input", {}).get("sha256") != hashlib.sha256(raw).hexdigest():
            raise ProbeError("PROBE_INPUT_IDENTITY_CHANGED")
        return result
    except subprocess.TimeoutExpired:
        raise ProbeError("PROBE_WORKER_TIMEOUT") from None
    except (OSError, ValueError, TypeError, AttributeError):
        raise ProbeError("PROBE_WORKER_FAILED") from None


if __name__ == "__main__":
    if sys.argv[1:] != ["--worker"]:
        raise SystemExit("Use the offline inspection command; this module accepts only --worker.")
    try:
        payload = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(payload) > MAX_INPUT_BYTES:
            raise ProbeError("PROBE_INPUT_TOO_LARGE")
        output = _run_local(json.loads(payload))
        sys.stdout.buffer.write(_encode(output))
    except Exception:
        raise SystemExit("PROBE_WORKER_FAILED") from None

