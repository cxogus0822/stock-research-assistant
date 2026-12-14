"""US pre-open scheduler and explicit trial preparation/delivery."""

import argparse
import asyncio
import fcntl
import logging
import time
from datetime import datetime, timedelta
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
from backend.app.briefing_window import record_window_closed, us_deadline
from backend.app.discord_commands import load_connection, read_json, write_private_json
from backend.app.korean_research import KST, instant
from backend.app.us_bank_sources import collect_bank_sources
from backend.app.us_briefing import NY, artifact_for, phase, prepare_us, session_schedule
from backend.app.us_delivery import deliver_us, validate_us_artifact
from backend.app.us_followup import build_followup
from backend.app.us_macro_sources import collect_macro_sources
from backend.app.us_sec import collect_sec
from backend.app.us_sources import collect_us_news

ROOT = Path(__file__).resolve().parents[1]


def safe_reason(exc):
    # Only application codes, never raw HTTP/subprocess exception text or credentials.
    import re

    reason = str(exc)
    return reason if re.fullmatch(r"(US_|AI_)[A-Z_]{1,80}", reason) else type(exc).__name__


def preparation_complete(directory, marker, now, schedule):
    try:
        if read_json(marker).get("schedule") != schedule:
            return False
        artifact = read_json(directory / "ready.json")
        validate_us_artifact(artifact, now, schedule)
        return analysis_complete(artifact)
    except (OSError, ValueError, TypeError, KeyError):
        return False


def analysis_complete(artifact):
    report = artifact.get("report", {})
    coverage = report.get("coverage", {})
    return (not coverage.get("pending_candidates", 0) and not coverage.get("source_incomplete", False)
            and report.get("market_analysis_status", "READY") == "READY")


def receipt_sent(directory, date, suffix):
    try:
        return read_json(directory / f"delivery-us-{date}-{suffix}.json").get("status") == "SENT"
    except (OSError, ValueError, TypeError):
        return False


async def send_catchup(config, directory, now, schedule, artifact):
    # Preserve the first report as the baseline, including across a failed send.
    path = directory / "catchup-ready.json"
    if not path.exists():
        if artifact is None:
            raise ValueError("US_CATCHUP_ARTIFACT_REQUIRED")
        write_private_json(path, artifact)
    return await deliver_us(config, directory, now, schedule, recovery=True, catchup=True)


def needs_recovery(directory, now, schedule):
    """Resume only within this session's bounded automatic recovery window."""
    if not schedule.get("is_session") or not (
        instant(schedule["send_at"]) + timedelta(minutes=20)
        <= now < us_deadline(schedule)
    ):
        return False
    if not retry_due(directory, now):
        return False
    for suffix in ("recovery", "preopen"):
        try:
            receipt = read_json(directory / f"delivery-us-{schedule['date']}-{suffix}.json")
            if receipt.get("status") == "SENT":
                if suffix == "recovery":
                    artifact = read_json(directory / "recovery-ready.json")
                    validate_us_artifact(artifact, now, schedule, recovery=True)
                    return not analysis_complete(artifact)
                artifact = read_json(directory / "ready.json")
                validate_us_artifact(artifact, now, schedule)
                if analysis_complete(artifact):
                    refresh = read_json(directory / "refresh-completed.json")
                    if refresh.get("schedule") == schedule and refresh.get("status") == "READY":
                        return False
        except (OSError, ValueError, KeyError, TypeError):
            pass
    try:
        finished = read_json(directory / "analysis-finished.json")
        if finished.get("schedule") == schedule and finished.get("status") == "READY":
            artifact = read_json(directory / "recovery-ready.json")
            validate_us_artifact(artifact, now, schedule, recovery=True)
            if analysis_complete(artifact) and any(receipt_sent(directory, schedule["date"], suffix)
                                                  for suffix in ("preopen", "catchup")):
                return False
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return True


