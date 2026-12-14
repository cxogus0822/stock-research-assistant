"""Owner-only command handling. No broker, order, scheduler, or outbound client."""

import json
import os
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.app.korean_briefing import prepare_channel_draft
from backend.app.korean_research import (
    render_research_report,
    render_screening_notice,
    split_discord_markdown,
)

from backend.app.discord_identity import APPLICATION_ID
KST = ZoneInfo("Asia/Seoul")
DISABLED_FLAGS = ("live_trading_enabled",)
SNOWFLAKE = re.compile(r"[1-9][0-9]{16,19}\Z")


def read_json(path, limit=2_000_000):
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("FILE_TOO_LARGE")
    return json.loads(raw)


def load_connection(path):
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("PRIVATE_CONNECTION_FILE_REQUIRED")
    config = read_json(path, 16000)
    if (config.get("application_id") != APPLICATION_ID
            or config.get("status") != "CONNECTION_CHECKED"
            or any(config.get(flag) is not False for flag in DISABLED_FLAGS)):
        raise ValueError("DISABLED_ACTIONS_REQUIRED")
    if any(type(config.get(flag)) is not bool for flag in ("send_enabled", "schedule_enabled")):
        raise ValueError("INVALID_DELIVERY_FLAGS")
    if config["schedule_enabled"] and not config["send_enabled"]:
        raise ValueError("SCHEDULE_REQUIRES_DELIVERY")
    for key in ("application_id", "bot_id", "guild_id", "channel_id", "owner_user_id"):
        if not isinstance(config.get(key), str) or not SNOWFLAKE.fullmatch(config[key]):
            raise ValueError("INVALID_DISCORD_ID")
    if "us_channel_id" in config:
        if (not isinstance(config["us_channel_id"], str) or not SNOWFLAKE.fullmatch(config["us_channel_id"])
                or config["us_channel_id"] == config["channel_id"]):
            raise ValueError("INVALID_US_CHANNEL")
        if any(type(config.get(k)) is not bool for k in ("us_send_enabled", "us_schedule_enabled")):
            raise ValueError("INVALID_US_FLAGS")
        if config["us_schedule_enabled"] and not config["us_send_enabled"]:
            raise ValueError("US_SCHEDULE_REQUIRES_DELIVERY")
    elif config.get("us_send_enabled") or config.get("us_schedule_enabled"):
        raise ValueError("US_CHANNEL_REQUIRED")
    if "exit_channel_id" in config:
        if (not isinstance(config["exit_channel_id"], str)
                or not SNOWFLAKE.fullmatch(config["exit_channel_id"])
                or config["exit_channel_id"] in (config["channel_id"], config.get("us_channel_id"))):
            raise ValueError("INVALID_EXIT_CHANNEL")
    token = config.get("bot_token")
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ValueError("BOT_TOKEN_REQUIRED")
    return config


def write_private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def authorized(config, context):
    return all(str(context.get(key)) == config[expected] for key, expected in (
        ("application_id", "application_id"), ("user_id", "owner_user_id"),
        ("guild_id", "guild_id"), ("channel_id", "channel_id")))


