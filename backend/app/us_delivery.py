"""Isolated US delivery receipts; no stale sends or ambiguous retries."""

import fcntl
import hashlib
import json
import time
from datetime import timedelta

import httpx

from backend.app.briefing_window import record_window_closed, us_deadline
from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_research import instant
from backend.app.us_briefing import MAX_US_PAGES, NY, phase, render_report, split_us_markdown
from backend.app.us_discord_delivery import post_us_pages


def validate_us_artifact(artifact, now, schedule, *, testing=False, recovery=False):
    if (
        artifact.get("date") != schedule["date"]
        or artifact.get("status") != "READY"
        or artifact.get("report", {}).get("schedule") != schedule
        or (not testing and artifact.get("report", {}).get("testing"))
    ):
        raise ValueError("US_TODAY_ARTIFACT_REQUIRED")
    cutoff, generated = instant(artifact["information_cutoff"]), instant(artifact["generated_at"])
    if not cutoff <= generated <= now or cutoff.astimezone(NY).date().isoformat() != schedule["date"]:
        raise ValueError("US_ARTIFACT_TIME_INVALID")
    if bool(artifact.get("report", {}).get("recovery")) != recovery:
        raise ValueError("US_ARTIFACT_RECOVERY_MODE_MISMATCH")
    coverage = artifact.get("report", {}).get("coverage", {})
    if not artifact.get("report", {}).get("stocks") and not coverage.get("reviewed_count") and (
        coverage.get("pending_candidates") or coverage.get("source_incomplete")
    ):
        raise ValueError("US_ANALYSIS_EMPTY_WITH_PENDING_WORK")
    if not testing and not recovery and not instant(schedule["prepare_at"]) <= cutoff <= generated <= instant(
        schedule["send_at"]
    ):
        raise ValueError("US_ARTIFACT_OUTSIDE_PREOPEN_WINDOW")
    pages = artifact["pages"]
    if (
        not isinstance(pages, list)
        or not 1 <= len(pages) <= MAX_US_PAGES
        or any(
            not isinstance(p, str) or not p.strip() or len(p.encode("utf-16-le")) // 2 > 1900 for p in pages
        )
    ):
        raise ValueError("US_ARTIFACT_PAGES_INVALID")
    if (
        hashlib.sha256(json.dumps(pages, ensure_ascii=False).encode()).hexdigest()
        != artifact["content_sha256"]
    ):
        raise ValueError("US_ARTIFACT_CONTENT_CHANGED")
    if artifact.get("report", {}).get("report_type") == "US_RESEARCH_V1":
        # Apply the current display policy even to an older prepared artifact.
        pages = split_us_markdown(render_report(artifact["report"], now, allow_historical=recovery))
        if len(pages) > MAX_US_PAGES:
            raise ValueError("US_ARTIFACT_PAGES_INVALID")
    return pages


async def deliver_us(config, directory, now, schedule, *, testing=False, recovery=False, catchup=False, http=None):
    """Separate delivery lock: background news collection cannot hold up a send."""
    if catchup and (not recovery or testing):
        raise ValueError("US_CATCHUP_MODE_INVALID")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "delivery.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "ALREADY_RUNNING"
        runtime = directory / ("catchup-delivery-state.json" if catchup else "recovery-delivery-state.json" if recovery else "test-delivery-state.json" if testing else "delivery-state.json")
        state = {"date": schedule["date"], "checked_at": now.isoformat(), "recovery": recovery}
        try:
            write_private_json(runtime, {**state, "status": "SENDING"})
            result = await _deliver_us(
                config, directory, now, schedule, testing=testing, recovery=recovery, catchup=catchup, http=http, state=state
            )
            write_private_json(runtime, {**state, "status": result})
            return result
        except Exception as exc:
            if isinstance(exc, httpx.HTTPStatusError):
                state["http_status"] = exc.response.status_code
            write_private_json(runtime, {**state, "status": "FAILED", "error_type": type(exc).__name__})
            raise


async def _deliver_us(config, directory, now, schedule, *, testing, recovery, catchup, http, state):
    if (
        not config.get("us_send_enabled")
        or (not testing and not config.get("us_schedule_enabled"))
        or not config.get("us_channel_id")
        or config["us_channel_id"] == config["channel_id"]
    ):
        raise ValueError("US_DELIVERY_DISABLED")
    if not testing and not recovery and phase(now, schedule) != "SEND":
        return "OUTSIDE_WINDOW"
    if not testing and recovery and (not schedule.get("is_session") or now >= us_deadline(schedule)):
        if schedule.get("is_session"):
            record_window_closed(directory, now, us_deadline(schedule))
        return "WINDOW_CLOSED"
    if http is None:
        async with httpx.AsyncClient(
            base_url="https://discord.com/api/v10/",
            timeout=20,
            follow_redirects=False,
            headers={"Authorization": "Bot " + config["bot_token"]},
        ) as client:
            return await _deliver_us(
                config, directory, now, schedule, testing=testing, recovery=recovery, catchup=catchup, http=client, state=state
            )
    key = "us-" + schedule["date"] + ("-catchup" if catchup else "-recovery" if recovery else "-test" if testing else "-preopen")
    path = directory / f"delivery-{key}.json"
    # A real report already being sent takes precedence over a later missing artifact.
    existing = read_json(path) if path.exists() else {}
    if existing.get("status") == "SENT":
        state["kind"] = existing.get("kind", "BRIEFING")
        return "SENT"
    kind = "BRIEFING"
    if existing.get("version") == 2:
        pages = []  # Resume the frozen, previously validated report.
    elif existing.get("status") in ("SENDING", "UNCERTAIN"):
        return existing["status"]
    else:
        try:
            artifact = read_json(directory / ("catchup-ready.json" if catchup else "recovery-ready.json" if recovery else "test-ready.json" if testing else "ready.json"))
            pages = validate_us_artifact(artifact, now, schedule, testing=testing, recovery=recovery)
        except (OSError, ValueError, TypeError, KeyError):
            if testing or recovery:
                raise ValueError("US_TEST_ARTIFACT_INVALID") from None
            kind = "FAILURE_NOTICE"
            pages = [
                "## 🇺🇸 해외주식 브리핑\n\n오늘 장 시작 전 분석을 완료하지 못했습니다. "
                "과거 종목을 오늘의 관찰 목록으로 보내지 않았습니다. `/상태`에서 확인해주세요."
            ]
    if kind == "FAILURE_NOTICE":
        key += "-failure"
        path = directory / f"delivery-{key}.json"
    state["kind"] = kind
    if pages:
        if testing:
            pages = ["**연결 시험 · 정규 예약 브리핑 아님**\n\n" + pages[0], *pages[1:]]
        elif not recovery and now >= instant(schedule["send_at"]) + timedelta(minutes=2):
            pages = ["**연결 복구 후 지연 전송**\n\n" + pages[0], *pages[1:]]
    started = time.monotonic()

    def clock():
        return now + timedelta(seconds=time.monotonic() - started)

    deadline = (
        now + timedelta(minutes=10) if testing or recovery else instant(schedule["send_at"]) + timedelta(minutes=20)
    )
    if recovery and not testing:
        deadline = min(deadline, us_deadline(schedule))
    channel = await http.get(f"channels/{config['us_channel_id']}")
    channel.raise_for_status()
    if channel.json().get("guild_id") != config["guild_id"] or channel.json().get("type") != 0:
        raise ValueError("US_CHANNEL_MISMATCH")
    return await post_us_pages(http, config, pages, path, key=key, kind=kind, clock=clock, deadline=deadline)
