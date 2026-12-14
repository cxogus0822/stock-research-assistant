"""Separate, fail-closed live ledger. Only a consumed user review can arm it.

Paper balances/signals never become broker fills. Broker cumulative executions are
replayed deterministically; order/cancel outcomes are durable before network I/O.
"""

import asyncio
import hashlib
import math
import secrets
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.app.domain import iso, timestamp, utcnow
from backend.app.entry_history import entry_history_block, required_inputs
from backend.app.live_broker import TossExecution, WriteRejected, decimal
from backend.app.market import NY, market_for_state
from backend.app.risk import RiskManager
from backend.app.strategies import STRATEGIES

FINAL = {"FILLED", "CANCELLED", "REJECTED"}
REMOTE = {
    "PENDING": "SUBMITTED",
    "PARTIAL_FILLED": "PARTIALLY_FILLED",
    "FILLED": "FILLED",
    "CANCELED": "CANCELLED",
    "REJECTED": "REJECTED",
    "PENDING_CANCEL": "CANCEL_PENDING",
}


class LiveLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    budget_usd: float = Field(gt=0, le=10000)
    max_order_usd: float = Field(gt=0, le=2000)
    max_daily_loss_usd: float = Field(gt=0, le=200)
    max_shares: int = Field(1, ge=1, le=20)
    max_entries: int = Field(3, ge=1, le=5)
    strategy: str = "multifactor"

    @model_validator(mode="after")
    def validate_limits(self):
        if self.max_order_usd > self.budget_usd or self.max_daily_loss_usd > self.budget_usd * 0.02:
            raise ValueError("LIVE_LIMITS_INVALID")
        if self.strategy not in STRATEGIES:
            raise ValueError("UNKNOWN_STRATEGY")
        return self


def identity(seq):
    return hashlib.sha256(str(seq).encode()).hexdigest()


def read_live(db):
    values = db.records("live_state")
    return values[0] if values else None


def live_public(db):
    s = read_live(db)
    if not s:
        return {"available": False, "armed": False, "phase": "STARTING", "orders": []}
    keys = (
        "armed",
        "paused",
        "phase",
        "limits",
        "account_mask",
        "available_usd",
        "actual_quantity",
        "quantity",
        "basis",
        "realized",
        "fees",
        "fees_pending",
        "sync_at",
        "last_error",
        "block",
        "session_day",
        "daily_pnl",
        "daily_entries",
        "daily_halted",
        "last_signal",
        "last_decision",
        "commission_rate",
        "unrealized",
        "pnl",
        "loss_streak",
    )
    result = {k: s.get(k) for k in keys}
    result.update(
        available=s.get("available", False),
        orders=s["orders"][-100:],
        worker_online=(utcnow() - timestamp(s["heartbeat"])).total_seconds() < 20,
    )
    if not result["worker_online"]:
        result["phase"] = "OFFLINE"
    return result


def create_review(db, limits, settings):
    s = read_live(db)
    if not s or not s.get("available") or not s.get("account_hash") or not s.get("sync_at"):
        raise ValueError("LIVE_ACCOUNT_NOT_READY")
    if (utcnow() - timestamp(s["sync_at"])).total_seconds() > 30:
        raise ValueError("LIVE_SYNC_STALE")
    if s["armed"]:
        raise ValueError("LIVE_ALREADY_ARMED")
    nonce = secrets.token_urlsafe(32)
    key = hashlib.sha256(nonce.encode()).hexdigest()
    review = {
        "id": key,
        "created": iso(utcnow()),
        "used": False,
        "boot": s["boot"],
        "account_hash": s["account_hash"],
        "limits": limits.model_dump(),
        "risk_config": settings.public(),
    }
    db.record("live_reviews", key, review)
    return {
        "token": nonce,
        "account_mask": s["account_mask"],
        "limits": limits.model_dump(),
        "expires_seconds": 120,
        "currency": "USD",
        "order_type": "LIMIT / DAY / 정수 주식",
        "available_usd": s["available_usd"],
        "risk_config": settings.public(),
    }