class CommandService:
    def __init__(self, config, directory):
        self.config = config
        self.directory = Path(directory)

    def handle_us(self, command, context, *, code=None, now=None):
        from backend.app.us_briefing import briefing_text, session_schedule, split_us_markdown
        us_config = {**self.config, "channel_id": self.config["us_channel_id"]}
        if not authorized(us_config, context):
            return {"status": "DENIED", "content": "지정된 사용자와 해외 브리핑 채널에서만 사용할 수 있습니다."}
        if any(self.config.get(flag) is not False for flag in DISABLED_FLAGS):
            raise ValueError("DISABLED_ACTIONS_REQUIRED")
        now = now or datetime.now(KST)
        if now.tzinfo is None or not SNOWFLAKE.fullmatch(str(context.get("interaction_id", ""))):
            raise ValueError("INVALID_US_CONTEXT")
        if command == "브리핑":
            content = briefing_text(self.directory, now, code)
        elif command == "상태":
            schedule = session_schedule(now)
            timing = (datetime.fromisoformat(schedule["send_at"]).astimezone(KST).strftime("오늘 %H:%M KST")
                      if schedule["is_session"] else "오늘 미국 휴장 · 정규 브리핑 발송 없음")
            state_path = self.directory.parent / "briefings/us/latest-state.json"
            state = read_json(state_path) if state_path.exists() else {}
            label = {"READY": "준비 완료", "PARTIAL_READY": "분석 완료분 준비 · 나머지 조사 대기", "FAILED": "분석 실패", "COLLECTING": "자료 수집 중",
                     "ANALYZING": "원문 분석 중"}.get(state.get("status"), "아직 실행 전")
            stamp = state.get("finished_at", state.get("failed_at", ""))
            from backend.app.us_manual_orders import load_controls as us_controls
            try:
                controls = us_controls(self.directory / 'us-orders')
                manual = ('켜짐' if controls['enabled'] else '꺼짐') + f" · 1회 ${controls['max_order_usd']:,} / 한국 날짜 하루 ${controls['max_daily_usd']:,}"
            except (OSError, ValueError):
                manual = '꺼짐'
            try:
                audit = read_json(self.directory.parent / 'briefings/us' / schedule['date'] / 'coverage-audit.json', limit=20_000_000)
                counts = audit.get('counts',{})
                from backend.app.us_security_registry import coverage_counts
                securities = coverage_counts(audit['stocks'])
                coverage_text = (f"종목 대조: {len(audit['stocks']):,}개 · 조사 대기 "
                    f"{counts.get('SCREEN_PENDING',0)+counts.get('RESEARCH_PENDING',0)+counts.get('COLLECTION_PENDING',0)}개 · "
                    f"종목 신원 미확인 {securities['unresolved']}개 · "
                    f"별도 은행 공시 {securities['banks']}개 · 상태·종류 확인 후 후보 제외 {securities['excluded']}개\n")
            except (OSError, ValueError, TypeError, KeyError):
                coverage_text = ''
            delivery_path = self.directory.parent / 'briefings/us' / schedule['date'] / 'delivery-state.json'
            recovery_path = delivery_path.with_name('recovery-delivery-state.json')
            if recovery_path.exists():
                delivery_path = recovery_path
            try:
                delivery = read_json(delivery_path)
            except (OSError, ValueError, TypeError):
                delivery = {}
            delivery_label = {'SENT': '발송 완료', 'RETRY_WAIT': '전송 제한 해제 후 이어 보내기 대기',
                              'REJECTED': '전송 거절 · 권한/연결 확인 후 미발송 페이지 재시도',
                              'UNCERTAIN': '접수 여부 확인 중 · 중복 발송 보류',
                              'SENDING': '전송 중', 'FAILED': '발송 실패 · 연결/권한 확인 필요',
                              'WINDOW_EXPIRED': '발송 기한 만료', 'OUTSIDE_WINDOW': '발송 시간 외'}.get(
                                  delivery.get('status'), '아직 발송 전')
            if (not delivery.get('recovery') and schedule['is_session'] and delivery.get('status') not in (None, 'SENT')
                    and now >= datetime.fromisoformat(schedule['send_at']) + timedelta(minutes=20)):
                delivery_label = '발송 기한 종료 · 미완료 상태 확인 필요'
            if delivery.get('kind') == 'FAILURE_NOTICE':
                delivery_label = '분석 실패 안내: ' + delivery_label
            if delivery.get('recovery'):
                delivery_label = '복구 브리핑: ' + delivery_label
            content = ("**해외주식 비서 연결 정상**\n미국 정규장 시작 30분 전 · 서머타임 자동 반영\n"
                       f"발송: {timing}\n예약: {'켜짐' if self.config.get('us_schedule_enabled') else '꺼짐'}\n"
                       f"최근 분석: {label} {stamp}\n"
                       f"오늘 전송: {delivery_label}\n"
                       f"{coverage_text}"
                       "SEC 전체 공시 목록·기업 발표·뉴스·재무 연결 · 국내와 같은 별점 배점\n"
                       f"미국 수동 실매수: {manual} · 본인 확인 후 정규장 지정가 · USD 잔고만 사용\n"
                       "`/브리핑` 목록 · 종목 입력 시 회사명 자동완성\n"
                       "`/매수검토` → `/실주문확인` (확인문구: 실제매수) → `/주문조회` · `/실주문취소`\n"
                       "장 전 `/매수검토`는 자동으로 장 시작 예약 검토 → 확인문구 `예약매수`")
        else:
            return {"status": "UNKNOWN_COMMAND", "content": "해외 채널에서는 /상태와 /브리핑을 사용할 수 있습니다."}
        pages = split_us_markdown(content)
        if len(pages) > 1:
            pages = [f"{p}\n\n-# {i}/{len(pages)} 페이지" for i, p in enumerate(pages, 1)]
        write_private_json(self.directory / "last-command.json", {
            "command": command, "interaction_id": str(context["interaction_id"]),
            "received_at": now.isoformat(), "market": "US", "response_delivery": "PENDING"})
        return {"status": "US_BRIEFING_VIEW", "content": pages[0], "additional_contents": pages[1:]}

    def briefing_text(self, now, code=None):
        path = self.directory / "briefing.json"
        if not path.exists():
            return "오늘의 검토된 브리핑이 아직 준비되지 않았습니다. 추천 종목·별점은 평가 보류입니다."
        try:
            report = read_json(path, 30_000_000)
            if report.get("report_type") == "SCREENING_ONLY":
                return render_screening_notice(report, today=now.astimezone(KST).date().isoformat(), code=code)
            if report.get("report_type") == "RESEARCH_V1":
                return render_research_report(report, today=now.astimezone(KST).date().isoformat(), code=code)
            if report.get("as_of") != now.astimezone(KST).date().isoformat():
                return "오늘 날짜의 브리핑이 없습니다. 과거 보고서를 오늘의 추천으로 표시하지 않습니다."
            # Re-render validated fields, never trust an arbitrary stored message or rating.
            draft = prepare_channel_draft(report, "discord")
        except (ValueError, TypeError, KeyError, AttributeError, OSError):
            return "브리핑 자료 검증에 실패했습니다. 추천·별점은 보류하고 자료를 다시 확인해야 합니다."
        return ("**수동 조회 · 분석 미완료**\n" + draft["content"]
                + "\n하루 5~10종목과 별점 제공은 선별·가격 검증을 완료한 뒤 가능합니다.")

    def handle(self, command, context, *, code=None, quantity=None, now=None):
        if self.config.get("us_channel_id") and str(context.get("channel_id")) == self.config["us_channel_id"]:
            return self.handle_us(command, context, code=code, now=now)
        if not authorized(self.config, context):
            return {"status": "DENIED", "content": "지정된 사용자와 서버의 브리핑 채널에서만 사용할 수 있습니다."}
        if any(self.config.get(flag) is not False for flag in DISABLED_FLAGS):
            raise ValueError("DISABLED_ACTIONS_REQUIRED")
        now = now or datetime.now(KST)
        if now.tzinfo is None:
            raise ValueError("TIMEZONE_REQUIRED")
        interaction_id = str(context.get("interaction_id", ""))
        if not SNOWFLAKE.fullmatch(interaction_id):
            raise ValueError("INVALID_INTERACTION_ID")
        if command == "상태":
            from backend.app.korean_manual_orders import load_controls
            try:
                manual_enabled = load_controls(self.directory)['enabled']
            except (OSError, ValueError):
                manual_enabled = False
            order_status = "수동 확인 주문 켜짐 · 자동매매 꺼짐" if manual_enabled else "꺼짐"
            progress = ""
            morning = self.directory.parent / "briefings/morning" / now.astimezone(KST).date().isoformat()
            states = sorted(morning.glob("*/state.json"))
            if states:
                try:
                    latest = read_json(states[-1], 16000)
                    label = {"COLLECTING": "자료 수집 중", "ANALYZING": "원문 분석 중", "READY": "준비 완료",
                             "FAILED": "분석 실패 · 과거 자료 발송 안 함", "HOLIDAY": "휴장 안내 준비 완료"}
                    progress = f"오늘 분석: {label.get(latest.get('status'), '확인 필요')}\n"
                except (OSError, ValueError, TypeError):
                    progress = "오늘 분석: 상태 확인 필요\n"
            deliveries = sorted(morning.glob("delivery-*.json"))
            if deliveries:
                try:
                    receipts = [read_json(path, 16000) for path in deliveries]
                    receipt = max(receipts, key=lambda r: r.get("started_at", ""))
                    labels = {"SENT": "디스코드 접수 완료", "REJECTED": "전송 거부 · 채널 권한/연결 확인 필요",
                              "UNCERTAIN": "성공 여부 불확실 · 중복 방지를 위해 재전송 중단", "SENDING": "전송 중"}
                    kind = {"FAILURE_NOTICE": "분석 실패 안내 · ",
                            "RECOVERED_MORNING_INPUTS": "복구 브리핑 지연 전송 · "}.get(receipt.get("kind"), "")
                    progress += f"최근 발송: {kind}{labels.get(receipt.get('status'), '확인 필요')}\n"
                except (OSError, ValueError, TypeError):
                    progress += "최근 발송: 상태 확인 필요\n"
            result = {"status": "STATUS", "content": (
                "**주식비서 연결 정상**\n"
                "명령 수신: 켜짐 · 이 응답은 요청자에게만 보입니다.\n"
                f"자동 브리핑 발송: {'켜짐' if self.config['send_enabled'] else '꺼짐'}\n"
                f"예약: {'매일 08:30 KST · 06:30/07:40/08:10 분석' if self.config['schedule_enabled'] else '꺼짐'}\n"
                f"실거래: {order_status}\n"
                + progress +
                "관찰 별점: 자료 기반 자동 산정 · 적정가·수익성 검증은 별도\n"
                "`/브리핑` 분석 상태 조회 · `/매수검토` 실제 시세·현금·지정가 확인\n"
                "`/매수검토` → `/실주문확인`: 본인이 확정한 지정가·수량만 실제 주문. 검토만으로 주문되지 않으며 별도 확인이 필요합니다.\n"
                "장 전 `/매수검토`는 자동으로 장 시작 예약 검토 → 확인문구 `예약매수`")}
        elif command == "브리핑":
            pages = split_discord_markdown(self.briefing_text(now, code))
            if len(pages) > 1:
                pages = [f"{page}\n\n-# {index}/{len(pages)} 페이지"
                         for index, page in enumerate(pages, 1)]
            result = {"status": "BRIEFING_RESEARCH_VIEW", "content": pages[0],
                      "additional_contents": pages[1:]}
        else:
            return {"status": "UNKNOWN_COMMAND", "content": "지원하지 않는 명령입니다."}
        write_private_json(self.directory / "last-command.json", {
            "interaction_id": interaction_id, "command": command, "status": result["status"],
            "received_at": now.isoformat(), "response_delivery": "PENDING"})
        return result
