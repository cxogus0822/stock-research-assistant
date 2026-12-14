"""Raspberry Pi morning preparation and delivery entry point."""

import argparse
import asyncio
import fcntl
import logging
from datetime import time
from pathlib import Path

from backend.app import broker_process
from backend.app.briefing_auth_alert import auth_failure, pending_auth_alert, send_auth_alert
from backend.app.briefing_runtime import (
    briefing_context,
    error_details,
    record_failure,
    record_success,
    retry_due,
)
from backend.app.briefing_window import morning_deadline, record_window_closed
from backend.app.discord_commands import load_connection, read_json, write_private_json
from backend.app.morning_briefing import now_kst, timed_prepare
from backend.app.morning_checkpoint import resumable_run

ROOT = Path(__file__).resolve().parents[1]


async def run(action, *, testing=False, runtime=None, shared_broker_root=None):
    broker_process.validate_broker_process_options(runtime=runtime, shared_broker_root=shared_broker_root)
    now = now_kst()
    base = ROOT / "data/briefings/morning"
    directory = base / now.date().isoformat()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    config = load_connection(ROOT / "data/discord/connection.json")
    if not testing and not config["schedule_enabled"]:
        print("SCHEDULE_DISABLED")
        return
    if action == "prepare":
        deadline = morning_deadline(directory.name)
        if not testing and now >= deadline:
            record_window_closed(directory, now, deadline)
            print("MORNING_WINDOW_CLOSED")
            return
        if not testing and not retry_due(directory, now):
            print("MORNING_AUTH_ALERT_" + await pending_auth_alert(ROOT, directory, "KR"))
            print("MORNING_RETRY_WAIT")
            return
        clock = now.time().replace(tzinfo=None)
        initial = time(5) <= clock <= time(8, 25)
        refresh = any(start <= clock < end for start, end in (
            (time(7, 40), time(7, 45)), (time(8, 10), time(8, 15))))
        pending = directory / "preparation-pending.json"
        active = resumable_run(directory, testing=testing)
        if not testing and active is None:
            if initial and (not pending.exists() or not (directory / "ready.json").exists() or refresh):
                pass  # First preparation, failed source collection, or planned refresh.
            elif pending.exists() and not (directory / "ready.json").exists():
                pass  # Source collection failed before the first checkpoint.
            else:
                print("NO_PENDING_PREPARATION")
                return
        if not testing and not retry_due(directory, now):
            print("MORNING_RETRY_WAIT")
            return
        with (directory / "prepare.lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            work = resumable_run(directory, testing=testing)
            if work is None:
                name = now.strftime("%H%M%S-%f") + ("-test" if testing else "")
                work = directory / name
                work.mkdir(mode=0o700)
            if not testing and not (directory / "preparation-pending.json").exists():
                write_private_json(directory / "preparation-pending.json", {
                    "date": directory.name, "information_cutoff": now.isoformat()})
            async with broker_process.broker_process_scope(
                runtime=runtime, shared_broker_root=shared_broker_root,
            ) as shared:
                with briefing_context(root=ROOT, market="KR", date=directory.name):
                    remaining = (deadline - now_kst()).total_seconds()
                    if not testing and remaining <= 0:
                        record_window_closed(directory, now_kst(), deadline)
                        print("MORNING_WINDOW_CLOSED")
                        return
                    operation = timed_prepare(ROOT, work, testing=testing,
                        **({"runtime": shared} if shared is not None else {}))
                    try:
                        artifact = await asyncio.wait_for(operation, None if testing else remaining)
                    except TimeoutError:
                        if testing or now_kst() < deadline:
                            raise
                        record_window_closed(directory, now_kst(), deadline)
                        write_private_json(work / "state.json", {
                            "status": "WINDOW_CLOSED", "finished_at": now_kst().isoformat()})
                        print("MORNING_WINDOW_CLOSED")
                        return
            write_private_json(work / "ready.json", artifact)
            write_private_json(work / "state.json", {"status": artifact["status"], "finished_at": now_kst().isoformat()})
            write_private_json(directory / ("test-ready.json" if testing else "ready.json"), artifact)
            if not testing:
                record_success(directory, at=now_kst())
            if artifact.get("report"):
                preview = ROOT / "data/discord/briefing.json"
                try:
                    previous_day = read_json(preview, 30_000_000).get("as_of", "")
                except (OSError, ValueError, TypeError):
                    previous_day = ""
                if previous_day <= directory.name:
                    write_private_json(preview, artifact["report"])
            print(f"PREPARED {len(artifact['pages'])} pages · {work}")
    else:
        from backend.app.morning_delivery import deliver_morning
        await deliver_morning(ROOT, directory, testing=testing)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "send"))
    parser.add_argument("--test", action="store_true", help="Use isolated trial artifact and delivery ledger")
    parser.add_argument("--shared-broker-root", type=Path,
                        help="Explicit absolute guardian root, used only for broker preparation")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        options = {"shared_broker_root": args.shared_broker_root} if args.shared_broker_root is not None else {}
        broker_process.run_cli(lambda: run(args.action, testing=args.test, **options))
    except Exception as exc:
        # Never emit request URLs, tokens, prompt bodies, or SDK exception text.
        if args.action == "prepare" and not args.test and not getattr(exc, "briefing_recorded", False):
            record_failure(ROOT / "data/briefings/morning" / now_kst().date().isoformat(), exc)
        if args.action == "prepare" and not args.test and auth_failure(exc):
            try:
                asyncio.run(send_auth_alert(ROOT, ROOT / "data/briefings/morning" /
                                            now_kst().date().isoformat(), "KR"))
            except Exception as alert_exc:
                print(f"MORNING_AUTH_ALERT_FAILED ({type(alert_exc).__name__})")
        print(f"MORNING_{args.action.upper()}_FAILED ({error_details(exc)['error_code']})")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
