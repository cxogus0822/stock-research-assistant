"""Bounded local guardian lease readiness; never authenticate or call a broker.

This confirms one descriptor handoff and closes it. It does not establish market
connectivity, authorize migration, or prove that a guardian remains alive later.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import stat
from pathlib import Path

from backend.app import broker_guard, broker_process
from backend.app.broker_coordination import credential_fingerprint
from backend.app.broker_http import shared_policy_identity
from backend.app.config import Settings

DEFAULT_TIMEOUT = 5.0
MAX_TIMEOUT = 30.0
RETRY_INTERVAL = 0.1
_SAFE_FAILURES = frozenset({
    "BROKER_GUARD_READY_INVALID_TIMEOUT", "BROKER_GUARD_READY_INVALID_ROOT",
    "BROKER_GUARD_READY_CONFIGURATION_REQUIRED", "BROKER_GUARD_READY_TIMEOUT",
    "BROKER_GUARD_READY_BINDING_CHANGED", "BROKER_GUARD_BOOT_ID_UNAVAILABLE",
    "BROKER_GUARD_UNSAFE_DIRECTORY", "BROKER_GUARD_INVALID_IDENTITY",
    "BROKER_GUARD_BOOT_MISMATCH", "BROKER_GUARD_UNSAFE_ENDPOINT",
    "BROKER_GUARD_PEER_REJECTED", "BROKER_GUARD_INVALID_PACKET",
    "BROKER_GUARD_IDENTITY_MISMATCH", "BROKER_GUARD_INVALID_LEASE",
    "BROKER_GUARD_FORKED_LEASE", "BROKER_GUARD_UNAVAILABLE",
})


def _options(root, timeout):
    if (type(timeout) not in (int, float) or not math.isfinite(timeout)
            or not 0 < timeout <= MAX_TIMEOUT):
        raise broker_guard.GuardError("BROKER_GUARD_READY_INVALID_TIMEOUT")
    try:
        path = Path(root)
    except (TypeError, ValueError):
        raise broker_guard.GuardError("BROKER_GUARD_READY_INVALID_ROOT") from None
    if not path.is_absolute() or ".." in path.parts:
        raise broker_guard.GuardError("BROKER_GUARD_READY_INVALID_ROOT")
    return path


async def wait_ready(root, *, timeout=DEFAULT_TIMEOUT, config=None):
    """Wait up to timeout for a verified local lease; never create cache/root.

    Only a missing root and temporary endpoint unavailability are retryable.
    Unsafe directories, protocol mismatches and invalid descriptors fail closed.
    """
    path = _options(root, timeout)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    config = Settings() if config is None else config
    if config.dry_run is not True or config.data_source != "toss":
        raise broker_guard.GuardError("BROKER_GUARD_READY_CONFIGURATION_REQUIRED")
    fingerprint = credential_fingerprint(config.toss_client_id.get_secret_value(),
                                         config.toss_client_secret.get_secret_value())
    policy, boot = shared_policy_identity(), broker_guard.kernel_boot_id()
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise broker_guard.GuardError("BROKER_GUARD_READY_TIMEOUT")
        try:
            info = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            info = None
        except OSError:
            raise broker_guard.GuardError("BROKER_GUARD_UNSAFE_DIRECTORY") from None
        if info is not None:
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise broker_guard.GuardError("BROKER_GUARD_UNSAFE_DIRECTORY")
            try:
                async with asyncio.timeout(remaining):
                    lease = await broker_guard.acquire_lease(
                        path, fingerprint=fingerprint, policy=policy, boot_id=boot)
                try:
                    current = path.stat(follow_symlinks=False)
                    if (lease.getsockname() != broker_guard.LEGACY_ADDRESS
                            or lease.directory != (current.st_dev, current.st_ino)
                            or not stat.S_ISDIR(current.st_mode)
                            or stat.S_IMODE(current.st_mode) != 0o700
                            or current.st_uid != os.getuid()
                            or lease.fingerprint != fingerprint or lease.policy != policy
                            or lease.boot_id != boot):
                        raise broker_guard.GuardError("BROKER_GUARD_READY_BINDING_CHANGED")
                finally:
                    lease.close()
                return
            except TimeoutError:
                raise broker_guard.GuardError("BROKER_GUARD_READY_TIMEOUT") from None
            except broker_guard.GuardError as exc:
                if str(exc) != "BROKER_GUARD_UNAVAILABLE":
                    raise
        await asyncio.sleep(min(RETRY_INTERVAL, max(0, deadline - loop.time())))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                        help="Local readiness deadline in seconds, greater than 0 and at most 30")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        broker_process.run_cli(lambda: wait_ready(args.root, timeout=args.timeout))
    except Exception as exc:
        # Only fixed protocol codes or the exception class; no secret values,
        # paths, packet bodies, request URLs, or raw exception messages.
        code = str(exc) if type(exc) is broker_guard.GuardError and str(exc) in _SAFE_FAILURES else type(exc).__name__
        print(f"BROKER_GUARD_READY_FAILED ({code})", flush=True)
        return 1
    print("BROKER_GUARD_LOCAL_LEASE_READY", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
