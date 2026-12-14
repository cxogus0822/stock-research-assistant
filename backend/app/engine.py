"""Standalone execution worker. The web server can restart independently."""

import asyncio
import copy
import hashlib
import json
import math
import re
import signal
import socket
import sys
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp, utcnow
from backend.app.entry_history import (
    EntryRiskGuard,
    entry_history_block,
    evaluate_entry_history,
    required_inputs,
)
from backend.app.live import LiveEngine
from backend.app.market import NY, market_for_state, regular_bar, synthetic_bars
from backend.app.market_capture import open_market_capture
from backend.app.microstructure import Microstructure
from backend.app.orders import ACTIVE, transition
from backend.app.paper_broker_transport import (
    PaperBrokerTransport,
    PaperOnlyLive,
    validate_borrowed_paper_client,
)
from backend.app.paper_price_risk import observe_paper_closed_bar, observe_paper_trade
from backend.app.portfolio import PaperPortfolio, log
from backend.app.price_validation import PriceValidation
from backend.app.runtime_history_repair import plan_repair
from backend.app.storage import Store
from backend.app.strategies import STRATEGIES
from backend.app.toss import BrokerError, TossClient, TossStream


def safe_broker_error_code(error):
    """Expose only explicitly reviewed broker codes, never response text or URLs."""
    if isinstance(error, BrokerError):
        code = str(error)
        if code in {
            "CREDENTIALS_MISSING",
            "ACCOUNT_SEQ_MISSING",
            "API_TIMEOUT_OR_NETWORK",
            "RATE_LIMIT_EXCEEDED",
            "INVALID_API_ENVELOPE",
            "PAGINATION_STALLED",
            "CANDLE_DUPLICATE_CONFLICT",
            "CANDLE_RESPONSE_INVALID",
            "CANDLE_REQUEST_INVALID",
            "CANDLE_RANGE_INVALID",
            "CANDLE_RECEIPT_INVALID",
            "API_RETRY_EXHAUSTED",
        } or re.fullmatch(r"(?:AUTH|API)_HTTP_[0-9]{3}", code):
            return code
    return type(error).__name__


