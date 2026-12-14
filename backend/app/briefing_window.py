"""Bound automatic briefing work to the session it was prepared for."""

from datetime import date, datetime, time, timedelta

from backend.app.discord_commands import write_private_json
from backend.app.korean_research import KST, instant


def morning_deadline(report_day):
    return datetime.combine(date.fromisoformat(report_day), time(9, 30), KST)


def us_deadline(schedule):
    return instant(schedule["open_at"]) + timedelta(minutes=30)


def record_window_closed(directory, now, deadline):
    """Keep pending inputs and receipts; a missed deadline is not completion."""
    path = directory / "automatic-window-closed.json"
    if not path.exists():
        write_private_json(path, {
            "status": "WINDOW_CLOSED", "checked_at": now.isoformat(),
            "deadline": deadline.isoformat(),
            "reason": "자동 분석·발송 시간 종료. 미완료 자료와 오류 기록은 보존합니다.",
        })
