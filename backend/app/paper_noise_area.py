"""NoiseArea PAPER decisions and tick execution; no broker, Store or launcher.

The caller supplies a verified, preserved input context, accepted trade frames,
and entry readiness from its strategy/calendar/feed/history checks. Every True return
requires an atomic full ledger save before processing another event. Quote-only
updates never fill orders. Generic Portfolio.on_bar/execute_pending and generic
percentage/trailing price exits must not run alongside this controller.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from copy import deepcopy
from datetime import timedelta

from backend.app.domain import iso, timestamp
from backend.app.market import NY
from backend.app.orders import ACTIVE, TERMINAL, transition
from backend.app.portfolio import PaperPortfolio
from backend.app.runtime_noise_area import NoiseAreaError, decision

VERSION = "noise-area-paper-v1"
_CANCELLABLE = {"SUBMITTED", "OPEN", "PARTIALLY_FILLED"}
_KEYS = {"version", "context_sha256", "config_sha256", "day", "opening_price",
         "prefix_count", "prefix_interval", "prefix_sha256", "last_row_at",
         "initial_stop", "entry_order_id", "last_flat_at", "last_trade_at", "trade_keys"}


def _fail(code="NOISE_PAPER_LEDGER_INVALID"):
    raise NoiseAreaError(code)


def _hash(value):
    try:
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         allow_nan=False).encode()).hexdigest()
    except (TypeError, ValueError, OverflowError):
        _fail()


def _number(value, *, positive=False):
    try:
        return (type(value) in (int, float) and math.isfinite(value)
                and (value > 0 if positive else value >= 0))
    except OverflowError:
        return False


def _time(value):
    try:
        result = timestamp(value if isinstance(value, str) else value.isoformat())
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError
        return result
    except (ValueError, TypeError, AttributeError, OverflowError):
        _fail("NOISE_PAPER_TIME_INVALID")


def _new_state(context, config, *, last_flat_at=None):
    return dict(version=VERSION, context_sha256=context.sha256, config_sha256=_hash(config.public()),
                day=context.day, opening_price=None, prefix_count=0, prefix_interval=None,
                prefix_sha256=None, last_row_at=None, initial_stop=None, entry_order_id=None,
                last_flat_at=last_flat_at, last_trade_at=None, trade_keys=[])


def validate_noise_state(portfolio, context):
    """Additional strategy invariants; generic ledger/accounting checks still apply."""
    try:
        s, p = portfolio.s, portfolio.s["position"]
        n = s["noise_area"]
        if (set(n) != _KEYS or n["version"] != VERSION
                or n["context_sha256"] != context.sha256 or n["day"] != context.day
                or n["config_sha256"] != _hash(portfolio.c.public())
                or type(p["quantity"]) is not int or p["quantity"] < 0
                or not _number(s["cash"]) or type(s["daily_entries"]) is not int
                or not 0 <= s["daily_entries"] <= 2 or type(s["daily_halted"]) is not bool):
            _fail()
        if n["opening_price"] is None:
            if (s["day"] is not None or p["quantity"] or s["daily_entries"]
                    or n["prefix_count"] or n["last_row_at"] is not None):
                _fail()
        elif (not _number(n["opening_price"], positive=True) or s["day"] != context.day
              or not _number(s["day_start_equity"], positive=True)):
            _fail()
        count, interval = n["prefix_count"], n["prefix_interval"]
        if type(count) is not int or count < 0:
            _fail()
        if count:
            if (type(interval) is not int or interval not in (1, 5)
                    or count * interval > (context.closing - context.opening).total_seconds() / 60
                    or not isinstance(n["prefix_sha256"], str)
                    or re.fullmatch(r"[a-f0-9]{64}", n["prefix_sha256"]) is None):
                _fail()
        elif interval is not None or n["prefix_sha256"] is not None:
            _fail()
        if n["last_row_at"] is not None:
            last = _time(n["last_row_at"])
            minutes = (last - context.opening).total_seconds() / 60
            if (not 0 < minutes <= count * interval or minutes % 5
                    or minutes != (count * interval // 5) * 5):
                _fail()
        elif count and count * interval >= 5:
            _fail()
        if (not isinstance(n["trade_keys"], list) or len(n["trade_keys"]) > 4096
                or len(set(n["trade_keys"])) != len(n["trade_keys"])
                or any(not isinstance(k, str) or re.fullmatch(r"[a-f0-9]{64}", k) is None
                       for k in n["trade_keys"])):
            _fail()
        if n["last_trade_at"] is None:
            if n["trade_keys"]:
                _fail()
        elif not n["trade_keys"] or not context.opening <= _time(n["last_trade_at"]) < context.closing:
            _fail()
        orders, keys = {}, set()
        for order in s["orders"]:
            key = order["id"]
            if (not isinstance(key, str) or not key
                    or not isinstance(order["client_order_id"], str) or not order["client_order_id"]
                    or key in orders or order["client_order_id"] in keys
                    or order["mode"] != "PAPER" or order["strategy"] != "noise_area"
                    or order["symbol"] != context.symbol or order["side"] not in {"BUY", "SELL"}
                    or order["status"] not in (_CANCELLABLE | TERMINAL)
                    or order["type"] != "MARKET" or order["limit_price"] is not None
                    or order.get("execution_mode") != "MARKET"
                    or type(order["quantity"]) is not int or order["quantity"] <= 0
                    or type(order["filled"]) is not int or not 0 <= order["filled"] <= order["quantity"]
                    or not _number(order["requested_price"], positive=True)
                    or order["status"] == "PARTIALLY_FILLED" and not order["filled"]
                    or order["status"] == "REJECTED" and order["filled"]
                    or re.fullmatch(r"[a-f0-9]{64}", order["noise_context_sha256"]) is None):
                _fail()
            if order["status"] in ACTIVE and order["noise_context_sha256"] != context.sha256:
                _fail()
            _time(order["created"])
            if (order["status"] == "FILLED") != (order["filled"] == order["quantity"]):
                _fail()
            if order["side"] == "BUY":
                if not _number(order["noise_initial_stop"], positive=True):
                    _fail()
                attempted = order["noise_attempted_at"]
                if attempted is not None:
                    if (_time(attempted) <= _time(order["created"])
                            or order["status"] not in {"FILLED", "CANCELLED"}
                            or _time(order["noise_attempt_received_at"]) < _time(attempted)):
                        _fail()
                    if (_time(attempted).astimezone(NY).date().isoformat() == context.day
                            and (n["last_trade_at"] is None
                                 or _time(n["last_trade_at"]) < _time(attempted))):
                        _fail()
                elif order["filled"] or order["noise_attempt_received_at"] is not None:
                    _fail()
            orders[key] = order
            keys.add(order["client_order_id"])
        if sum(o["status"] in ACTIVE for o in orders.values()) > 1:
            _fail()
        quantity, entry, flat, counts, filled = 0, None, None, 0, {}
        opening_cash = s["cash"]
        previous = None
        for fill in s["fills"]:
            order = orders[fill["order_id"]]
            at = _time(fill["time"])
            q = fill["quantity"]
            if (type(q) is not int or q <= 0 or not _number(fill["price"], positive=True)
                    or fill["side"] != order["side"] or previous is not None and at < previous):
                _fail()
            previous = at
            filled[order["id"]] = filled.get(order["id"], 0) + q
            if at.astimezone(NY).date().isoformat() == context.day:
                if n["last_trade_at"] is None or _time(n["last_trade_at"]) < at:
                    _fail()
                opening_cash += (q * fill["price"] + fill["fees"] if fill["side"] == "BUY"
                                 else -q * fill["price"] + fill["fees"])
            if fill["side"] == "BUY":
                if (quantity or filled[order["id"]] != q
                        or fill["time"] != order["noise_attempted_at"]
                        or fill["price"] <= order["noise_initial_stop"]):
                    _fail()
                quantity, entry = q, order
                counts += at.astimezone(NY).date().isoformat() == context.day
            else:
                if q > quantity:
                    _fail()
                quantity -= q
                if not quantity:
                    flat, entry = fill["time"], None
        if (quantity != p["quantity"] or counts != s["daily_entries"]
                or n["last_flat_at"] != flat
                or any(filled.get(key, 0) != order["filled"] for key, order in orders.items())):
            _fail()
        if n["opening_price"] is not None and not math.isclose(
                opening_cash, s["day_start_equity"], rel_tol=1e-12, abs_tol=1e-8):
            _fail()
        if quantity:
            if (entry is None or n["entry_order_id"] != entry["id"]
                    or n["initial_stop"] != entry["noise_initial_stop"]
                    or entry["noise_context_sha256"] != context.sha256):
                _fail()
        elif n["initial_stop"] is not None or n["entry_order_id"] is not None or s.get("paper_exit_intent"):
            _fail()
        intent = s.get("paper_exit_intent")
        if intent is not None:
            if (not isinstance(intent, dict) or intent.get("risk_version") != VERSION
                    or intent.get("reason") not in {"initial_risk_stop", "daily_loss_guard",
                                                   "band_vwap_exit", "session_exit"}
                    or not _number(intent.get("trigger_price"), positive=True)
                    or _time(intent["trigger_time"]) > _time(intent["created"])):
                _fail()
            _time(intent["created"])
        if any(o["side"] == "SELL" and o["status"] in ACTIVE for o in orders.values()) and not intent:
            _fail()
    except NoiseAreaError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        _fail()


class NoiseAreaPaper:
    def __init__(self, portfolio, context):
        from backend.app.paper_noise_context import NoiseAreaContext

        if (type(portfolio) is not PaperPortfolio or type(context) is not NoiseAreaContext
                or portfolio.c.data_source != "toss" or portfolio.c.dry_run is not True
                or portfolio.observe_directional or portfolio.symbol != context.symbol
                or portfolio.s["strategy"] != "noise_area"
                or portfolio.s["execution_mode"] != "MARKET"
                or portfolio.c.paper_execution_mode != "MARKET"
                or (portfolio.c.max_position_pct, portfolio.c.max_risk_per_trade,
                    portfolio.c.max_daily_loss) != (.20, .005, .02)):
            _fail("NOISE_PAPER_CONFIGURATION_INVALID")
        self.p, self.context = portfolio, context
        self.s = portfolio.s
        if "noise_area" not in self.s:
            if (any(self.s[k] for k in ("orders", "fills", "trades"))
                    or self.s["position"]["quantity"] or self.s.get("paper_exit_intent")
                    or self.s["day"] is not None or self.s["daily_entries"]):
                _fail("NOISE_PAPER_NEW_LEDGER_REQUIRED")
            candidate = deepcopy(self.s)
            candidate["noise_area"] = _new_state(context, portfolio.c)
            original = portfolio.s
            try:
                portfolio.s = candidate
                validate_noise_state(portfolio, context)
            finally:
                portfolio.s = original
            self.s["noise_area"] = candidate["noise_area"]
        else:
            validate_noise_state(portfolio, context)

    @property
    def n(self):
        return self.s["noise_area"]

    def _binding(self):
        if (self.p.s is not self.s or self.n["context_sha256"] != self.context.sha256
                or self.n["day"] != self.context.day
                or self.n["config_sha256"] != _hash(self.p.c.public())
                or self.p.c.data_source != "toss" or self.p.c.dry_run is not True
                or self.p.observe_directional or self.s["strategy"] != "noise_area"
                or self.s["execution_mode"] != "MARKET"):
            _fail("NOISE_PAPER_BINDING_CHANGED")

    def _cancel_buys(self):
        changed = False
        for order in self.s["orders"]:
            if order["side"] == "BUY" and order["status"] in _CANCELLABLE:
                transition(order, "CANCEL_PENDING")
                transition(order, "CANCELLED")
                changed = True
        return changed

    def _halt(self, price):
        if (self.n["opening_price"] is not None and not self.s["daily_halted"]
                and self.p.equity(price) < self.s["day_start_equity"] * .98):
            self.s["daily_halted"] = True
            self._cancel_buys()
            return True
        return False

    def _exit(self, reason, price, event_time, received_at):
        if not self.s["position"]["quantity"]:
            return False
        changed = self._cancel_buys()
        if not self.s.get("paper_exit_intent"):
            self.s["paper_exit_intent"] = dict(
                reason=reason, created=iso(received_at), trigger_time=iso(event_time),
                trigger_price=price, risk_version=VERSION)
            changed = True
        if not any(o["status"] in ACTIVE for o in self.s["orders"]):
            intent = self.s["paper_exit_intent"]
            order = self.p.order("SELL", self.s["position"]["quantity"], price,
                                 iso(received_at), [intent["reason"]], mode="MARKET")
            order["noise_context_sha256"] = self.context.sha256
            changed = True
        return changed

    def sweep(self, now, *, entry_ready=True):
        """Clock-only expiry/EOD intent. Never create a fill or clear a SELL remainder."""
        self._binding()
        if type(entry_ready) is not bool:
            _fail("NOISE_PAPER_READINESS_INVALID")
        now = _time(now)
        changed = False
        for order in self.s["orders"]:
            if order["side"] != "BUY" or order["status"] not in _CANCELLABLE:
                continue
            if (now >= self.context.closing - timedelta(minutes=5)
                    or (now - _time(order["created"])).total_seconds() >= self.p.c.max_order_age_seconds
                    or self.s["paused"] or not self.s["running"] or self.s["kill_level"]
                    or not entry_ready or self.s["daily_halted"] or self.s.get("paper_exit_intent")):
                changed = self._cancel_buys() or changed
        if self.s["position"]["quantity"]:
            intent = self.s.get("paper_exit_intent")
            reason = (intent["reason"] if intent else "daily_loss_guard" if self.s["daily_halted"] else
                      "session_exit" if now >= self.context.closing - timedelta(minutes=5) else None)
            if reason:
                price = (intent or {}).get("trigger_price") or self.s["position"]["average_price"]
                changed = self._exit(reason, price, now, now) or changed
        return changed

    def on_prefix(self, prefix, *, received_at, entry_ready, interval=1):
        self._binding()
        if type(entry_ready) is not bool:
            _fail("NOISE_PAPER_READINESS_INVALID")
        now = _time(received_at)
        row = self.context.row(prefix, as_of=now, interval=interval)
        if not prefix:
            return self.sweep(now, entry_ready=entry_ready)
        old_count = self.n["prefix_count"]
        if old_count and (interval != self.n["prefix_interval"] or len(prefix) < old_count
                          or _hash([b.dict() for b in prefix[:old_count]]) != self.n["prefix_sha256"]):
            _fail("NOISE_PAPER_PREFIX_CHANGED")
        changed = False
        if self.n["opening_price"] is None:
            self.n["opening_price"] = prefix[0].open
            self.s.update(day=self.context.day, day_start_equity=self.p.equity(prefix[0].open),
                          daily_entries=0, daily_halted=False)
            changed = True
        if len(prefix) != old_count:
            self.n.update(prefix_count=len(prefix), prefix_interval=interval,
                          prefix_sha256=_hash([b.dict() for b in prefix]))
            changed = True
        if row is None or row["bar"].time == self.n["last_row_at"]:
            return self.sweep(now, entry_ready=entry_ready) or changed
        bar = row["bar"]
        self.n["last_row_at"] = bar.time
        fresh = (0 <= (now - _time(bar.time)).total_seconds() <= self.p.c.stale_seconds
                 and (self.n["last_flat_at"] is None or _time(bar.time) >= _time(self.n["last_flat_at"])))
        if fresh:
            changed = self._halt(bar.close) or changed
            if (self.s["position"]["quantity"] and bar.close <= self.n["initial_stop"]
                    and _time(bar.time) > _time(self.s["position"]["entry_time"])):
                self._exit("initial_risk_stop", bar.close, _time(bar.time), now)
            result = decision(row, quantity=self.s["position"]["quantity"], equity=self.p.equity(bar.close),
                              day_start_equity=self.s["day_start_equity"], daily_halted=self.s["daily_halted"],
                              entries=self.s["daily_entries"], last_flat_at=self.n["last_flat_at"],
                              pending=any(o["status"] in ACTIVE for o in self.s["orders"]))
            self.s["daily_halted"] = result["daily_halted"]
            self.s["signal"] = {**result, "timestamp": bar.time, "strategy": "noise_area"}
            if result["signal"] == "SELL":
                self._exit(result["reason"], bar.close, _time(bar.time), now)
            elif (result["signal"] == "BUY" and entry_ready and self.s["running"]
                  and not self.s["paused"] and not self.s["kill_level"]
                  and now < self.context.closing - timedelta(minutes=5)):
                order = self.p.order("BUY", result["planned_quantity"], bar.close, iso(now),
                                     [result["reason"]], mode="MARKET",
                                     key="noise:" + self.context.sha256 + ":" + bar.time)
                order.update(noise_context_sha256=self.context.sha256,
                             noise_initial_stop=result["stop"], noise_attempted_at=None,
                             noise_attempt_received_at=None)
        self.sweep(now, entry_ready=entry_ready)
        return True  # The new 5m watermark must be durable even when entry was blocked/stale.

    def on_trade(self, *, price, volume, event_time, received_at, bid=None, ask=None,
                 quote_time=None, connected=True, entry_ready=True):
        self._binding()
        if type(connected) is not bool or type(entry_ready) is not bool:
            _fail("NOISE_PAPER_READINESS_INVALID")
        at, now = _time(event_time), _time(received_at)
        if (not _number(price, positive=True) or not _number(volume, positive=True)
                or not self.context.opening <= at < self.context.closing
                or not 0 <= (now - at).total_seconds() <= self.p.c.stale_seconds):
            return False
        key = _hash([iso(at), price, volume])
        last = _time(self.n["last_trade_at"]) if self.n["last_trade_at"] else None
        if last is not None and (at < last or at == last and key in self.n["trade_keys"]):
            return False
        keys = self.n["trade_keys"] if at == last else []
        if len(keys) >= 4096:
            _fail("NOISE_PAPER_TRADE_WINDOW_EXCEEDED")
        self.n.update(last_trade_at=iso(at), trade_keys=[*keys, key])
        # An ineligible print while an order waits must still survive restart,
        # so it cannot consume that order's capacity later under a fresher quote.
        changed = any(o["status"] in ACTIVE for o in self.s["orders"])
        changed = self._halt(price) or changed
        held = self.s["position"]["quantity"]
        if held and at >= _time(self.s["position"]["entry_time"]):
            reason = ("daily_loss_guard" if self.s["daily_halted"] else
                      "initial_risk_stop" if price <= self.n["initial_stop"] else None)
            if reason:
                changed = self._exit(reason, price, at, now) or changed
        changed = self.sweep(now, entry_ready=connected and entry_ready) or changed
        valid_quote = (_number(bid, positive=True) and _number(ask, positive=True) and bid < ask
                       and quote_time is not None
                       and 0 <= (at - _time(quote_time)).total_seconds() <= self.p.c.micro_quote_age_seconds)
        if (not connected or not valid_quote or not self.s["running"] or self.s["kill_level"]):
            return changed
        order = next((o for o in self.s["orders"] if o["status"] in _CANCELLABLE), None)
        if order is None or at <= _time(order["created"]):
            return changed
        if order["side"] == "BUY":
            if (not entry_ready or self.s["paused"] or self.s["daily_halted"]
                    or self.n["opening_price"] is None):
                return self._cancel_buys() or changed
            order.update(noise_attempted_at=iso(at), noise_attempt_received_at=iso(now))
            remaining = order["quantity"] - order["filled"]
        else:
            remaining = min(order["quantity"] - order["filled"], self.s["position"]["quantity"])
        fill = self.p.execution.fill(order["side"], remaining, price, volume, bid, ask)
        if fill and (not _number(fill.price, positive=True) or not _number(fill.fees)):
            fill = None
        if order["side"] == "BUY":
            before = self.p.equity(price)
            while fill:
                distance = fill.price - order["noise_initial_stop"]
                after = min(before, before + fill.quantity * (price - fill.price) - fill.fees)
                allowed = (math.floor(min(after * .20 / fill.price, after * .005 / distance))
                           if distance > 0 and after > 0 else 0)
                if fill.quantity * fill.price + fill.fees > self.s["cash"]:
                    allowed = min(allowed, math.floor(self.s["cash"] /
                                                     (fill.price + fill.fees / fill.quantity)))
                if fill.quantity <= allowed:
                    break
                fill = self.p.execution.fill("BUY", max(0, allowed), price, volume, bid, ask)
            if fill:
                self.p.apply_fill(order, fill, iso(at))
                self.n.update(initial_stop=order["noise_initial_stop"], entry_order_id=order["id"])
                # The accepted print can already touch the fixed stop even when
                # the modeled ask is higher. Latch now, never reuse its volume.
                reason = ("daily_loss_guard" if self._halt(price) else
                          "initial_risk_stop" if price <= self.n["initial_stop"] else None)
                if reason:
                    self._cancel_buys()
                    self._exit(reason, price, at, now)
            # First eligible positive-volume print consumes the attempt even when
            # participation, cash, risk or quote slippage produces no shares.
            self._cancel_buys()
            return True
        if fill:
            self.p.apply_fill(order, fill, iso(at))
            self._halt(price)
            if not self.s["position"]["quantity"]:
                self.n.update(initial_stop=None, entry_order_id=None, last_flat_at=iso(at))
                self.s["paper_exit_intent"] = None
            return True
        return changed

    def advance_session(self, context):
        """Explicit new inputs, only after flat close; no inferred split/recovery."""
        from backend.app.paper_noise_context import NoiseAreaContext

        self._binding()
        if (type(context) is not NoiseAreaContext or context.symbol != self.context.symbol
                or context.day <= self.context.day):
            _fail("NOISE_PAPER_CONTEXT_INVALID")
        validate_noise_state(self.p, self.context)
        if self.s["position"]["quantity"] or any(o["status"] in ACTIVE for o in self.s["orders"]):
            _fail("NOISE_PAPER_UNFINISHED_SESSION")
        self.s["noise_area"] = _new_state(context, self.p.c, last_flat_at=self.n["last_flat_at"])
        self.context = context
        self.s.update(day=None, day_start_equity=self.s["cash"], daily_entries=0, daily_halted=False)
        return True
