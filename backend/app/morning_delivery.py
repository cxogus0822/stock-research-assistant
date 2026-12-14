"""Fixed-channel Discord delivery with a durable reservation before each send."""

import fcntl
import hashlib
import json
import re
from datetime import datetime, time

import httpx

from backend.app.briefing_window import morning_deadline, record_window_closed
from backend.app.discord_commands import load_connection, read_json, write_private_json
from backend.app.korean_research import KST, instant, render_research_report, split_discord_markdown


def validate_artifact(artifact, now, *, testing=False, report_date=None):
    report_date = report_date or now.date().isoformat()
    if artifact.get("date") != report_date or artifact.get("status") not in ("READY", "HOLIDAY"):
        raise ValueError("TODAY_READY_ARTIFACT_REQUIRED")
    cutoff, generated = instant(artifact["information_cutoff"]), instant(artifact["generated_at"])
    if not cutoff <= generated <= now or cutoff.date().isoformat() != report_date:
        raise ValueError("INVALID_DELIVERY_TIMESTAMPS")
    if not testing and cutoff.time().replace(tzinfo=None) < time(5):
        raise ValueError("OUTSIDE_MORNING_INFORMATION_WINDOW")
    pages = artifact.get("pages")
    if (not isinstance(pages, list) or not 1 <= len(pages) <= 8
            or any(not isinstance(p, str) or not p.strip() or len(p) > 1900 for p in pages)):
        raise ValueError("INVALID_DELIVERY_PAGES")
    digest = hashlib.sha256(json.dumps(pages, ensure_ascii=False).encode()).hexdigest()
    if digest != artifact.get("content_sha256"):
        raise ValueError("DELIVERY_CONTENT_CHANGED")
    if (artifact.get("report") or {}).get("report_type") == "RESEARCH_V1":
        # Recompute ratings and apply the current minimum to already prepared reports too.
        pages = split_discord_markdown(render_research_report(artifact["report"], today=report_date))
        if len(pages) > 8:
            raise ValueError("INVALID_DELIVERY_PAGES")
    return pages


async def post_pages(http, config, pages, ledger_path, *, key, kind="BRIEFING", deadline=None):
    """An uncertain request is not retried automatically, including after restart."""
    if config.get("live_trading_enabled") is not False or config.get("send_enabled") is not True:
        raise ValueError("DELIVERY_NOT_AUTHORIZED")
    if ledger_path.exists():
        ledger = read_json(ledger_path)
        if ledger.get("status") in ("SENDING", "UNCERTAIN", "SENT"):
            return ledger["status"]
    ledger = {"key": key, "kind": kind, "status": "SENDING", "pages": [],
              "started_at": datetime.now(KST).isoformat()}
    write_private_json(ledger_path, ledger)
    for index, page in enumerate(pages):
        if deadline is not None and datetime.now(KST) >= deadline:
            ledger.update(status="WINDOW_CLOSED", finished_at=datetime.now(KST).isoformat())
            write_private_json(ledger_path, ledger)
            return "WINDOW_CLOSED"
        nonce = str(int(hashlib.sha256(f"{key}:{index}".encode()).hexdigest()[:15], 16))
        ledger["pages"].append({"index": index, "nonce": nonce, "status": "RESERVED"})
        write_private_json(ledger_path, ledger)
        try:
            response = await http.post(f"channels/{config['channel_id']}/messages", json={
                "content": page + (f"\n\n-# {index + 1}/{len(pages)} 페이지" if len(pages) > 1 else ""),
                "nonce": nonce, "enforce_nonce": True, "allowed_mentions": {"parse": []}, "flags": 4})
            ledger["pages"][-1]["http_status"] = response.status_code
            if response.status_code != 200:
                try:
                    body = response.json()
                    ledger["pages"][-1]["api_error_code"] = body.get("code")
                    # Field paths help diagnose a rejected payload without persisting content or tokens.
                    ledger["pages"][-1]["invalid_fields"] = list(body.get("errors", {}))
                except ValueError:
                    pass
                raise ValueError("DISCORD_SEND_FAILED")
            message = response.json()
            if str(message.get("channel_id")) != config["channel_id"] or not message.get("id"):
                raise ValueError("DISCORD_RESPONSE_INVALID")
            ledger["pages"][-1].update(status="ACCEPTED", message_id=message["id"])
            write_private_json(ledger_path, ledger)
        except Exception:
            # A definite 4xx rejection of the first page sent nothing, so a later
            # scheduled attempt may retry after permissions/connectivity are fixed.
            rejected = ledger["pages"][-1].get("http_status") in (400, 401, 403, 404, 429)
            ledger["status"] = "REJECTED" if rejected and len(ledger["pages"]) == 1 else "UNCERTAIN"
            write_private_json(ledger_path, ledger)
            raise ValueError("DELIVERY_REJECTED" if ledger["status"] == "REJECTED"
                             else "DELIVERY_UNCERTAIN_NO_AUTOMATIC_RESEND") from None
    ledger.update(status="SENT", finished_at=datetime.now(KST).isoformat())
    write_private_json(ledger_path, ledger)
    return "SENT"


