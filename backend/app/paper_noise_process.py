"""Explicit shared-runtime Noise PAPER process; no real order capabilities.

Signals request cooperative engine shutdown. The session owner keeps the profile
lock until producers, capture, borrowed client and account validation finish.
CLEAN describes a stopped worker, not a flat account or profitability evidence.
"""
from __future__ import annotations

import asyncio
import signal
import sys
import time
from datetime import timedelta
from pathlib import Path

from backend.app.broker_process import await_cleanup, broker_process_scope, validate_broker_process_options
from backend.app.domain import utcnow
from backend.app.engine import TradingEngine
from backend.app.market import NY
from backend.app.orders import ACTIVE
from backend.app.paper_noise_inputs import load_inputs
from backend.app.paper_runtime import (
    PaperRuntimeError,
    _normalized_noise_options,
    open_profile,
    read_existing_ledger,
)


class NoiseProcessStop:
    """One cooperative stop reason; never cancels a task or mutates an account."""

    def __init__(self):
        self.reason = None
        self._engine = None

    def request(self, reason):
        if reason not in {"SIGNAL_SIGINT", "SIGNAL_SIGTERM", "MARKET_CLOSE", "SUPERVISOR_FAILED"}:
            raise ValueError("PAPER_NOISE_STOP_REASON_INVALID")
        if self.reason is None:
            self.reason = reason
        if self._engine is not None:
            self._engine.stopping = True

    def bind(self, engine):
        if self._engine is not None:
            raise RuntimeError("PAPER_NOISE_STOP_ALREADY_BOUND")
        self._engine = engine
        if self.reason is not None:
            engine.stopping = True

    def release(self):
        self._engine = None


def run_noise_cli(operation):
    """Own signals throughout asyncio.run, including executor shutdown."""
    if not callable(operation):
        raise TypeError("PAPER_NOISE_FACTORY_REQUIRED")
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("PAPER_NOISE_RUNNING_LOOP")
    stop = NoiseProcessStop()
    active = True
    handlers = {}

    def terminate(signum, _frame):
        if active:
            stop.request("SIGNAL_SIGINT" if signum == signal.SIGINT else "SIGNAL_SIGTERM")

    async def execute():
        if stop.reason is not None:
            return dict(status="NOT_STARTED", reason=stop.reason, runtime_activated=False)
        return await operation(stop)

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous = signal.getsignal(signum)
            signal.signal(signum, terminate)
            handlers[signum] = previous
        return asyncio.run(execute())
    finally:
        active = False
        stop.release()
        for signum, previous in handlers.items():
            if signal.getsignal(signum) is terminate:
                signal.signal(signum, previous)


def _window(context, at):
    if (at.astimezone(NY).date().isoformat() != context.day
            or not context.opening + timedelta(minutes=15) <= at < context.closing):
        raise PaperRuntimeError("PAPER_NOISE_CURRENT_SESSION_REQUIRED")


async def _watch_close(stop, closing):
    # Wall-clock regression cannot extend a run indefinitely. A backward jump
    # may stop observation early; it never invents the missing coverage.
    try:
        deadline = time.monotonic() + max(0, (closing - utcnow()).total_seconds())
        while stop.reason is None:
            remaining = min((closing - utcnow()).total_seconds(), deadline - time.monotonic())
            if remaining <= 0:
                stop.request("MARKET_CLOSE")
                return
            await asyncio.sleep(min(.25, remaining))
    except asyncio.CancelledError:
        if stop.reason is None:
            stop.request("SUPERVISOR_FAILED")
        raise
    except BaseException:
        stop.request("SUPERVISOR_FAILED")
        raise


async def _join_watcher(watcher):
    result = (await asyncio.gather(watcher, return_exceptions=True))[0]
    if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
        raise PaperRuntimeError("PAPER_NOISE_SUPERVISOR_FAILED") from None


