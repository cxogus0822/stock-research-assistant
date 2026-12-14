"""Explicit local broker guardian. Starting this excludes all legacy readers.

Do not start alongside unmigrated Discord/briefing/engine processes. This
command serves local descriptor leases only; it never contacts the broker.
"""
import argparse
import signal
from pathlib import Path

from backend.app.broker_coordination import credential_fingerprint
from backend.app.broker_guard import BrokerGuardian
from backend.app.broker_http import shared_policy_identity
from backend.app.config import Settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    settings = Settings()
    if not settings.dry_run or settings.data_source != "toss":
        raise SystemExit("READ_ONLY_TOSS_CONFIGURATION_REQUIRED")
    fingerprint = credential_fingerprint(settings.toss_client_id.get_secret_value(),
                                         settings.toss_client_secret.get_secret_value())
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        with BrokerGuardian(args.root, fingerprint=fingerprint, policy=shared_policy_identity()) as guardian:
            while not stopping:
                guardian.serve_once(timeout=0.2)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    main()