class LiveEngine:
    def __init__(self, config, db, client, market, history):
        self.c, self.db, self.client, self.market, self.history = config, db, client, market, history
        saved = read_live(db)
        self.s = saved or {
            "orders": [],
            "limits": None,
            "account_hash": None,
            "account_mask": None,
            "quantity": 0,
            "basis": 0,
            "realized": 0,
            "fees": 0,
            "fees_pending": False,
            "available_usd": None,
            "actual_quantity": None,
            "commission_rate": None,
            "risk_day": None,
            "day_start_pnl": 0,
            "daily_pnl": 0,
            "daily_entries": 0,
            "daily_halted": False,
            "last_decision": None,
            "last_signal": None,
            "session_day": None,
            "loss_streak": 0,
            "unrealized": 0,
            "pnl": 0,
        }
        self.s.update(
            boot=str(uuid4()),
            armed=False,
            paused=True,
            phase="DISARMED",
            sync_at=None,
            synced=False,
            last_error=None,
            block=None,
            stop_requested=True,
            available=bool(client and config.toss_account_seq),
            account_verified=False,
            heartbeat=iso(utcnow()),
        )
        # A crash in the pre-dispatch window is indistinguishable from an accepted order.
        for order in self.s["orders"]:
            if order["status"] == "SUBMITTING":
                order["status"] = "UNKNOWN"
        self.executor = TossExecution(client, self.write_gate) if client else None
        self.next_sync = 0.0
        self.stopping = False
        self.stop_revision = 0
        self.save()

    def save(self):
        self.s["heartbeat"] = iso(utcnow())
        self.db.record_many(
            [("live_state", "main", self.s)] + [("live_orders", o["id"], o) for o in self.s["orders"]]
        )

    def pending(self):
        return [o for o in self.s["orders"] if o["status"] not in FINAL]

    def request_stop(self, reason="LIVE_USER_STOP"):
        self.stop_revision += 1
        self.s.update(armed=False, paused=True, phase="DISARMED", stop_requested=True, block=reason)
        self.save()

    def fail(self, code):
        self.stop_revision += 1
        self.s.update(armed=False, paused=True, phase="ATTENTION", stop_requested=True, last_error=code)
        self.save()

    def market_gate(self):
        if self.market.get("kill_level"):
            return "KILL_SWITCH"
        if self.market.get("ws_status") != "CONNECTED" or not self.market.get("reconciled"):
            return "WEBSOCKET_DISCONNECTED"
        if self.market.get("price_validation", {}).get("SOXL", {}).get("status") == "QUARANTINED":
            return "PRICE_JUMP_QUARANTINED"
        now = utcnow()
        session = market_for_state(self.market, now)
        if session.get("error"):
            return session["error"]
        if not session.get("open"):
            return "MARKET_CLOSED"
        quote = self.market.get("quotes", {}).get("SOXL", {})
        for key in ("time", "quote_time"):
            if (
                not quote.get(key)
                or not 0 <= (now - timestamp(quote[key])).total_seconds() <= self.c.stale_seconds
            ):
                return "STALE_ORDERBOOK"
        bid, ask = quote.get("bid", 0), quote.get("ask", 0)
        if not all(math.isfinite(x) and x > 0 for x in (bid, ask)) or bid > ask:
            return "INVALID_PRICE"
        if (ask / bid - 1) * 10000 > 30:
            return "LIVE_SPREAD_TOO_WIDE"
        return None

    def write_gate(self, order, action):
        if not isinstance(order, dict) or action not in ("submit", "cancel"):
            return False
        if (
            not self.client
            or not self.s.get("account_verified")
            or self.s["account_hash"] != identity(self.c.toss_account_seq)
        ):
            return False
        owned = [o for o in self.s["orders"] if o.get("id") == order.get("id")]
        # A detached/stale copy cannot authorize a different broker order or
        # survive authoritative state replacement while authentication waits.
        if len(owned) != 1 or owned[0] is not order:
            return False
        if action == "cancel":
            return bool(order.get("broker_order_id"))
        limits = self.s.get("limits")
        if not limits or order["quantity"] <= 0:
            return False
        if order["side"] == "BUY":
            if self.entry_gate():
                return False
            rate = max(self.s.get("commission_rate") or 0, self.c.buy_commission)
            capital = min(limits["budget_usd"], limits["budget_usd"] + self.s["realized"])
            risk_config = self.c.model_copy(
                update={"buy_commission": rate, "sell_commission": max(rate, self.c.sell_commission)}
            )
            risk_quantity = RiskManager(risk_config).quantity(
                capital, min(capital, self.s.get("available_usd") or 0), order["limit_price"]
            )
            if (
                order["quantity"] > risk_quantity
                or self.s["fees_pending"]
                or self.s["loss_streak"] >= self.c.max_consecutive_losses
                or self.s["daily_entries"] >= limits["max_entries"]
                or market_for_state(self.market, utcnow())["minutes_left"] <= self.c.no_entry_before_close_min
            ):
                return False
            if (
                self.s["quantity"]
                or order["quantity"] > limits["max_shares"]
                or order["quantity"] * order["limit_price"] * (1 + rate)
                > min(limits["max_order_usd"], limits["budget_usd"], self.s.get("available_usd") or 0)
            ):
                return False
        elif order["quantity"] > self.s["quantity"]:
            return False
        if (
            order["side"] == "SELL"
            and "STRATEGY_EXIT" in order.get("reason", [])
            and self.strategy_history_block(order.get("decision_time"))
        ):
            return False
        urgent = any(
            cmd["payload"].get("action") in ("live_stop", "live_pause", "live_cancel", "stop", "kill")
            for cmd in self.db.pending()
        )
        return bool(
            not urgent
            and self.s["armed"]
            and not self.s["stop_requested"]
            and order.get("session_boot") == self.s["boot"]
            and self.s["session_day"] == utcnow().astimezone(NY).date().isoformat()
            and self.s["synced"]
            and self.s["sync_at"]
            and (utcnow() - timestamp(self.s["sync_at"])).total_seconds() < 20
            and not self.market_gate()
            and (order["side"] == "SELL" or not self.s["paused"] and not self.s["daily_halted"])
        )

    def entry_gate(self):
        strategy = (self.s.get("limits") or {}).get("strategy", "multifactor")
        return entry_history_block(
            self.market,
            utcnow(),
            self.c.stale_seconds,
            required_inputs(strategy, self.c.symbols),
        )

    def strategy_history_block(self, decision_time):
        """Recovered inputs are eligible only after a later completed SOXL minute."""
        barrier = self.market.get("history_repair_wait_after")
        if not barrier:
            return None
        try:
            if not decision_time or timestamp(decision_time) <= timestamp(barrier):
                return "HISTORY_REPAIR_WAIT_NEW_BAR"
        except (ValueError, TypeError, AttributeError):
            return "HISTORY_REPAIR_WAIT_NEW_BAR"
        return None

    def apply_remote(self, local, remote):
        if (
            remote.get("orderId") != local["broker_order_id"]
            or remote.get("symbol") != "SOXL"
            or remote.get("side") != local["side"]
            or remote.get("currency") != "USD"
            or decimal(remote["quantity"]) != local["quantity"]
            or remote.get("orderType") != "LIMIT"
            or remote.get("timeInForce") != "DAY"
            or decimal(remote.get("price")) != Decimal(str(local["limit_price"]))
        ):
            raise ValueError("LIVE_ORDER_IDENTITY_MISMATCH")
        execution = remote["execution"]
        filled = decimal(execution["filledQuantity"])
        if filled != filled.to_integral() or filled > local["quantity"] or filled < local["filled"]:
            raise ValueError("LIVE_EXECUTION_REGRESSION")
        if remote["status"] == "FILLED" and filled != local["quantity"]:
            raise ValueError("LIVE_EXECUTION_INCONSISTENT")
        amount = decimal(execution["filledAmount"] or 0)
        if amount < Decimal(str(local.get("filled_amount", 0))) or not filled and amount:
            raise ValueError("LIVE_EXECUTION_REGRESSION")
        if filled and (
            not amount
            or execution.get("averageFilledPrice") is None
            or abs(amount / filled - decimal(execution["averageFilledPrice"])) > Decimal(".011")
        ):
            raise ValueError("LIVE_EXECUTION_INCONSISTENT")
        if filled and (
            (
                local["side"] == "BUY"
                and amount / filled > Decimal(str(local["limit_price"])) + Decimal(".001")
            )
            or (
                local["side"] == "SELL"
                and amount / filled < Decimal(str(local["limit_price"])) - Decimal(".001")
            )
        ):
            raise ValueError("LIVE_LIMIT_VIOLATION")
        if filled > local["filled"] and not local.get("first_fill_observed_at"):
            local["first_fill_observed_at"] = iso(utcnow())
            local["fill_observation_delay_ms"] = max(
                0, (utcnow() - timestamp(local["created"])).total_seconds() * 1000
            )
        local.update(
            filled=int(filled),
            filled_amount=float(amount),
            average_fill=float(amount / filled) if filled else 0,
            commission=None if execution["commission"] is None else float(decimal(execution["commission"])),
            tax=None if execution["tax"] is None else float(decimal(execution["tax"])),
            filled_at=execution.get("filledAt"),
            broker_status=remote["status"],
            status=REMOTE.get(remote["status"], "UNKNOWN"),
        )
        if remote["status"] not in REMOTE:
            self.fail("LIVE_UNKNOWN_BROKER_STATUS")

    def recompute(self):
        qty, basis, realized, fees = 0, 0.0, 0.0, 0.0
        pending_fees = False
        streak = 0
        roundtrip = 0.0
        day = utcnow().astimezone(NY).date().isoformat()
        for o in self.s["orders"]:
            n, amount = o["filled"], o.get("filled_amount", 0)
            if not n:
                continue
            missing = o.get("commission") is None or o.get("tax") is None
            pending_fees |= missing
            commission = o.get("commission")
            tax = o.get("tax")
            # Estimated only until broker settlement fields arrive; never labeled final costs.
            cost = (
                commission
                if commission is not None
                else amount
                * max(self.s.get("commission_rate") or 0, self.c.buy_commission, self.c.sell_commission)
            )
            cost += (
                tax
                if tax is not None
                else (amount * self.c.sec_fee + n * self.c.other_fees_per_share if o["side"] == "SELL" else 0)
            )
            fees += cost
            if o["side"] == "BUY":
                basis += amount + cost
                qty += n
            else:
                if n > qty:
                    raise ValueError("LIVE_LEDGER_OVERSELL")
                allocated = basis * n / qty
                pnl = amount - cost - allocated
                realized += pnl
                roundtrip += pnl
                basis -= allocated
                qty -= n
                if not qty:
                    if timestamp(o.get("filled_at") or o["created"]).astimezone(NY).date().isoformat() == day:
                        streak = streak + 1 if roundtrip < 0 else 0
                    roundtrip = 0.0
        price = self.market.get("quotes", {}).get("SOXL", {}).get("bid")
        if price is None or not math.isfinite(price) or price <= 0:
            price = basis / qty if qty else 0
        unrealized = qty * price - basis
        self.s.update(
            quantity=qty,
            basis=basis,
            realized=realized,
            fees=fees,
            fees_pending=pending_fees,
            loss_streak=streak,
            unrealized=unrealized,
            pnl=realized + unrealized,
        )
        day = utcnow().astimezone(NY).date().isoformat()
        if self.s["risk_day"] != day:
            self.s.update(risk_day=day, day_start_pnl=self.s["pnl"], daily_halted=False)
        self.s["daily_entries"] = sum(
            o["side"] == "BUY" and timestamp(o["created"]).astimezone(NY).date().isoformat() == day
            for o in self.s["orders"]
        )
        self.s["daily_pnl"] = self.s["pnl"] - self.s["day_start_pnl"]
        limits = self.s.get("limits")
        if limits and self.s["daily_pnl"] <= -limits["max_daily_loss_usd"]:
            self.s["daily_halted"] = True

    async def synchronize(self):
        self.s["synced"] = False
        accounts = await self.client.accounts() if not self.s.get("account_verified") else None
        if accounts is not None:
            account = next((a for a in accounts if str(a["accountSeq"]) == self.c.toss_account_seq), None)
            if not account or account["accountType"] != "BROKERAGE":
                raise ValueError("LIVE_ACCOUNT_NOT_READY")
            fingerprint = identity(self.c.toss_account_seq)
            if self.s["account_hash"] and self.s["account_hash"] != fingerprint:
                raise ValueError("LIVE_ACCOUNT_CHANGED")
            account_identity = identity(account["accountNo"])
            if self.s.get("account_identity") and self.s["account_identity"] != account_identity:
                raise ValueError("LIVE_ACCOUNT_CHANGED")
            self.s.update(
                account_hash=fingerprint,
                account_mask="•••• " + account["accountNo"][-4:],
                account_suffix_hash=identity(account["accountNo"][-4:]),
                account_verified=True,
                account_identity=account_identity,
            )
        # Refresh active orders and same-day finals for late fees/corrections.
        day = utcnow().astimezone(NY).date().isoformat()
        for o in self.s["orders"]:
            if o.get("broker_order_id") and (
                o["status"] not in FINAL
                or o["filled"] > 0
                and (o.get("commission") is None or o.get("tax") is None)
                or timestamp(o["created"]).astimezone(NY).date().isoformat() == day
            ):
                self.apply_remote(o, await self.client.order(o["broker_order_id"]))
            if o.get("cancel_order_id") and not o.get("cancel_final"):
                cancellation = await self.client.order(o["cancel_order_id"])
                if cancellation["status"] == "CANCEL_REJECTED":
                    o["cancel_final"] = True
                    o["cancel_error"] = "LIVE_CANCEL_REJECTED"
                    self.fail("LIVE_CANCEL_REJECTED")
                elif cancellation["status"] in ("CANCELED", "FILLED", "REJECTED"):
                    o["cancel_final"] = True
        self.recompute()
        self.save()  # Broker executions remain durable even if subsequent reads fail.
        holdings = await self.client.holdings()
        matches = [h for h in holdings["items"] if h["symbol"] == "SOXL"]
        actual = sum(float(decimal(h["quantity"])) for h in matches)
        buying = await self.client.buying_power()
        if buying["currency"] != "USD":
            raise ValueError("LIVE_CURRENCY_MISMATCH")
        opens = await self.client.orders("OPEN")
        owned = {
            x for o in self.s["orders"] for x in (o.get("broker_order_id"), o.get("cancel_order_id")) if x
        }
        external = [o for o in opens if o["symbol"] == "SOXL" and o["orderId"] not in owned]
        self.s.update(
            actual_quantity=actual,
            available_usd=float(decimal(buying["cashBuyingPower"])),
            external_orders=bool(external),
        )
        if self.s.get("commission_rate") is None or self.s.get("commission_day") != day:
            rates = await self.client.commissions()
            today = utcnow().date().isoformat()
            valid = [
                decimal(x["commissionRate"])
                for x in rates
                if x["marketCountry"] == "US"
                and (not x.get("startDate") or x["startDate"] <= today)
                and (not x.get("endDate") or x["endDate"] >= today)
            ]
            if len(valid) != 1:
                raise ValueError("LIVE_COMMISSION_UNAVAILABLE")
            self.s.update(commission_rate=float(valid[0]), commission_day=day)
        if abs(actual - self.s["quantity"]) > 1e-8:
            raise ValueError("LIVE_HOLDINGS_MISMATCH")
        if external:
            raise ValueError("LIVE_EXTERNAL_SOXL_ORDER")
        if any(
            o["status"] == "UNKNOWN" or not o.get("broker_order_id") and o["status"] not in FINAL
            for o in self.s["orders"]
        ):
            raise ValueError("LIVE_ORDER_UNKNOWN")
        self.s.update(sync_at=iso(utcnow()), synced=True)
        self.save()

    async def cancel(self, order):
        if not order.get("broker_order_id") or order["status"] in FINAL or order.get("cancel_attempted"):
            return
        order.update(cancel_attempted=True, status="CANCEL_PENDING")
        self.save()
        try:
            response = await self.executor.cancel(order)
            order["cancel_order_id"] = response["orderId"]
        except WriteRejected as e:
            order["cancel_error"] = str(e)
            self.fail("LIVE_CANCEL_REJECTED")
        except Exception:
            order["cancel_error"] = "LIVE_CANCEL_UNKNOWN"
            self.fail("LIVE_CANCEL_UNKNOWN")
        # A cancellation acknowledgement is not a canceled original order.
        self.save()

    async def arm(self, payload):
        if self.s["armed"]:
            raise ValueError("LIVE_ALREADY_ARMED")
        stop_revision = self.stop_revision
        key = hashlib.sha256(payload["token"].encode()).hexdigest()
        review = next((r for r in self.db.records("live_reviews") if r["id"] == key), None)
        if (
            not review
            or review["used"]
            or review["boot"] != self.s["boot"]
            or (utcnow() - timestamp(review["created"])).total_seconds() > 120
        ):
            raise ValueError("LIVE_REVIEW_EXPIRED")
        review["used"] = True
        self.db.record("live_reviews", key, review)
        if payload.get("confirmation") != "실제 돈으로 거래합니다" or not payload.get("acknowledge_risk"):
            raise ValueError("LIVE_CONFIRMATION_REQUIRED")
        if identity(payload.get("account_last4", "")) != self.s.get("account_suffix_hash"):
            raise ValueError("LIVE_ACCOUNT_CONFIRMATION_MISMATCH")
        if (
            review["account_hash"] != identity(self.c.toss_account_seq)
            or review["risk_config"] != self.c.public()
        ):
            raise ValueError("LIVE_REVIEW_CHANGED")
        await self.synchronize()
        if stop_revision != self.stop_revision:
            raise ValueError("LIVE_REVIEW_INTERRUPTED")
        limits = LiveLimits(**review["limits"])
        if self.s["daily_halted"]:
            raise ValueError("LIVE_DAILY_HALTED")
        if self.pending() or self.s["fees_pending"]:
            raise ValueError("LIVE_RECONCILIATION_REQUIRED")
        if limits.budget_usd > self.s["available_usd"] + self.s["basis"]:
            raise ValueError("LIVE_INSUFFICIENT_USD")
        if self.s["quantity"] and self.s["limits"] != limits.model_dump():
            raise ValueError("LIVE_FLAT_REQUIRED_FOR_LIMIT_CHANGE")
        blocked = self.market_gate()
        if blocked:
            raise ValueError(blocked)
        if not self.s["quantity"]:
            blocked = self.entry_gate()
            if blocked:
                raise ValueError(blocked)
        # Re-arming must not reset daily limits, PnL or the permanent ledger.
        self.s.update(
            limits=limits.model_dump(),
            armed=True,
            paused=False,
            phase="ARMED",
            stop_requested=False,
            last_error=None,
            block=None,
            session_day=utcnow().astimezone(NY).date().isoformat(),
        )
        self.save()

    async def submit(self, side, quantity, price, reason):
        if self.pending():
            raise ValueError("PENDING_OR_UNKNOWN_ORDER")
        order = {
            "id": str(uuid4()),
            "client_order_id": str(uuid4()),
            "broker_order_id": None,
            "symbol": "SOXL",
            "side": side,
            "quantity": quantity,
            "filled": 0,
            "filled_amount": 0.0,
            "average_fill": 0.0,
            "commission": None,
            "tax": None,
            "status": "SUBMITTING",
            "limit_price": price,
            "created": iso(utcnow()),
            "reason": reason,
            "strategy": self.s["limits"]["strategy"],
            "mode": "LIVE",
            "session_boot": self.s["boot"],
        }
        if side == "SELL" and "STRATEGY_EXIT" in reason:
            # Keep the exact decision watermark across token/rate-limit waits.
            order["decision_time"] = self.s["last_decision"]
        self.s["orders"].append(order)
        self.save()  # Permanent unique intent exists before any broker write.
        submit_started = time.perf_counter()
        try:
            response = await self.executor.submit(order)
            order.update(broker_order_id=response["orderId"], status="SUBMITTED")
        except WriteRejected as e:
            order.update(status="REJECTED", error=str(e))
            self.fail(str(e))
        except Exception:
            order.update(status="UNKNOWN", error="LIVE_ORDER_UNKNOWN")
            self.fail("LIVE_ORDER_UNKNOWN")
        finally:
            order["broker_response_ms"] = (time.perf_counter() - submit_started) * 1000
        self.save()
        self.next_sync = 0
        return order

    async def decide(self):
        if not self.s["armed"] or not self.s["synced"]:
            return
        bars = self.history.get("SOXL", [])
        if not bars:
            self.s["block"] = "LIVE_WAITING_CANDLES"
            return
        bar = bars[-1]
        if self.s["last_decision"] == bar.time:
            return
        if not 0 <= (utcnow() - timestamp(bar.time)).total_seconds() <= self.c.stale_seconds:
            self.s["block"] = "STALE_CLOSED_BAR"
            return
        blocked = self.market_gate()
        if blocked:
            self.s["block"] = blocked
            return
        self.recompute()
        limits = LiveLimits(**self.s["limits"])
        strategy_block = self.strategy_history_block(bar.time)
        signal = None
        if strategy_block:
            # Price/session/daily protective exits below do not use recovered
            # indicators. Do not recalculate or record a historical signal.
            self.s["block"] = strategy_block
        else:
            signal = STRATEGIES[limits.strategy].generate_signal(self.history, self.s["quantity"] > 0)
            self.s.update(last_signal=signal.dict(), last_decision=bar.time)
            self.save()  # At most one strategy decision per completed candle, including restarts.
        if self.pending():
            self.s["block"] = "PENDING_OR_UNKNOWN_ORDER"
            return
        quote = self.market["quotes"]["SOXL"]
        price = float(Decimal(str(quote["ask"] * 1.0002)).quantize(Decimal(".01"), rounding=ROUND_CEILING))
        qty = self.s["quantity"]
        if qty:
            average = self.s["basis"] / qty
            remaining = market_for_state(self.market, utcnow())["minutes_left"]
            reason = (
                "STOP_LOSS_ON_CLOSE"
                if bar.close <= average * (1 - self.c.stop_loss_pct)
                else "TAKE_PROFIT_ON_CLOSE"
                if bar.close >= average * (1 + self.c.take_profit_pct)
                else "MAX_DAILY_LOSS_EXIT"
                if self.s["daily_halted"]
                else "SESSION_END_EXIT"
                if remaining <= 5
                else "STRATEGY_EXIT"
                if signal is not None and signal.signal == "SELL"
                else None
            )
            if reason:
                available = await self.client.get("sellable-quantity", {"symbol": "SOXL"}, account=True)
                if decimal(available["sellableQuantity"]) < qty:
                    self.fail("LIVE_SELLABLE_MISMATCH")
                    return
                price = float(
                    Decimal(str(quote["bid"] * 0.9998)).quantize(Decimal(".01"), rounding=ROUND_FLOOR)
                )
                await self.submit("SELL", qty, price, [reason])
            return
        if strategy_block:
            return
        if self.s["paused"] or self.s["daily_halted"]:
            self.s["block"] = "LIVE_DAILY_HALTED" if self.s["daily_halted"] else "ENTRIES_PAUSED"
            return
        blocked = self.entry_gate()
        if blocked:
            self.s["block"] = blocked
            return
        if self.s["fees_pending"]:
            self.s["block"] = "LIVE_FEES_PENDING"
            return
        if self.s["loss_streak"] >= self.c.max_consecutive_losses:
            self.s["block"] = "MAX_CONSECUTIVE_LOSSES"
            return
        if self.s["daily_entries"] >= limits.max_entries:
            self.s["block"] = "MAX_TRADES_PER_DAY"
            return
        if market_for_state(self.market, utcnow())["minutes_left"] <= self.c.no_entry_before_close_min:
            self.s["block"] = "CLOSE_ENTRY_CUTOFF"
            return
        if signal.signal != "BUY":
            self.s["block"] = "LIVE_WAITING_SIGNAL"
            return
        power = await self.client.buying_power()  # Last-moment cash-only capacity; no margin/FX endpoints.
        if power["currency"] != "USD":
            raise ValueError("LIVE_CURRENCY_MISMATCH")
        rate = max(self.s["commission_rate"], self.c.buy_commission, self.c.sell_commission)
        c = self.c.model_copy(update={"buy_commission": rate, "sell_commission": rate})
        # The allocation budget cannot grow automatically after profits.
        capital = min(limits.budget_usd, limits.budget_usd + self.s["realized"])
        cash = min(float(decimal(power["cashBuyingPower"])), capital)
        self.s["available_usd"] = float(decimal(power["cashBuyingPower"]))
        qty = min(
            limits.max_shares,
            int(limits.max_order_usd / (price * (1 + rate))),
            RiskManager(c).quantity(capital, cash, price),
        )
        if qty < 1:
            self.s["block"] = "LIVE_BELOW_ONE_SHARE"
            return
        await self.submit("BUY", qty, price, signal.reason)

    async def command(self, cmd):
        payload = cmd["payload"]
        try:
            if (utcnow() - timestamp(cmd["created"])).total_seconds() > 30:
                raise ValueError("COMMAND_EXPIRED")
            action = payload["action"]
            if action == "live_arm":
                await self.arm(payload)
            elif action == "live_stop":
                self.request_stop()
            elif action == "live_pause":
                self.s["paused"] = True
                for o in self.pending():
                    if o["side"] == "BUY":
                        await self.cancel(o)
            elif action == "live_resume":
                if not self.s["armed"] or self.s["daily_halted"]:
                    raise ValueError("LIVE_REVIEW_REQUIRED")
                self.s["paused"] = False
            elif action == "live_cancel":
                self.s["paused"] = True
                for o in self.pending():
                    await self.cancel(o)
            elif action == "live_sync":
                await self.synchronize()
            else:
                raise ValueError("UNKNOWN_COMMAND")
            self.save()
            self.db.acknowledge(cmd["id"], "APPLIED", "OK")
        except Exception as e:
            error = (
                str(e)
                if isinstance(e, ValueError) and str(e).replace("_", "").isalnum()
                else type(e).__name__
            )
            self.db.acknowledge(cmd["id"], "FAILED", error)

    async def step(self):
        for cmd in self.db.pending():
            if cmd["payload"].get("action", "").startswith("live_"):
                await self.command(cmd)
        if not self.s["available"]:
            self.save()
            return
        if time.monotonic() >= self.next_sync:
            self.next_sync = time.monotonic() + (5 if self.s["armed"] or self.pending() else 15)
            try:
                await self.synchronize()
            except Exception as e:
                self.s["synced"] = False
                code = (
                    str(e)
                    if isinstance(e, ValueError) and str(e).replace("_", "").isalnum()
                    else "LIVE_SYNC_FAILED"
                )
                self.fail(code)
        day = utcnow().astimezone(NY).date().isoformat()
        if self.s["armed"] and self.s["session_day"] != day:
            self.request_stop("LIVE_SESSION_EXPIRED")
        if self.s["armed"] and (self.market.get("ws_status") != "CONNECTED" or self.market.get("kill_level")):
            self.request_stop(
                "WEBSOCKET_DISCONNECTED" if not self.market.get("kill_level") else "KILL_SWITCH"
            )
        for o in self.pending():
            expired = (utcnow() - timestamp(o["created"])).total_seconds() > self.c.max_order_age_seconds
            if (
                self.s["stop_requested"]
                or expired
                or o["side"] == "BUY"
                and self.entry_gate()
                or (self.s["paused"] or self.s["daily_halted"])
                and o["side"] == "BUY"
            ):
                await self.cancel(o)
        await self.decide()
        self.save()

    async def run(self):
        try:
            while not self.stopping:
                try:
                    await self.step()
                except Exception:
                    self.fail("LIVE_WORKER_ERROR")
                await asyncio.sleep(1)
        finally:
            self.request_stop("LIVE_PROCESS_STOPPED")