async def run_noise_profile(base, profile_id, *, credential_settings, noise_options,
                            shared_broker_root, capture_root, start_paper=False, stop=None,
                            source_paths=None, broker_transport=None):
    """Run an already initialized profile. Never initialize, roll over or re-fund.

    Both the shared guardian root and the observation root must be explicit.
    A missing guardian never falls back to an independently authenticating client.
    The caller's task owns open_profile and session.run for their full lifetime.
    """
    from backend.app import noise_evidence_archive as observation_fs
    from backend.app.noise_runtime_observations import RuntimeObservations
    from backend.app.paper_noise_capture import finish_capture_evidence, make_noise_capture

    validate_broker_process_options(shared_broker_root=shared_broker_root)
    if shared_broker_root is None:
        raise PaperRuntimeError("PAPER_NOISE_SHARED_ROOT_REQUIRED")
    try:
        capture_root = Path(capture_root)
        if not capture_root.is_absolute() or ".." in capture_root.parts:
            raise ValueError
    except (TypeError, ValueError):
        raise PaperRuntimeError("PAPER_NOISE_CAPTURE_ROOT_INVALID") from None
    if type(start_paper) is not bool or stop is not None and type(stop) is not NoiseProcessStop:
        raise PaperRuntimeError("PAPER_NOISE_PROCESS_OPTIONS_INVALID")
    stop = stop or NoiseProcessStop()
    if stop.reason is not None:
        return dict(status="NOT_STARTED", reason=stop.reason, runtime_activated=False)
    options = _normalized_noise_options(noise_options)
    at = utcnow()
    bundle = load_inputs(options["inputs_base"], options["inputs_id"],
                         history_base=options["history_base"], actions_base=options["actions_base"], as_of=at)
    context = bundle.context()
    _window(context, at)
    worker = watcher = observations = None
    rest_evidence = None
    with open_profile(base, profile_id, credential_settings=credential_settings,
                      source_paths=source_paths, noise_options=options, as_of=at) as session:
        if start_paper and session.store.load()["kill_level"]:
            raise PaperRuntimeError("PAPER_NOISE_KILL_REVIEW_REQUIRED")
        if stop.reason is not None:
            return dict(status="NOT_STARTED", reason=stop.reason, runtime_activated=False)
        async with broker_process_scope(shared_broker_root=shared_broker_root, config=session.config) as runtime:
            if stop.reason is not None:
                return dict(status="NOT_STARTED", reason=stop.reason, runtime_activated=False)
            _window(context, utcnow())

            def factory(config, store, **kwargs):
                nonlocal worker, observations
                worker = TradingEngine(config, store, **kwargs)
                stop.bind(worker)
                if utcnow() >= context.closing:
                    stop.request("MARKET_CLOSE")
                if stop.reason is None:
                    # Both recorders share this explicit private parent; pin and
                    # validate it before opening the REST child directory.
                    with observation_fs._directory(capture_root, create=True):
                        observations = RuntimeObservations(capture_root / "rest", profile=session.profile,
                            boot_directory=session.path.parent / "boots" / worker.s["paper_runtime"]["active_boot_id"],
                            binding=worker.noise_binding, closing=worker.noise.context.closing)
                    worker._noise_adapter.attach_observations(observations)
                    if start_paper and stop.reason is None:
                        worker.noise.control("start", as_of=utcnow())
                        worker.noise.control("resume", as_of=utcnow())
                    # No fallible setup follows acquiring the capture writer.
                    # The engine owns close/drain once the factory returns.
                    if stop.reason is None:
                        worker.market_capture = make_noise_capture(root=capture_root, context=worker.noise.context,
                                                                   source_paths=source_paths)
                return worker

            watcher = asyncio.create_task(_watch_close(stop, context.closing), name="noise_session_deadline")
            try:
                await session.run(factory, broker_runtime=runtime, broker_transport=broker_transport)
                if stop.reason == "SUPERVISOR_FAILED":
                    raise PaperRuntimeError("PAPER_NOISE_SUPERVISOR_FAILED")
                if stop.reason is None:
                    raise PaperRuntimeError("PAPER_NOISE_UNEXPECTED_STOP")
            finally:
                watcher.cancel()
                try:
                    await await_cleanup(asyncio.create_task(_join_watcher(watcher)))
                finally:
                    try:
                        # Also cover an engine setup failure before run() enters
                        # its own finally. close() is idempotent; never detach its
                        # writer thread on cancellation.
                        if worker is not None and worker.market_capture is not None:
                            pending_error = sys.exc_info()[1]
                            try:
                                await await_cleanup(asyncio.create_task(
                                    asyncio.to_thread(worker.market_capture.close, timeout=None)))
                            except Exception:
                                if pending_error is None:
                                    raise PaperRuntimeError("PAPER_NOISE_CAPTURE_CLOSE_FAILED") from None
                    finally:
                        try:
                            # The journal also owns writes waiting behind another
                            # producer. Seal only after every owned write drains,
                            # while the profile lock and outer runtime remain held.
                            if observations is not None:
                                rest_evidence = await await_cleanup(asyncio.create_task(observations.close()))
                        finally:
                            stop.release()
            # A clean return still requires the outer shared runtime to close.
            state = read_existing_ledger(session.path, session.profile, noise_options=options)
            capture = worker.market_capture if worker is not None else None
            evidence = await await_cleanup(asyncio.create_task(asyncio.to_thread(finish_capture_evidence, capture)))
            result = dict(status="STOPPED", reason=stop.reason, profile_id=profile_id,
                phase=state["paper_runtime"]["phase"], day=context.day,
                flat=state["position"]["quantity"] == 0,
                exit_pending=state.get("paper_exit_intent") is not None,
                pending_orders=sum(order["status"] in ACTIVE for order in state["orders"]),
                capture=worker.market_capture.snapshot() if worker and worker.market_capture else None,
                capture_evidence=evidence,
                rest_evidence=rest_evidence,
                performance_evidence=False, actual_trades=False)
    return result