async def run(action, *, testing=False, runtime=None, shared_broker_root=None):
    broker_process.validate_broker_process_options(runtime=runtime, shared_broker_root=shared_broker_root)
    now = datetime.now(KST)
    base = ROOT / "data/briefings/us"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    config = load_connection(ROOT / "data/discord/connection.json")
    if not testing and not config.get("us_schedule_enabled"):
        print("US_SCHEDULE_DISABLED")
        return
    schedule = session_schedule(now)
    directory = base / schedule["date"]
    directory.mkdir(exist_ok=True, mode=0o700)
    if action == "collect":
        # News archiving has its own lock and cannot suppress a scheduled send.
        with (base / "news.lock").open("a") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("US_NEWS_ALREADY_RUNNING")
                return
            started = time.monotonic()
            macro = await collect_macro_sources(ROOT)
            print(f"US_MACRO {macro['original_count']} full texts · {macro['summary_count']} official summaries")
            try:
                result = await asyncio.wait_for(
                    collect_us_news(ROOT), min(180, max(1, 240 - (time.monotonic() - started)))
                )
                print(f"US_NEWS {result['original_count']} originals · {len(result['failures'])} failures")
            except TimeoutError:
                print("US_NEWS_PENDING_NEXT_COLLECTION")
            universe_path = base / "universe.json"
            if universe_path.exists():
                universe = read_json(universe_path)
                start_day = schedule.get("previous_session")
                start = (
                    datetime.fromisoformat(start_day).replace(tzinfo=NY)
                    if start_day
                    else (now.astimezone(NY) - timedelta(days=4)).replace(
                        hour=0, minute=0, second=0, microsecond=0
                    )
                )
                try:
                    _, bank_coverage = await asyncio.wait_for(
                        collect_bank_sources(ROOT, universe, start, now),
                        timeout=max(1, min(90, 240 - (time.monotonic() - started))),
                    )
                    print(f"US_BANKS {len(bank_coverage.get('banks', {}))} checked · {len(bank_coverage['pending_symbols'])} pending")
                except TimeoutError:
                    print("US_BANKS_PENDING_NEXT_COLLECTION")
                try:
                    _, _, coverage = await asyncio.wait_for(
                        collect_sec(ROOT, universe, start, now, max_originals=80),
                        timeout=max(1, 240 - (time.monotonic() - started)),
                    )
                    print(
                        f"US_SEC {coverage['original_count']} originals · {coverage['omitted_originals']} pending"
                    )
                except TimeoutError:
                    write_private_json(
                        base / "sec/background-state.json",
                        {"status": "PENDING", "checked_at": datetime.now(KST).isoformat()},
                    )
                    print("US_SEC_PENDING_NEXT_COLLECTION")
        return
    if not testing and schedule.get("is_session") and now >= us_deadline(schedule):
        record_window_closed(directory, now, us_deadline(schedule))
        print("US_WINDOW_CLOSED")
        return
    stage = phase(now, schedule)
    if action == "tick" and stage != "SEND" and not retry_due(directory, now):
        print("US_AUTH_ALERT_" + await pending_auth_alert(ROOT, directory, "US"))
        print("US_RETRY_WAIT")
        return
    if action == "tick":
        if needs_recovery(directory, now, schedule):
            action = "recover"
        elif stage not in ("IDLE", "CLOSED"):
            action = "send" if stage == "SEND" else "prepare"
        else:
            print("US_" + stage)
            return
    if not schedule["is_session"]:
        print("US_MARKET_CLOSED")
        return
    if action == "send":
        print("US_DELIVERY_" + await deliver_us(config, directory, now, schedule, testing=testing))
        return
    if not testing and not retry_due(directory, now):
        print("US_RETRY_WAIT")
        return
    recovery = action == "recover"
    initial_sent = recovery and any(receipt_sent(directory, schedule["date"], suffix)
                                    for suffix in ("preopen", "catchup"))
    recovery_sent = recovery and receipt_sent(directory, schedule["date"], "recovery")
    with (base / "job.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("US_JOB_ALREADY_RUNNING")
            return
        if not testing and not recovery and stage not in ("PREPARE", "REFRESH"):
            print("US_OUTSIDE_PREPARATION_WINDOW")
            return
        marker = directory / (("recovery" if recovery else stage.lower()) + "-completed.json")
        if recovery:
            if not initial_sent and (directory / "catchup-ready.json").exists():
                print("US_CATCHUP_" + await send_catchup(config, directory, now, schedule, None))
                return
            try:
                recovered = read_json(directory / "recovery-ready.json")
                validate_us_artifact(recovered, now, schedule, recovery=True)
            except (OSError, ValueError, KeyError, TypeError):
                pass
            else:
                if not recovery_sent and (recovered["report"].get("followup") or (analysis_complete(recovered) and not initial_sent)):
                    print("US_RECOVERY_" + await deliver_us(config, directory, now, schedule, recovery=True))
                    return
                if not initial_sent and not recovery_sent:
                    print("US_CATCHUP_" + await send_catchup(config, directory, now, schedule, recovered))
                    return
        if not testing and not recovery and preparation_complete(directory, marker, now, schedule):
            print("US_PREPARATION_ALREADY_COMPLETED")
            return
        if not testing:
            write_private_json(directory / "analysis-pending.json", {"date": schedule["date"]})
        work = directory / (now.strftime("%H%M%S%f") + ("-recovery" if recovery else "-test" if testing else ""))
        work.mkdir(mode=0o700)
        try:
            budget = 1100 if testing or recovery else min(1100, (instant(schedule["send_at"]) - now).total_seconds() - 30)
            if not testing:
                budget = min(budget, (us_deadline(schedule) - datetime.now(KST)).total_seconds())
            if budget <= 0:
                raise TimeoutError
            async with broker_process.broker_process_scope(
                runtime=runtime, shared_broker_root=shared_broker_root,
            ) as shared:
                broker_options = {"runtime": shared} if shared is not None else {}
                operation = (prepare_us(ROOT, work, recovery=True, schedule_override=schedule, **broker_options)
                             if recovery and schedule["date"] != now.astimezone(NY).date().isoformat()
                             else prepare_us(ROOT, work, recovery=True, **broker_options) if recovery
                             else prepare_us(ROOT, work, **broker_options))
                with briefing_context(root=ROOT, market="US", date=directory.name):
                    artifact = await asyncio.wait_for(operation, budget)
            artifact["report"]["testing"] = testing
            artifact = artifact_for(artifact["report"])
            validate_us_artifact(artifact, datetime.now(KST), schedule, testing=testing, recovery=recovery)
            write_private_json(work / "ready.json", artifact)
            write_private_json(directory / ("recovery-ready.json" if recovery else "test-ready.json" if testing else "ready.json"), artifact)
            preview = ROOT / "data/discord/us-briefing.json"
            try:
                previous_date = read_json(preview).get("date", "")
            except (OSError, ValueError, TypeError):
                previous_date = ""
            if previous_date <= schedule["date"]:
                write_private_json(preview, artifact["report"])
            state = {
                "status": "READY" if analysis_complete(artifact) else "PARTIAL_READY",
                "finished_at": datetime.now(KST).isoformat(),
                "stocks": len(artifact["report"]["stocks"]),
                "testing": testing,
                "recovery": recovery,
                "schedule": schedule,
            }
            write_private_json(work / "state.json", state)
            write_private_json(base / "latest-state.json", state)
            if not testing:
                write_private_json(marker, state)
                report = artifact["report"]
                coverage = report.get("coverage", {})
                record_success(directory, at=datetime.now(KST), source_pending=(
                    not coverage.get("pending_candidates", 0) and coverage.get("source_incomplete", False)
                    and report.get("market_analysis_status", "READY") == "READY"))
            print(f"US_PREPARED {state['stocks']} stocks · {len(artifact['pages'])} pages")
            if recovery and recovery_sent:
                print("US_RECOVERY_ANALYSIS_COMPLETE" if analysis_complete(artifact) else "US_RECOVERY_ANALYSIS_PENDING")
            elif recovery and initial_sent:
                followup = build_followup(directory, work, artifact)
                if followup is not None:
                    validate_us_artifact(followup, datetime.now(KST), schedule, recovery=True)
                    write_private_json(directory / "recovery-ready.json", followup)
                    print("US_FOLLOWUP_" + await deliver_us(config, directory, datetime.now(KST), schedule, recovery=True))
                else:
                    print("US_RECOVERY_NO_NEW_ANALYSIS")
                    if analysis_complete(artifact):
                        write_private_json(directory / "analysis-finished.json", state)
            elif recovery and analysis_complete(artifact):
                print("US_RECOVERY_" + await deliver_us(config, directory, datetime.now(KST), schedule, recovery=True))
            elif recovery:
                print("US_CATCHUP_" + await send_catchup(config, directory, datetime.now(KST), schedule, artifact))
        except Exception as exc:
            if not testing and isinstance(exc, TimeoutError) and datetime.now(KST) >= us_deadline(schedule):
                record_window_closed(directory, datetime.now(KST), us_deadline(schedule))
                write_private_json(work / "state.json", {
                    "status": "WINDOW_CLOSED", "finished_at": datetime.now(KST).isoformat()})
                print("US_WINDOW_CLOSED")
                return
            state = {
                "status": "FAILED",
                "failed_at": datetime.now(KST).isoformat(),
                "error_type": type(exc).__name__,
                "reason": safe_reason(exc),
                **error_details(exc),
                "date": schedule["date"],
            }
            write_private_json(work / "state.json", state)
            write_private_json(base / "latest-state.json", state)
            if not testing:
                record_failure(directory, exc, at=datetime.now(KST))
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("tick", "collect", "prepare", "send", "recover"))
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--shared-broker-root", type=Path,
                        help="Explicit absolute guardian root, used only for broker preparation")
    args = parser.parse_args()
    if args.test and args.action in ("tick", "recover"):
        parser.error("--test requires prepare, send or collect")
    logging.disable(logging.CRITICAL)
    try:
        options = {"shared_broker_root": args.shared_broker_root} if args.shared_broker_root is not None else {}
        broker_process.run_cli(lambda: run(args.action, testing=args.test, **options))
    except Exception as exc:
        try:
            write_private_json(
                ROOT / "data/briefings/us/scheduler-state.json",
                {
                    "status": "FAILED",
                    "action": args.action,
                    "failed_at": datetime.now(KST).isoformat(),
                    "reason": safe_reason(exc),
                },
            )
        except OSError:
            pass
        if args.action in ("tick", "prepare", "recover") and not args.test and auth_failure(exc):
            try:
                day = session_schedule(datetime.now(KST))["date"]
                asyncio.run(send_auth_alert(ROOT, ROOT / "data/briefings/us" / day, "US"))
            except Exception as alert_exc:
                print(f"US_AUTH_ALERT_FAILED ({type(alert_exc).__name__})")
        print(f"US_BRIEFING_FAILED ({safe_reason(exc)})")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