async def deliver_morning(root, directory, *, testing=False):
    now = datetime.now(KST)
    report_day = directory.name if re.fullmatch(r"\d{4}-\d{2}-\d{2}", directory.name) else now.date().isoformat()
    deadline = morning_deadline(report_day)
    if not testing and now >= deadline:
        record_window_closed(directory, now, deadline)
        print("DELIVERY_WINDOW_CLOSED")
        return
    config = load_connection(root / "data/discord/connection.json")
    if not testing and report_day == now.date().isoformat() and now.time().replace(tzinfo=None) < time(8, 30):
        print("BEFORE_DELIVERY_TIME")
        return
    if not config["send_enabled"] or (not testing and not config["schedule_enabled"]):
        raise ValueError("DELIVERY_DISABLED")
    with (directory / "delivery.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        key = report_day + ("-test" if testing else "-0830")
        normal = directory / f"delivery-{key}.json"
        prior = read_json(normal) if normal.exists() else {}
        if prior.get("status") in ("SENDING", "UNCERTAIN"):
            print("DELIVERY_ALREADY_RESERVED")
            return
        update = not testing and prior.get("status") == "SENT"
        if prior.get("status") == "SENT" and not update:
            print("DELIVERY_ALREADY_RESERVED")
            return
        if update:
            followup = directory / f"delivery-{key}-update.json"
            if followup.exists() and read_json(followup).get("status") in ("SENT", "SENDING", "UNCERTAIN"):
                print("DELIVERY_UPDATE_ALREADY_RESERVED")
                return
        artifact_path = directory / ("test-ready.json" if testing else "ready.json")
        kind = "BRIEFING_UPDATE" if update else "BRIEFING"
        try:
            artifact = read_json(artifact_path, 30_000_000)
            pages = validate_artifact(artifact, now, testing=testing, report_date=report_day)
            if update and instant(artifact["generated_at"]) <= instant(prior["started_at"]):
                print("DELIVERY_ALREADY_RESERVED")
                return
        except (OSError, ValueError, KeyError, TypeError):
            if update:
                print("NO_COMPLETED_UPDATE")
                return
            if testing:
                raise ValueError("TEST_BRIEFING_NOT_READY") from None
            if report_day != now.date().isoformat():
                print("OLDER_REPORT_NOT_READY")
                return
            kind = "FAILURE_NOTICE"
            pages = ["## 🇰🇷 국내주식 브리핑\n\n**오늘 분석을 제시간에 완료하지 못했습니다.**\n"
                     "자료 수집·AI 연결·분석 검증 상태를 확인해야 합니다. 과거 종목을 오늘 추천으로 보내지 않았습니다.\n\n"
                     "-# `/상태`로 분석·전송 상태 확인"]
            failure = directory / f"delivery-{key}-failure.json"
            if failure.exists() and read_json(failure).get("status") in ("SENT", "SENDING", "UNCERTAIN"):
                print("FAILURE_NOTICE_ALREADY_RESERVED")
                return
        if not testing and kind in ("BRIEFING", "BRIEFING_UPDATE") and (update
                or report_day != now.date().isoformat()
                or now.time().replace(tzinfo=None) >= time(8, 32)):
            title = "추가 분석 완료" if update else "분석 완료 후 지연 전송"
            prefix = (f"**{report_day} 브리핑 · {title}**\n"
                      f"정보 기준 {instant(artifact['information_cutoff']).strftime('%m/%d %H:%M KST')} · "
                      "매수 전 현재가 확인\n\n")
            pages = ([prefix + pages[0], *pages[1:]] if len(prefix + pages[0]) <= 1900
                     else [prefix.rstrip(), *pages])
        async with httpx.AsyncClient(base_url="https://discord.com/api/v10/", timeout=20,
            follow_redirects=False, headers={"Authorization": "Bot " + config["bot_token"]}) as http:
            channel = await http.get(f"channels/{config['channel_id']}")
            channel.raise_for_status()
            if str(channel.json().get("guild_id")) != config["guild_id"] or channel.json().get("type") != 0:
                raise ValueError("DELIVERY_CHANNEL_MISMATCH")
            # An accepted failure notice must not consume the day's real briefing.
            # Keep both receipts so retries deduplicate each kind independently.
            if kind == "FAILURE_NOTICE":
                existing = directory / f"delivery-{key}.json"
                if existing.exists() and read_json(existing).get("status") in ("SENT", "SENDING", "UNCERTAIN"):
                    print("DELIVERY_ALREADY_RESERVED")
                    return
                key += "-failure"
            elif update:
                key += "-update"
            status = await post_pages(http, config, pages, directory / f"delivery-{key}.json", key=key, kind=kind,
                                      deadline=None if testing else deadline)
            print(f"DELIVERY_{kind}_{status}")