class TradingEngine:
    def __init__(self, config: Settings, store: Store, *, broker_transport=None, paper_only=False,
                 paper_profile_id=None, broker_client=None, noise_options=None):
        self.paper_only = paper_only
        if paper_profile_id is not None and not paper_only:
            raise ValueError("PAPER_PROFILE_REQUIRES_PAPER_ONLY")
        if paper_profile_id is not None and (
            not isinstance(paper_profile_id, str)
            or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", paper_profile_id) is None
        ):
            raise ValueError("PAPER_PROFILE_ID_INVALID")
        self._borrowed_client = broker_client is not None
        if self._borrowed_client:
            if paper_only is not True or broker_transport is not None:
                raise ValueError("PAPER_BROKER_CLIENT_INVALID")
            validate_borrowed_paper_client(broker_client, config)
        options = None
        if noise_options is not None:
            from backend.app.paper_noise_engine import NoiseEngineAdapter
            from backend.app.paper_noise_engine import noise_options as checked_noise_options

            options = checked_noise_options(config, noise_options, paper_only=paper_only,
                                            profile_id=paper_profile_id, broker_client=broker_client)
        self.noise = None
        self._noise_adapter = None
        self.c = config
        self.db = store
        saved = store.load()
        # A persistent paper ledger must not be silently adopted by another
        # profile, a connection probe, or the normal live-capable engine.
        saved_profile = saved.get("paper_profile_id") if saved else None
        if (saved is not None and paper_profile_id is not None and saved_profile != paper_profile_id
                or saved_profile is not None and saved_profile != paper_profile_id):
            raise ValueError("PAPER_PROFILE_LEDGER_MISMATCH")
        if paper_profile_id is not None and saved is None and any(
            store.records(kind) for kind in ("orders", "fills", "trades", "positions", "account_snapshots")
        ):
            raise ValueError("PAPER_PROFILE_STATE_MISSING")
        if saved and saved["source"] != config.data_source:
            raise ValueError(
                "DATA_SOURCE_CHANGED: use a separate DATABASE_URL to keep demo and real paper ledgers separate"
            )
        if options is None and saved and (saved.get("strategy") == "noise_area"
                                           or "noise_runtime" in saved or "noise_area" in saved):
            raise ValueError("PAPER_NOISE_OPTIONS_REQUIRED")
        if options is not None and (saved is None or saved.get("strategy") != "noise_area"):
            raise ValueError("PAPER_NOISE_FUNDED_LEDGER_REQUIRED")
        self.p = PaperPortfolio(config, saved, observe_directional=options is None)
        self.p.risk = EntryRiskGuard(self.p.risk)
        self.micro = Microstructure(config)
        self.s = self.p.s
        if options is not None:
            self._noise_adapter = NoiseEngineAdapter(self, options, as_of=utcnow())
            self.noise = self._noise_adapter.session
        if paper_profile_id is not None:
            self.s["paper_profile_id"] = paper_profile_id
        self.price_validation = PriceValidation(
            self.s.setdefault("price_validation", {}), config.micro_quote_age_seconds
        )
        self.s["config"] = config.public()
        self.s["ws_status"] = "DISCONNECTED"
        self.s["reconciled"] = False
        self.s.setdefault("paper_exit_intent", None)
        self.s["worker_status"] = "STARTING"
        self.s.setdefault("worker_error", None)
        self.history: dict[str, list[Bar]] = {symbol: [] for symbol in config.symbols}
        # Closed histories survive restart; no entries before continuity check.
        for raw in self.s.get("history", []):
            b = Bar(**raw)
            self.history[b.symbol].append(b)
        self.update_entry_history()
        if paper_only:
            self.live = PaperOnlyLive(store, profile_id=paper_profile_id)
        if paper_only and config.data_source == "toss" and not self._borrowed_client:
            broker_transport = PaperBrokerTransport(broker_transport)
        if self._borrowed_client:
            self.client = broker_client
        elif config.data_source != "toss":
            self.client = None
        elif broker_transport is None:
            self.client = TossClient(config)
        else:
            self.client = TossClient(config, transport=broker_transport)
        self.queue = asyncio.Queue(maxsize=5000)
        self._repair_inflight = {}
        self._repair_not_before = {}
        self.market_capture = None
        self.stopping = False
        self._logged: set[str] = set()
        if not paper_only:
            self.live = LiveEngine(config, store, self.client, self.s, self.history)
        if config.data_source == "toss":
            # A power loss bypasses run() cleanup. Never inherit permission to
            # trade from the last snapshot when a new worker starts.
            self.s.update(running=False, paused=True)
            self.paper_safety_sweep()  # Preserve an unfinished exit before cancelling its old order.
            if self.noise is None:
                self.p.cancel()
            self.s["last_block"] = "PAPER_START_REQUIRED"
            log(self.s, "SYSTEM", "시세 연결만 시작 · 모의매매는 시작 및 매수 재개 후 진행")
        log(self.s, "SYSTEM", "모의매매 엔진 시작 · 실거래는 별도 확인 후 시작 가능")

    @property
    def noise_binding(self):
        return self._noise_adapter.binding if self._noise_adapter is not None else None

    def persist(self, command=None):
        if self.noise is not None:
            return self.noise.persist(utcnow(), command=command)
        self.s["heartbeat"] = iso(utcnow())
        self.s["bars"] = [x.dict() for x in self.history["SOXL"][-400:]]
        self.s["history"] = [x.dict() for v in self.history.values() for x in v[-900:]]
        rows = []
        for kind, key in [("orders", "id"), ("fills", "id"), ("trades", "id")]:
            rows.extend((kind, x[key], x) for x in self.s[kind])
        for x in self.s["logs"]:
            key = x.get("id", x["time"] + x["message"])
            if key not in self._logged:
                rows.append(("risk_events" if x["category"] == "RISK" else "system_events", key, x))
        if self.s["signal"]:
            rows.append(("strategy_signals", self.s["signal"]["timestamp"], self.s["signal"]))
        if self.s.get("decision"):
            rows.append(("directional_decisions", self.s["decision"]["timestamp"], self.s["decision"]))
        if self.s["equity_curve"]:
            rows.append(("account_snapshots", self.s["equity_curve"][-1]["time"], self.s["equity_curve"][-1]))
        rows.append(("positions", "SOXL", self.s["position"]))
        self.db.save(self.s, rows, command)
        self._logged = {x.get("id", x["time"] + x["message"]) for x in self.s["logs"]}

    def command(self, cmd):
        if self._noise_adapter is not None:
            return self._noise_adapter.command(cmd, now=utcnow())
        payload = cmd["payload"]
        action = payload["action"]
        error = None
        try:
            if self.paper_only and action.startswith("live_"):
                raise ValueError("PAPER_ONLY_LIVE_DISABLED")
            if self.s.get("paper_profile_id") is not None and action in {
                "strategy", "execution_mode", "toggle_strategy",
            }:
                raise ValueError("PAPER_PROFILE_POLICY_FROZEN")
            if (utcnow() - timestamp(cmd["created"])).total_seconds() > 30:
                raise ValueError("COMMAND_EXPIRED")
            if action == "start":
                self.s["running"] = True
            elif action == "stop":
                self.live.request_stop("LIVE_USER_STOP")
                self.s["running"] = False
                self.p.cancel()
            elif action == "pause":
                self.s["paused"] = True
                for o in self.s["orders"]:
                    if o["side"] == "BUY" and o["status"] in ("SUBMITTED", "OPEN", "PARTIALLY_FILLED"):
                        o["status"] = "CANCELLED"
            elif action == "resume":
                if self.s["kill_level"]:
                    raise ValueError("RESET_KILL_FIRST")
                self.s["paused"] = False
            elif action == "cancel":
                self.p.cancel()
            elif action == "kill":
                self.live.request_stop("KILL_SWITCH")
                self.p.kill(payload.get("level", 2))
            elif action == "reset_kill":
                self.s["kill_level"] = 0
                self.s["paused"] = True
            elif action == "strategy":
                name = payload.get("strategy")
                if name not in STRATEGIES and name != "directional":
                    raise ValueError("UNKNOWN_STRATEGY")
                if self.s["position"]["quantity"] or any(o["status"] in ACTIVE for o in self.s["orders"]):
                    raise ValueError("FLATTEN_AND_CANCEL_BEFORE_STRATEGY_CHANGE")
                self.s["strategy"] = name
                self.update_entry_history()
            elif action == "execution_mode":
                from backend.app.execution import ExecutionPolicy

                mode = payload.get("execution_mode")
                if mode not in ExecutionPolicy.MODES:
                    raise ValueError("INVALID_EXECUTION_MODE")
                if self.s["position"]["quantity"] or any(o["status"] in ACTIVE for o in self.s["orders"]):
                    raise ValueError("FLATTEN_AND_CANCEL_BEFORE_STRATEGY_CHANGE")
                self.s["execution_mode"] = mode
            elif action == "toggle_strategy":
                name = payload.get("strategy")
                if name not in STRATEGIES and name != "directional":
                    raise ValueError("UNKNOWN_STRATEGY")
                enabled = self.s["enabled_strategies"]
                if name in enabled:
                    enabled.remove(name)
                else:
                    enabled.append(name)
            else:
                raise ValueError("UNKNOWN_COMMAND")
            log(self.s, "SYSTEM", "Control applied: " + action)
        except ValueError as e:
            error = str(e)
        self.persist((cmd["id"], "FAILED" if error else "APPLIED", error or "OK"))

    def update_entry_history(self, now=None):
        if self._noise_adapter is not None:
            return self._noise_adapter.history_status(now or utcnow())
        if self.c.data_source == "toss":
            self.s["entry_history"] = evaluate_entry_history(
                self.history,
                symbols=required_inputs(self.s["strategy"], self.c.symbols),
                now=now or utcnow(),
                stale_seconds=self.c.stale_seconds,
            )

    def paper_safety_sweep(self, now=None):
        """Clock-driven paper safeguards; never fabricate a fill or call a broker.

        Demo/replay clocks are advanced by their bars, not the wall clock. A
        durable exit intent survives order expiry, disconnect and restart until
        the position is flat. Fresh quotes and a later trade are still needed.
        """
        if self.c.data_source != "toss":
            return False
        now = now or utcnow()
        if self._noise_adapter is not None:
            return self._noise_adapter.sweep(now)
        s = self.s
        changed = False
        market = market_for_state(s, now)
        micro = self.micro.snapshot(now)
        s["microstructure"] = micro
        q = s["quotes"].get("SOXL", {})
        valid_price = (
            isinstance(q.get("price"), (int, float)) and math.isfinite(q["price"]) and q["price"] > 0
        )
        tick_age = (now - timestamp(s["last_tick"])).total_seconds() if s["last_tick"] else float("inf")
        ready = (
            s["ws_status"] == "CONNECTED"
            and s["reconciled"]
            and 0 <= tick_age <= self.c.stale_seconds
            and micro["quote_valid"]
            and valid_price
            and not self.price_validation.quarantined("SOXL")
        )
        held = s["position"]["quantity"]
        if not held and s.get("paper_exit_intent"):
            s["paper_exit_intent"] = None
            changed = True
        if held and not s.get("paper_exit_intent"):
            reason = None
            pending_exit = next(
                (o for o in s["orders"] if o["side"] == "SELL" and o["status"] in ACTIVE), None
            )
            if pending_exit:
                reason = (pending_exit.get("reason") or ["UNFILLED_EXIT_RECOVERY"])[0]
            elif s.get("daily_halted"):
                reason = "MAX_DAILY_LOSS_EXIT"
            # A known exchange close is required; a missing calendar alone is insufficient.
            elif market.get("end") and now >= timestamp(market["end"]) - timedelta(minutes=5):
                reason = "SESSION_END_EXIT"
            elif (
                s.get("position", {}).get("entry_time")
                and timestamp(s["position"]["entry_time"]).astimezone(NY).date() < now.astimezone(NY).date()
            ):
                reason = "OVERNIGHT_POSITION_RECOVERY"
            if reason:
                s["paper_exit_intent"] = {"reason": reason, "created": iso(now)}
                log(s, "RISK", "PAPER EXIT REQUIRED · " + reason, iso(now))
                changed = True
        for order in s["orders"]:
            if order["status"] not in {"SUBMITTED", "OPEN", "PARTIALLY_FILLED"}:
                continue
            age = (now - timestamp(order.get("signal_created", order["created"]))).total_seconds()
            prior_day = timestamp(order["created"]).astimezone(NY).date() != now.astimezone(NY).date()
            entry_blocked = order["side"] == "BUY" and (
                not ready
                or entry_history_block(s, now, self.c.stale_seconds)
                or not market["open"]
                or market["minutes_left"] <= self.c.no_entry_before_close_min
                or not s["running"]
                or s["paused"]
                or s["kill_level"]
                or s.get("daily_halted")
                or s.get("paper_exit_intent")
            )
            if age >= self.c.max_order_age_seconds or prior_day or entry_blocked:
                if held and order["side"] == "SELL" and not s.get("paper_exit_intent"):
                    s["paper_exit_intent"] = {"reason": "UNFILLED_EXIT_RECOVERY", "created": iso(now)}
                transition(order, "CANCEL_PENDING")
                transition(order, "CANCELLED")
                log(s, "ORDER", "PAPER SAFETY CANCEL · expired or entry feed unavailable", iso(now))
                changed = True
        if (
            held
            and s.get("paper_exit_intent")
            and ready
            and market["open"]
            and s["running"]
            and not s["kill_level"]
            and not any(o["status"] in ACTIVE for o in s["orders"])
        ):
            self.p.order(
                "SELL", held, q["price"], iso(now), [s["paper_exit_intent"]["reason"]], mode="MARKET"
            )
            changed = True
        return changed

    def record_price_validation_events(self):
        changed = bool(self.price_validation.events)
        for event in self.price_validation.events:
            code = "PRICE_JUMP_" + event["status"]
            log(
                self.s,
                "RISK" if event["status"] == "QUARANTINED" else "SYSTEM",
                code + " · " + event["symbol"] + " · " + event["reason"],
                event["updated_at"],
            )
            if event["status"] != "QUARANTINED" and self.s["last_block"] == "PRICE_JUMP_QUARANTINED":
                self.s["last_block"] = code
        self.price_validation.events.clear()
        return changed

    def ingest(self, bars: list[Bar], simulate=False):
        if self.noise is not None:
            raise RuntimeError("PAPER_NOISE_LEGACY_BARS_FORBIDDEN")
        new_soxl = None
        changed = False
        for b in sorted(bars, key=lambda x: (x.time, x.symbol == "SOXL")):
            try:
                b.validate()
            except ValueError:
                changed = True
                self.s["last_block"] = "INVALID_BAR"
                log(self.s, "WARNING", "Invalid bar quarantined · " + b.symbol)
                continue
            if not regular_bar(b):
                continue
            hist = self.history[b.symbol]
            if hist and b.time <= hist[-1].time:
                continue
            if hist and not self.price_validation.allow(
                b.symbol,
                b.close,
                timestamp(b.time),
                hist[-1].close,
                timestamp(hist[-1].time),
                utcnow(),
                self.s["quotes"].get(b.symbol, {}),
                kind="bar",
            ):
                self.s["last_block"] = "PRICE_JUMP_QUARANTINED"
                changed = True
                self.record_price_validation_events()
                continue
            changed = self.record_price_validation_events() or changed
            hist.append(b)
            changed = True
            self.history[b.symbol] = hist[-900:]
            self.db.record("bars", b.symbol + ":" + b.time, b.dict())
            if simulate:
                day = timestamp(b.time).astimezone(NY).date()
                previous = [x for x in hist if timestamp(x.time).astimezone(NY).date() < day]
                first = previous[-1].close if previous else hist[0].open
                self.s["quotes"][b.symbol] = {
                    "price": b.close,
                    "change_pct": (b.close / first - 1) * 100,
                    "bid": b.close * (1 - self.c.spread_bps / 20000),
                    "ask": b.close * (1 + self.c.spread_bps / 20000),
                    "volume": b.volume,
                    "time": b.time,
                    "spread_estimated": True,
                }
            if b.symbol == "SOXL":
                new_soxl = b
        if changed and not simulate:
            self.update_entry_history()
        if new_soxl:
            self.s["last_tick"] = new_soxl.time if simulate else self.s["last_tick"]
            # Never trade historical catch-up bars; real decisions need a fresh completed bar.
            fresh = (
                simulate or 0 <= (utcnow() - timestamp(new_soxl.time)).total_seconds() <= self.c.stale_seconds
            )
            if fresh:
                connected = (
                    self.s["ws_status"] == "CONNECTED"
                    and self.s["reconciled"]
                    and not self.price_validation.quarantined("SOXL")
                )
                if not simulate:
                    self.s["microstructure"] = self.micro.snapshot(utcnow())
                self.p.on_bar(new_soxl, self.history, connected, None if simulate else utcnow())
                if not simulate:
                    changed = observe_paper_closed_bar(self.p, new_soxl, received_at=utcnow()) or changed
            else:
                self.s["last_block"] = "STALE_CLOSED_BAR"
            self.s["market_time"] = new_soxl.time
        changed = self.paper_safety_sweep() or changed
        if changed:
            self.persist()

    async def demo(self):
        bars = await asyncio.to_thread(synthetic_bars, 12)
        groups = {}
        for b in bars:
            groups.setdefault(b.time, []).append(b)
        self.s["ws_status"] = "CONNECTED"
        self.s["reconciled"] = True
        last = self.s["market_time"]
        times = list(groups)
        if not last:
            for t in times[:90]:
                for b in groups[t]:
                    self.history[b.symbol].append(b)
            times = times[90:]
        for t in times:
            if last and t <= last:
                continue
            await self.queue.put(("bars", groups[t]))
            await asyncio.sleep(self.c.demo_interval_seconds)
        await self.queue.put(("status", "REPLAY_COMPLETE"))

    async def reconcile(self):
        assert self.client
        snapshot = {
            "source": "broker_direct",
            "updated": iso(utcnow()),
            "holdings": None,
            "buying_power": None,
            "commissions": None,
        }
        if self.c.toss_account_seq and self.noise is None:
            # Read broker state independently of PAPER positions. Never overwrite one with the other.
            await self.client.accounts()  # account numbers never serialized to browser/log
            snapshot["holdings"] = await self.client.holdings()
            snapshot["buying_power"] = await self.client.buying_power()
            snapshot["commissions"] = await self.client.commissions()
            opens = await self.client.orders("OPEN")
            closed = await self.client.orders("CLOSED")
            # Audit only; this release does not manage broker orders.
            snapshot["open_order_count"] = len(opens)
            snapshot["closed_order_count"] = len(closed)
        snapshot["calendar"] = await self.client.calendar(utcnow().astimezone(NY).date().isoformat())
        await self.queue.put(("reconciled", snapshot))

    async def toss_bars(self):
        if self._noise_adapter is not None:
            return await self._noise_adapter.poll_prefix()
        assert self.client
        while True:
            try:
                day = utcnow().astimezone(NY).date().isoformat()
                cached = (self.s.get("broker_account") or {}).get("calendar", {}).get("today", {})
                if cached.get("date") != day:
                    await self.queue.put(("calendar", await self.client.calendar(day)))
                allbars = []
                for symbol in self.c.symbols:
                    fetched = await self.client.candles(symbol)
                    received_at = utcnow()
                    complete = [b for b in fetched if timestamp(b.time) <= received_at]
                    allbars.extend(complete)
                    # Preserve each request's receipt time; later symbols and queue
                    # delays must not make earlier data look newly received.
                    await self.queue.put(("rest_reference", (complete, received_at)))
                await self.queue.put(("bars", allbars))
                # Normal observations go first. At most one bounded historical
                # request per cycle shares this client's token and rate limit.
                await self.queue_history_repair()
            except Exception as e:
                await self.queue.put(("error", safe_broker_error_code(e)))
            await asyncio.sleep(10)

    def history_repair_request(self, symbol, now):
        """Find actual missing minute ends only through already-known history."""
        if self.noise is not None:
            return None
        market = market_for_state(self.s, now)
        if market.get("error") or not market.get("open") or not market.get("start"):
            return None
        if self.price_validation.quarantined(symbol):
            return None
        bars = self.history.get(symbol, [])
        if not bars:
            return None
        try:
            start = timestamp(market["start"])
            cutoff = timestamp(bars[-1].time)
            if (
                cutoff.astimezone(NY).date() != now.astimezone(NY).date()
                or not start < cutoff <= now
                or cutoff.second
                or cutoff.microsecond
            ):
                return None
            expected = {
                start + timedelta(minutes=i) for i in range(1, int((cutoff - start).total_seconds() / 60) + 1)
            }
            observed = {timestamp(b.time) for b in bars}
        except (ValueError, TypeError, OverflowError):
            return None
        if not expected - observed:
            return None
        return {
            "id": uuid4().hex,
            "symbol": symbol,
            "day": now.astimezone(NY).date().isoformat(),
            "requested_at": iso(now),
            "start": iso(start + timedelta(minutes=1)),
            "cutoff": iso(cutoff),
            "missing_before": len(expected - observed),
        }

    async def queue_history_repair(self):
        """Read-only backfill; it never authenticates another client or emits a quote."""
        if not self.client or self.noise is not None:
            return False
        # Least-recently attempted eligible symbols go first. Fixed-order
        # retries could starve the last symbol when a cycle takes >10 seconds.
        symbols = sorted(self.c.symbols, key=lambda s: self._repair_not_before.get(s, 0))
        for symbol in symbols:
            if symbol in self._repair_inflight or time.monotonic() < self._repair_not_before.get(symbol, 0):
                continue
            request = self.history_repair_request(symbol, utcnow())
            if not request:
                continue
            self._repair_not_before[symbol] = time.monotonic() + 60
            self._repair_inflight[symbol] = request
            try:
                response = await self.client.candle_history(
                    symbol,
                    before=request["cutoff"],
                    start=request["start"],
                    max_pages=3,
                )
                event = {"request": request, "response": response}
            except asyncio.CancelledError:
                self._repair_inflight.pop(symbol, None)
                raise
            except Exception as error:
                event = {"request": request, "error": safe_broker_error_code(error)}
            await self.queue.put(("history_repair", event))
            return True
        return False

    def apply_history_repair(self, event, now=None):
        """Commit backfilled inputs atomically, without replaying past decisions."""
        if self.noise is not None:
            raise RuntimeError("PAPER_NOISE_LEGACY_REPAIR_FORBIDDEN")
        now = now or utcnow()
        request = event.get("request") or {}
        symbol = request.get("symbol")
        # Only the internal read-only producer can deliver a matching request.
        if symbol not in self.history or self._repair_inflight.get(symbol) != request:
            return False
        self._repair_inflight.pop(symbol, None)
        inserted, merged, plan = (), tuple(self.history[symbol]), None
        response = event.get("response") or {}
        if not isinstance(response, dict):
            response = {}
        status, reason = "BLOCKED", "HISTORY_RESPONSE_INVALID"
        if request["day"] != now.astimezone(NY).date().isoformat():
            reason = "HISTORY_SESSION_CHANGED"
        elif event.get("error"):
            status, reason = "FAILED", event["error"]
        else:
            try:
                if (
                    response["symbol"] != symbol
                    or timestamp(response["before"]) != timestamp(request["cutoff"])
                    or timestamp(response["start"]) != timestamp(request["start"])
                    or not timestamp(request["requested_at"])
                    <= timestamp(response["started_at"])
                    <= timestamp(response["completed_at"])
                    <= now
                ):
                    raise ValueError("HISTORY_RESPONSE_INVALID")
                pages = response["pages"]
                if not isinstance(pages, list) or not 1 <= len(pages) <= 3:
                    raise ValueError("HISTORY_RESPONSE_INVALID")
                receipt_times = []
                for page_number, page in enumerate(pages, 1):
                    received = timestamp(page["received_at"])
                    if (
                        type(page["page"]) is not int
                        or page["page"] != page_number
                        or not re.fullmatch(r"[a-f0-9]{64}", page["payload_sha256"])
                        or not timestamp(response["started_at"])
                        <= received
                        <= timestamp(response["completed_at"])
                        or receipt_times
                        and received < receipt_times[-1]
                    ):
                        raise ValueError("HISTORY_RESPONSE_INVALID")
                    receipt_times.append(received)
                plan = plan_repair(
                    self.history,
                    symbol,
                    response["bars"],
                    cutoff=timestamp(request["cutoff"]),
                    received_at=min(receipt_times),
                    now=now,
                    price_validation=self.s.get("price_validation", {}),
                )
                status, reason = plan.status, plan.reason
                inserted, merged = plan.inserted, plan.merged_history
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                status, reason = "BLOCKED", "HISTORY_RESPONSE_INVALID"
        page_fields = {
            "page",
            "received_at",
            "payload_sha256",
            "payload_bytes",
            "requested_before",
            "cursor_sha256",
            "next_cursor_sha256",
            "bar_count",
            "unique_bars_so_far",
            "first_time",
            "last_time",
        }
        source_pages = response.get("pages")
        safe_pages = (
            [{k: v for k, v in p.items() if k in page_fields} for p in source_pages if isinstance(p, dict)]
            if isinstance(source_pages, list)
            else []
        )
        metadata = {
            "request": request,
            "status": status,
            "reason": reason,
            "applied_at": iso(now),
            "inserted_count": len(inserted),
            "bars_committed": bool(inserted),
            "missing_count": len(plan.missing_times) if plan and status != "BLOCKED" else None,
            "validation": plan.audit if plan else {},
            "pages": safe_pages,
            "stop_reason": response.get("stop_reason"),
        }
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "status": status,
                    "reason": reason,
                    "cutoff": request["cutoff"],
                    "missing_count": metadata["missing_count"],
                    "page_hashes": [
                        p.get("payload_sha256") for p in metadata["pages"] if isinstance(p, dict)
                    ],
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        previous = self.s.get("history_repair", {}).get(symbol, {})
        if not inserted and previous.get("fingerprint") == fingerprint:
            return False
        report = {
            "status": status,
            "reason": reason,
            "observed_at": iso(now),
            "cutoff": request["cutoff"],
            "inserted_count": len(inserted),
            "missing_count": metadata["missing_count"],
            "fingerprint": fingerprint,
            "audit_id": request["id"],
        }
        snapshot = copy.deepcopy(self.s)
        snapshot.setdefault("history_repair", {})[symbol] = report
        snapshot["heartbeat"] = iso(now)
        if inserted:
            histories = {**self.history, symbol: list(merged)}
            snapshot["history"] = [b.dict() for values in histories.values() for b in values[-900:]]
            snapshot["bars"] = [b.dict() for b in histories["SOXL"][-400:]]
            # Only a later completed SOXL minute may use newly recovered inputs.
            known_soxl = histories["SOXL"][-1].time if histories["SOXL"] else request["cutoff"]
            barrier = max(timestamp(known_soxl), timestamp(request["cutoff"]))
            if snapshot.get("history_repair_wait_after"):
                barrier = max(barrier, timestamp(snapshot["history_repair_wait_after"]))
            snapshot["history_repair_wait_after"] = iso(barrier)
        rows = [("bars", symbol + ":" + b.time, b.dict()) for b in inserted]
        rows.append(("history_repairs", request["id"], metadata))
        try:
            self.db.save(snapshot, rows, strict_bars=True)
        except ValueError as error:
            if str(error) != "HISTORY_REVISION_CONFLICT":
                raise
            if previous.get("fingerprint") == "durable-conflict:" + fingerprint:
                return False
            # Nothing was committed and RAM is still unchanged. Record only the
            # rejection in a fresh atomic snapshot, never replace durable prices.
            rejected = copy.deepcopy(self.s)
            report.update(
                status="BLOCKED", reason="HISTORY_REVISION_CONFLICT", inserted_count=0, missing_count=None
            )
            report["fingerprint"] = "durable-conflict:" + fingerprint
            rejected.setdefault("history_repair", {})[symbol] = report
            rejected["heartbeat"] = iso(now)
            metadata.update(
                status="BLOCKED",
                reason="HISTORY_REVISION_CONFLICT",
                inserted_count=0,
                missing_count=None,
                bars_committed=False,
            )
            self.db.save(rejected, [("history_repairs", request["id"], metadata)])
            self.s.update(history_repair=rejected["history_repair"], heartbeat=rejected["heartbeat"])
            return True
        if inserted:
            self.history[symbol] = list(merged)  # Keep LiveEngine's shared dict.
            for key in ("history", "bars", "history_repair_wait_after"):
                self.s[key] = snapshot[key]
        self.s.update(history_repair=snapshot["history_repair"], heartbeat=snapshot["heartbeat"])
        return True

    def ws_message(self, msg):
        topic = msg["topic"]
        data = msg["data"]
        symbol = topic.split(":")[-1]
        if topic.startswith("personal:order:"):
            log(self.s, "ORDER", "Broker order event observed · paper ledger unchanged")
            return
        if symbol not in self.c.symbols:
            return
        q = self.s["quotes"].setdefault(symbol, {})
        if topic.startswith("trade:"):
            received_at = utcnow()
            px = float(data["price"])
            vol = float(data["volume"])
            ts = timestamp(data["timestamp"])
            if (
                not math.isfinite(px)
                or px <= 0
                or not math.isfinite(vol)
                or vol < 0
                or (received_at - ts).total_seconds() > self.c.stale_seconds
                or ts > received_at
            ):
                self.s["last_block"] = "INVALID_OR_STALE_TICK"
                return
            if q.get("time") and ts < timestamp(q["time"]):
                return
            if not self.price_validation.allow(
                symbol,
                px,
                ts,
                q.get("price"),
                timestamp(q["time"]) if q.get("time") else None,
                utcnow(),
                q,
            ):
                self.s["last_block"] = "PRICE_JUMP_QUARANTINED"
                changed = self.record_price_validation_events()
                changed = self.paper_safety_sweep() or changed
                if changed:
                    self.persist()
                return
            price_state_changed = self.record_price_validation_events()
            if symbol == "SOXL" and not self.micro.on_trade(px, vol, ts):
                return
            q.update(
                price=px, time=iso(ts), volume=float(data["volume"]), change_pct=None, spread_estimated=False
            )
            if symbol == "SOXL":
                self.s["last_tick"] = iso(ts)
                if self._noise_adapter is not None:
                    self._noise_adapter.trade(price=px, volume=vol, event_time=ts, received_at=received_at)
                    if price_state_changed:
                        self.persist()
                    return
                # Real-data paper orders execute against a subsequent trade and fresh quote.
                changed = (
                    observe_paper_trade(self.p, price=px, volume=vol, event_time=ts, received_at=received_at)
                    or price_state_changed
                )
                changed = self.paper_safety_sweep() or changed
                micro = self.micro.snapshot(utcnow())
                quote_age = (
                    (ts - timestamp(q["quote_time"])).total_seconds() if q.get("quote_time") else float("inf")
                )
                if (
                    self.s["ws_status"] == "CONNECTED"
                    and self.s["reconciled"]
                    and market_for_state(self.s, ts)["open"]
                ):
                    if (
                        micro["quote_valid"]
                        and 0 <= quote_age <= self.c.micro_quote_age_seconds
                        and q.get("bid")
                        and q.get("ask")
                    ):
                        bar = Bar("SOXL", iso(ts), px, px, px, px, float(data["volume"]), "toss_tick")
                        before = [(o["id"], o["status"], o["filled"]) for o in self.s["orders"]]
                        self.p.execute_pending(bar, q["bid"], q["ask"])
                        after = [(o["id"], o["status"], o["filled"]) for o in self.s["orders"]]
                        changed = changed or before != after
                    else:
                        self.s["last_block"] = "STALE_ORDERBOOK"
                if changed:
                    self.persist()
            elif price_state_changed:
                self.persist()
        elif topic.startswith("orderbook:"):
            if symbol == "SOXL":
                had_quote = self.micro.book is not None or any(
                    key in q for key in ("bid", "ask", "quote_time")
                )
                try:
                    valid_quote = self.micro.on_quote(data, utcnow())
                except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                    # Parsing failures must invalidate the old book just like rejected quotes.
                    valid_quote = False
                if not valid_quote:
                    # Invalidate only depth; previously observed trades remain valid history.
                    self.micro.book = None
                    for key in ("bid", "ask", "quote_time"):
                        q.pop(key, None)
                    self.s["microstructure"] = self.micro.snapshot(utcnow())
                    self.s["last_block"] = "INVALID_OR_STALE_ORDERBOOK"
                    changed = self.paper_safety_sweep()
                    if had_quote or changed:
                        self.persist()
                    return
                self.s["microstructure"] = self.micro.snapshot(utcnow())
            if symbol == "SOXL":
                # Use the same validated, positive-size best levels as the
                # execution gate; raw zero-size levels are not quote prices.
                bids = [self.micro.book["bid"]]
                asks = [self.micro.book["ask"]]
            else:
                bids = [float(x["price"]) for x in data["bids"]]
                asks = [float(x["price"]) for x in data["asks"]]
            if bids and asks and 0 < max(bids) <= min(asks):
                q.update(bid=max(bids), ask=min(asks), quote_time=data["timestamp"])
                if self.noise is not None:
                    return  # MARKET-only Noise execution needs a later trade, never a book refresh.
                if symbol == "SOXL" and self.s["ws_status"] == "CONNECTED" and self.s["reconciled"]:
                    if (
                        self.s["microstructure"]["quote_valid"]
                        and not self.price_validation.quarantined("SOXL")
                        and market_for_state(self.s, utcnow())["open"]
                    ):
                        before = [(o["id"], o["status"]) for o in self.s["orders"]]
                        self.p.refresh_passive(utcnow(), q["bid"], q["ask"])
                        if before != [(o["id"], o["status"]) for o in self.s["orders"]]:
                            self.persist()

    def check_workers(self, tasks):
        """A dead producer must not leave a healthy heartbeat or accept commands."""
        for task in tasks:
            if not task.done():
                continue
            name = task.get_name()
            if task.cancelled():
                cause = "CancelledError"
            else:
                error = task.exception()  # Retrieve it without logging its potentially sensitive message.
                if error is None and name == "demo_feed":
                    continue  # Finite replay completion is expected; the UI remains available.
                cause = type(error).__name__ if error is not None else "UnexpectedWorkerExit"
            self.s.update(
                worker_status="FAILED",
                worker_error={"task": name, "cause": cause},
                last_block="ENGINE_WORKER_FAILED",
                running=False,
                paused=True,
                reconciled=False,
                ws_status="DISCONNECTED",
            )
            self.micro.reset()
            self.paper_safety_sweep()
            if self.noise is None:
                self.p.cancel()
            self.live.request_stop("ENGINE_WORKER_FAILED")
            log(self.s, "ERROR", f"ENGINE_WORKER_FAILED · {name} · {cause}")
            self.persist()
            raise RuntimeError(f"ENGINE_WORKER_FAILED: {name} ({cause})") from None

    def capture_stream_event(self, kind, value):
        if self.market_capture is None:
            return
        try:
            if kind == "message":
                self.market_capture.message(value)
            else:
                self.market_capture.status(value)
        except Exception:
            # Optional observation must not cause feed reconnects or stop trading.
            self.s["market_journal"] = {"status": "FAILED", "reason": "CAPTURE_CALLBACK_FAILED"}

    async def queue_stream_message(self, msg):
        self.capture_stream_event("message", msg)
        await self.queue.put(("message", msg))

    async def queue_stream_status(self, status):
        self.capture_stream_event("status", status)
        await self.queue.put(("status", status))

    async def run(self):
        if self.market_capture is not None:
            self.s["market_journal"] = self.market_capture.snapshot()
        self.s.update(worker_status="RUNNING", worker_error=None)
        self.persist()
        tasks = []
        if self.c.data_source == "demo":
            tasks = [asyncio.create_task(self.demo(), name="demo_feed")]
        else:
            tasks = [
                asyncio.create_task(
                    (TossStream(self.client, personal=False) if self.noise is not None
                     else TossStream(self.client)).run(
                        self.queue_stream_message, self.queue_stream_status, self.reconcile
                    ),
                    name="market_stream",
                ),
                asyncio.create_task(self.toss_bars(), name="bar_poll"),
            ]
        if self._noise_adapter is not None:
            tasks.append(asyncio.create_task(self._noise_adapter.poll_actions(), name="noise_actions"))
        if not self.paper_only:
            tasks.append(asyncio.create_task(self.live.run(), name="live_worker"))
        try:
            while not self.stopping:
                self.check_workers(tasks)
                for cmd in self.db.pending():
                    if self.paper_only or not cmd["payload"].get("action", "").startswith("live_"):
                        self.command(cmd)
                try:
                    kind, value = await asyncio.wait_for(self.queue.get(), 0.25)
                    if self.noise is not None and self.stopping:
                        break
                    self.check_workers(tasks)
                    if kind.startswith("noise_"):
                        if self._noise_adapter is None:
                            raise RuntimeError("PAPER_NOISE_UNEXPECTED_EVENT")
                        self._noise_adapter.event(kind, value, now=utcnow())
                    elif kind == "rest_reference":
                        self.price_validation.observe_rest(value[0], value[1], utcnow())
                    elif kind == "history_repair":
                        self.apply_history_repair(value)
                    elif kind == "bars":
                        self.ingest(value, self.c.data_source == "demo")
                    elif kind == "status":
                        self.s["ws_status"] = value
                        if value != "CONNECTED":
                            self.micro.reset()
                            self.s["microstructure"] = self.micro.snapshot(utcnow())
                            if self.live.s["armed"]:
                                self.live.request_stop("WEBSOCKET_DISCONNECTED")
                            self.s["reconciled"] = False
                            self.paper_safety_sweep()
                            if self.noise is None:
                                self.p.cancel()
                        self.s["toss_status"] = (
                            "CONNECTED"
                            if value == "CONNECTED" and self.client
                            else "DISCONNECTED"
                            if self.client
                            else "NOT_CONFIGURED"
                        )
                        log(self.s, "SYSTEM", "Feed " + value)
                    elif kind == "reconciled":
                        self.s["broker_account"] = value
                        self.s["reconciled"] = True
                        log(self.s, "SYSTEM", "Broker snapshot and orders reconciled · paper ledger separate")
                    elif kind == "message":
                        try:
                            self.ws_message(value)
                        except (ValueError, KeyError, TypeError):
                            if self.noise is not None and self.noise._poisoned:
                                raise RuntimeError("PAPER_NOISE_EVENT_FAILED") from None
                            self.s["last_block"] = "INVALID_WS_FRAME"
                            log(self.s, "WARNING", "Invalid WebSocket frame quarantined")
                    elif kind == "calendar":
                        if self.s["broker_account"] is not None:
                            self.s["broker_account"]["calendar"] = value
                    elif kind == "error":
                        self.s["last_block"] = "API_ERROR"
                        log(self.s, "ERROR", value)
                    if kind in ("status", "reconciled", "calendar", "error"):
                        self.persist()
                except asyncio.TimeoutError:
                    pass
                if self.noise is not None and self.stopping:
                    break
                self.check_workers(tasks)
                if (utcnow() - timestamp(self.s["heartbeat"])).total_seconds() >= 1:
                    if self.market_capture is not None:
                        self.s["market_journal"] = self.market_capture.snapshot()
                    if self.c.data_source == "toss":
                        self.s["microstructure"] = self.micro.snapshot(utcnow())
                    if self.paper_safety_sweep():
                        self.persist()
                    else:
                        self.s["heartbeat"] = iso(utcnow())
                        self.db.touch(self.s)
        finally:
            original_error = sys.exc_info()[1]
            shutdown_failure = None
            if self.noise is not None:
                for task in tasks:
                    if not task.done():
                        continue
                    if task.cancelled():
                        cause = "CancelledError"
                    else:
                        error = task.exception()
                        if error is None and (self.stopping or task.get_name() == "demo_feed"):
                            continue
                        cause = type(error).__name__ if error is not None else "UnexpectedWorkerExit"
                    shutdown_failure = (task.get_name(), cause)
                    break
            for task in tasks:
                task.cancel()
            # Noise owns every producer until it has finished its cleanup.
            cleanup_cancelled = False
            if self.noise is not None:
                from backend.app.paper_noise_engine import _drain_result, _publish_in_thread
                results, cleanup_cancelled = await _drain_result(
                    asyncio.gather(*tasks, return_exceptions=True))
            else:
                results = await asyncio.gather(*tasks, return_exceptions=True)
            if self.noise is not None and shutdown_failure is None:
                for task, result in zip(tasks, results):
                    if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                        shutdown_failure = (task.get_name(), type(result).__name__)
                        break
            if shutdown_failure is not None:
                task_name, cause = shutdown_failure
                self.s.update(worker_status="FAILED", worker_error={"task": task_name, "cause": cause},
                              last_block="ENGINE_WORKER_FAILED", paused=True)
            if (self.noise is not None and self.stopping and original_error is None
                    and not cleanup_cancelled and shutdown_failure is None
                    and self.s.get("worker_status") != "FAILED"):
                self.noise.control("stop", as_of=utcnow())
            if self.market_capture is not None:
                if self.noise is not None:
                    self.s["market_journal"] = await _publish_in_thread(self.market_capture.close, timeout=None)
                else:
                    self.s["market_journal"] = await asyncio.to_thread(self.market_capture.close)
            self.s["ws_status"] = "DISCONNECTED"
            self.s["running"] = False
            self.s["reconciled"] = False
            if self.s.get("worker_status") != "FAILED":
                self.s["worker_status"] = "STOPPED"
            self.persist()
            if self.client and not self._borrowed_client:
                await self.client.close()
            if shutdown_failure is not None and original_error is None:
                raise RuntimeError("PAPER_NOISE_WORKER_SHUTDOWN_FAILED") from None
            if cleanup_cancelled and original_error is None:
                raise asyncio.CancelledError


def main():
    # OS-bound local lock prevents two engine writers for this installation.
    lock = socket.socket()
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        lock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        lock.bind(("127.0.0.1", 18764))
    except OSError:
        raise SystemExit("Another trading engine is already running (127.0.0.1:18764)")
    config = Settings()
    worker = TradingEngine(config, Store(config.database_url))
    if config.data_source == "toss":
        worker.market_capture = open_market_capture(Path(__file__).resolve().parents[2], config.symbols)

    def stop(*_):
        worker.stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    asyncio.run(worker.run())


if __name__ == "__main__":
    main()
