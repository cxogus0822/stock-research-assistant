"""Explicit Noise PAPER event bridge; producers never mutate the account.

Only immutable raw archives cross from collection tasks into the single engine
consumer. Each consumer decision uses its actual processing time. Adjusted
legacy candles, replay fills, account reconciliation and personal events are
not part of this adapter.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import timedelta
from pathlib import Path

from backend.app.domain import Bar, iso, timestamp, utcnow
from backend.app.market import market_for_state
from backend.app.noise_actions_archive import publish_actions
from backend.app.noise_actions_collection import collect_target_actions
from backend.app.noise_toss_archive import load_toss_history, publish_toss_history
from backend.app.noise_toss_history import collect_history
from backend.app.paper_noise_session import NoisePaperControlError, NoisePaperSession

_OPTIONS = {"inputs_base", "inputs_id", "history_base", "actions_base"}


def noise_options(config, options, *, paper_only, profile_id, broker_client):
    """Validate explicit capability requirements before accessing any Store."""
    if options is None:
        return None
    if (type(options) is not dict or set(options) != _OPTIONS
            or paper_only is not True or profile_id is None or broker_client is None
            or config.data_source != "toss" or config.dry_run is not True
            or tuple(config.symbols) != ("SOXL",) or config.paper_execution_mode != "MARKET"
            or config.max_position_pct != .20 or config.max_risk_per_trade != .005
            or config.max_daily_loss != .02 or config.allow_kill_liquidation):
        raise ValueError("PAPER_NOISE_CONFIGURATION_INVALID")
    import re
    if type(options["inputs_id"]) is not str or not re.fullmatch(r"[a-f0-9]{64}", options["inputs_id"]):
        raise ValueError("PAPER_NOISE_OPTIONS_INVALID")
    result = {"inputs_id": options["inputs_id"]}
    for key in _OPTIONS - {"inputs_id"}:
        value = options[key]
        if not isinstance(value, (str, Path)) or not str(value):
            raise ValueError("PAPER_NOISE_OPTIONS_INVALID")
        # Copies path-like values; no filesystem creation or discovery here.
        result[key] = Path(value)
    return result


async def _drain_result(future):
    """Finish owned work despite repeated caller cancellation; report cancellation."""
    cancelled = False
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            cancelled = True
        except BaseException:
            break
    return future.result(), cancelled


async def _publish_in_thread(function, /, *args, **kwargs):
    """Drain a durable write/close before propagating its error or cancellation.

    A thread failure takes precedence over cancellation. A cancelling producer
    must propagate that failure instead of converting it into another retry.
    """
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    result, cancelled = await _drain_result(task)
    if cancelled:
        raise asyncio.CancelledError
    return result


class NoiseEngineAdapter:
    def __init__(self, engine, options, *, as_of):
        self.engine, self.options = engine, dict(options)
        self.session = NoisePaperSession(engine.p, engine.db, **options, as_of=as_of)
        self.prefix_failed = True  # Restart requires a newly observed complete prefix.
        self._observations = None
        self._producers_started = False
        self._observation_failures = set()

    @property
    def binding(self):
        return deepcopy(self.session.binding)

    def attach_observations(self, owner):
        """Bind one verified boot journal before either producer starts."""
        from backend.app.noise_runtime_observations import RuntimeObservations
        runtime = self.engine.s.get("paper_runtime") or {}
        if (type(owner) is not RuntimeObservations or getattr(self, "_observations", None) is not None
                or getattr(self, "_producers_started", False) or not owner.available):
            raise ValueError("PAPER_NOISE_OBSERVATIONS_INVALID")
        identity = owner.identity
        if (runtime.get("phase") != "ACTIVE"
                or identity["profile_id"] != self.engine.s.get("paper_profile_id")
                or identity["profile_id"] != runtime.get("profile_id")
                or identity["profile_sha256"] != runtime.get("profile_sha256")
                or identity["boot_id"] != runtime.get("active_boot_id")
                or owner.binding != self.binding or owner.closing != self.session.context.closing):
            raise ValueError("PAPER_NOISE_OBSERVATIONS_MISMATCH")
        self._observations = owner
        self._observation_failures = set()

    async def _observation_failed(self, kind):
        owner = getattr(self, "_observations", None)
        unavailable = owner is not None and not owner.available
        if unavailable and kind in self._observation_failures:
            return
        await self.engine.queue.put(("noise_" + kind + "_failed", None))
        if unavailable:
            self._observation_failures.add(kind)

    async def _observation_ready(self, kind):
        owner = getattr(self, "_observations", None)
        if owner is None or owner.available:
            return True
        await self._observation_failed(kind)
        return False

    async def _fail_attempt(self, attempt, *, status, stage):
        if attempt is None:
            return
        try:
            await attempt.fail(status=status, stage=stage,
                               code="CANCELLED" if status == "CANCELLED" else stage + "_FAILED")
        except Exception:
            # An unavailable journal already latches the persistence failure.
            # Never turn a cancellation-time storage error into a normal exit.
            if status == "CANCELLED" or self._observations.available or asyncio.current_task().cancelling():
                raise

    def _connected(self, now):
        e, context = self.engine, self.session.context
        q = e.s["quotes"].get("SOXL", {})
        market = market_for_state(e.s, now)
        regular = ((e.s.get("broker_account") or {}).get("calendar", {}).get("today", {})
                   .get("regularMarket") or {})
        micro = e.micro.snapshot(now)
        e.s["microstructure"] = micro
        return bool(e.s["ws_status"] == "CONNECTED" and e.s["reconciled"]
                    and market.get("open") and context.opening <= now < context.closing
                    and market.get("start") and timestamp(market["start"]) == context.opening
                    and market.get("end") and timestamp(market["end"]) == context.closing
                    and regular.get("startTime") and timestamp(regular["startTime"]) == context.opening
                    and regular.get("endTime") and timestamp(regular["endTime"]) == context.closing
                    and micro["quote_valid"] and q.get("bid") and q.get("ask")
                    and not e.price_validation.quarantined("SOXL"))

    def entry_ready(self, now, *, new_prefix=False):
        e = self.engine
        last = e.s.get("last_tick")
        bars = e.s.get("history", [])
        prefix = (new_prefix or not self.prefix_failed and bool(bars)
                  and 0 <= (now - timestamp(bars[-1]["time"])).total_seconds() <= e.c.stale_seconds)
        tick = bool(last and 0 <= (now - timestamp(last)).total_seconds() <= e.c.stale_seconds)
        return bool(prefix and tick and self._connected(now))

    def history_status(self, now):
        ready = self.entry_ready(now)
        self.engine.s["entry_history"] = dict(ready=ready, required_symbols=["SOXL"],
            reason="READY" if ready else "NOISE_PREFIX_OR_FEED_UNAVAILABLE", evaluated_at=iso(now))
        action = self.session.status(as_of=now)
        self.engine.s["noise_status"] = dict(binding=self.binding,
            external_inputs_ready=ready, action_observation=action,
            entry_inputs_ready=ready and action["entry_ready"], evaluated_at=iso(now))

    def sweep(self, now):
        self.history_status(now)
        return self.session.sweep(now, entry_ready=self.entry_ready(now))

    def trade(self, *, price, volume, event_time, received_at):
        e = self.engine
        q = e.s["quotes"]["SOXL"]
        # Action and prefix availability affect BUY only. A valid connected quote
        # can still execute a protective SELL after either observation expires.
        try:
            return self.session.on_trade(price=price, volume=volume, event_time=event_time,
                received_at=received_at, bid=q.get("bid"), ask=q.get("ask"),
                quote_time=q.get("quote_time"), connected=self._connected(received_at),
                entry_ready=self.entry_ready(received_at))
        except Exception:
            # Engine frame validation catches ValueError. Aggregate/ledger errors
            # must escape that quarantine handler and terminate this worker.
            raise RuntimeError("PAPER_NOISE_TRADE_FAILED") from None

    def event(self, kind, value, *, now):
        if kind == "noise_prefix":
            self.session.on_prefix(value, received_at=now, entry_ready=self.entry_ready(now, new_prefix=True))
            self.prefix_failed = False
            self.engine.history["SOXL"] = [Bar(**raw) for raw in self.engine.s["history"]]
            observed = load_toss_history(self.options["history_base"], value, as_of=now).report()
            self.engine.price_validation.observe_unadjusted_rest(self.engine.history["SOXL"],
                timestamp(observed["pages"][0]["received_at"]), now)
            self.history_status(now)
        elif kind == "noise_prefix_failed":
            self.prefix_failed = True
            self.engine.s["last_block"] = "NOISE_PREFIX_REFRESH_FAILED"
            self.sweep(now)
            self.session.persist(now)
        elif kind == "noise_actions":
            self.session.refresh_actions(value, as_of=now, entry_ready=self.entry_ready(now))
            self.history_status(now)
        elif kind == "noise_actions_failed":
            self.session.actions_failed(as_of=now)
            self.history_status(now)
        else:
            raise RuntimeError("PAPER_NOISE_EVENT_INVALID")

    def command(self, cmd, *, now):
        payload = cmd["payload"]
        action = payload["action"]
        try:
            if (now - timestamp(cmd["created"])).total_seconds() > 30:
                raise NoisePaperControlError("COMMAND_EXPIRED")
            if timestamp(cmd["created"]) > now:
                raise NoisePaperControlError("COMMAND_FROM_FUTURE")
            self.session.control(action, as_of=now, level=payload.get("level"),
                                 command=(cmd["id"], "APPLIED", "OK"))
        except NoisePaperControlError as error:
            self.session.persist(now, command=(cmd["id"], "FAILED", str(error)))

    async def poll_prefix(self):
        """One complete prefix per minute, with at most one retry after failure."""
        self._producers_started = True
        context = self.session.context
        start = context.opening + timedelta(minutes=1)
        target, attempts, completed = None, 0, False
        while True:
            owner = getattr(self, "_observations", None)
            if owner is not None and getattr(self.engine, "stopping", False):
                return
            if not await self._observation_ready("prefix"):
                await asyncio.sleep(10)
                continue
            now = utcnow()
            before = min(now.replace(second=0, microsecond=0), context.closing)
            if before != target:
                target, attempts, completed = before, 0, False
            if start <= before and not completed and attempts < 2:
                attempts += 1
                attempt, stage = None, "COLLECT"
                try:
                    collector = {}
                    if owner is not None:
                        attempt = await owner.begin("prefix", requested_at=now,
                            window=dict(symbol=context.symbol, interval="1m", start=iso(start),
                                        before=iso(before), max_pages=3), attempt_number=attempts)
                        async def capture(value):
                            nonlocal stage
                            stage = "SAVE_CAPTURE"
                            await attempt.candle(value)
                            stage = "COLLECT"
                        collector["on_capture"] = capture
                    result = await collect_history(self.engine.client, symbol=context.symbol,
                        interval="1m", start=start, before=before, max_pages=3, **collector)
                    stage = "PUBLISH"
                    publish = attempt.publish if attempt is not None else _publish_in_thread
                    archived = await publish(publish_toss_history,
                        self.options["history_base"], result["captures"], symbol=context.symbol,
                        interval="1m", start=start, before=before,
                        as_of=timestamp(result["report"]["as_of"]), max_pages=3)
                    stage = "VALIDATE"
                    if not archived.report()["complete"]:
                        raise ValueError("PAPER_NOISE_PREFIX_INCOMPLETE")
                    stage = "QUEUE"
                    await self.engine.queue.put(("noise_prefix", archived.archive_id))
                    completed = True
                except asyncio.CancelledError:
                    await self._fail_attempt(attempt, status="CANCELLED", stage=stage)
                    raise
                except Exception:
                    await self._fail_attempt(attempt, status="FAILED", stage=stage)
                    if asyncio.current_task().cancelling():
                        raise
                    await self._observation_failed("prefix")
            await asyncio.sleep(10)

    async def poll_actions(self):
        """Public evidence only; original response timestamps survive publication."""
        self._producers_started = True
        context = self.session.context
        while True:
            owner = getattr(self, "_observations", None)
            if owner is not None and getattr(self.engine, "stopping", False):
                return
            if not await self._observation_ready("actions"):
                await asyncio.sleep(10)
                continue
            now = utcnow()
            if context.opening + timedelta(minutes=15) <= now < context.closing:
                attempt, stage = None, "COLLECT"
                try:
                    collector = {}
                    if owner is not None:
                        attempt = await owner.begin("actions", requested_at=now,
                            window=dict(symbol=context.symbol, day=context.day), attempt_number=1)
                        async def capture(value):
                            nonlocal stage
                            stage = "SAVE_CAPTURE"
                            await attempt.action(value)
                            stage = "COLLECT"
                        collector["on_capture"] = capture
                    result = await collect_target_actions(day=context.day, **collector)
                    stage = "PUBLISH"
                    publish = attempt.publish if attempt is not None else _publish_in_thread
                    archived = await publish(publish_actions, self.options["actions_base"],
                        day=context.day, as_of=timestamp(result["completed_at"]),
                        nyse_pages=result["nyse_pages"], nyse_recheck=result["nyse_recheck"],
                        yahoo_capture=result["yahoo_capture"], issuer_capture=result["issuer_capture"])
                    stage = "QUEUE"
                    await self.engine.queue.put(("noise_actions", archived.archive_id))
                except asyncio.CancelledError:
                    await self._fail_attempt(attempt, status="CANCELLED", stage=stage)
                    raise
                except Exception:
                    await self._fail_attempt(attempt, status="FAILED", stage=stage)
                    if asyncio.current_task().cancelling():
                        raise
                    await self._observation_failed("actions")
            await asyncio.sleep(300)
