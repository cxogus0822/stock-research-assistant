"""Explicit process ownership for shared broker entrypoints; no automatic fallback.

Borrowed runtimes remain caller-owned. Only an explicit absolute shared root
constructs a guardian-joining runtime, and only inside the requested scope.
"""
from __future__ import annotations

import asyncio
import signal
from contextlib import asynccontextmanager
from pathlib import Path

from backend.app.broker_runtime import BrokerRuntime
from backend.app.config import Settings


def validate_broker_process_options(*, runtime=None, shared_broker_root=None):
    """Validate intent without reading credentials, joining IPC, or touching files."""
    if runtime is not None and shared_broker_root is not None:
        raise ValueError("BROKER_PROCESS_OPTIONS_CONFLICT")
    if shared_broker_root is not None:
        try:
            path = Path(shared_broker_root)
        except (TypeError, ValueError):
            raise ValueError("SHARED_BROKER_ROOT_INVALID") from None
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("SHARED_BROKER_ROOT_ABSOLUTE_REQUIRED")


async def await_cleanup(task):
    """Do not detach owned cleanup on repeated caller cancellation.

    The child is never cancelled here. Any cancellation is re-raised after it
    finishes; a child cleanup failure remains an error rather than a clean exit.
    """
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
        except BaseException:
            break
    result = task.result()
    if interrupted:
        raise asyncio.CancelledError
    return result


@asynccontextmanager
async def broker_process_scope(*, runtime=None, shared_broker_root=None, config=None):
    validate_broker_process_options(runtime=runtime, shared_broker_root=shared_broker_root)
    if shared_broker_root is None:
        yield runtime
        return
    config = Settings() if config is None else config
    if config.dry_run is not True or config.data_source != "toss":
        raise ValueError("SHARED_BROKER_TOSS_CONFIGURATION_REQUIRED")
    owner = BrokerRuntime(shared_broker_root, config, guardian=True)
    try:
        await owner.__aenter__()
        yield owner
    finally:
        # BrokerRuntime keeps the lease quarantined if sessions or failed close
        # remain. Do not force-release it or switch to a legacy client.
        await await_cleanup(asyncio.create_task(owner.close()))


class BrokerProcessTerminated(Exception):
    """A CLI SIGTERM was observed and owned asyncio cleanup has finished."""


def run_cli(operation):
    """Run a factory in a new loop, cancelling the main task once on SIGTERM.

    This synchronous CLI boundary owns the complete asyncio.run lifetime,
    including async-generator shutdown. It does not change SIGINT handling,
    call a broker, or close a caller-owned loop. Signal setup happens before
    constructing the operation, so setup failure cannot leave an orphan coroutine.
    """
    if not callable(operation):
        raise TypeError("BROKER_PROCESS_FACTORY_REQUIRED")
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("BROKER_PROCESS_RUNNING_LOOP")
    loop = task = None
    stopping = False
    active = True

    def cancel_main():
        if active and task is not None and not task.done():
            task.cancel()

    def terminate(*_):
        nonlocal stopping
        if not active or stopping:
            return
        stopping = True
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(cancel_main)

    async def execute():
        nonlocal loop, task
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        if stopping:
            raise BrokerProcessTerminated
        return await operation()

    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, terminate)
    try:
        try:
            result = asyncio.run(execute())
        except asyncio.CancelledError:
            if stopping:
                raise BrokerProcessTerminated from None
            raise
        # A factory may swallow cancellation or complete without yielding. A
        # received termination request still must not become a success report.
        if stopping:
            raise BrokerProcessTerminated
        return result
    finally:
        active = False
        # Do not erase a replacement handler installed by another owner.
        if signal.getsignal(signal.SIGTERM) is terminate:
            signal.signal(signal.SIGTERM, previous)
