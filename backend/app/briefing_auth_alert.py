"""Actionable, deduplicated Discord notice when briefing AI authentication fails."""

from pathlib import Path

import httpx

from backend.app.analysis_provider import SETTINGS, health_directory

from backend.app.briefing_runtime import error_details, read_state
from backend.app.discord_commands import load_connection, read_json
from backend.app.morning_delivery import post_pages


def auth_failure(exc):
    details = error_details(exc)
    return "AI_AUTH_REQUIRED" in (details["error_code"], details["blocking_error_code"])


async def pending_auth_alert(root, directory, market):
    """Retry an unsent warning while a global auth cooldown blocks research."""
    state = read_state(health_directory(root) / "retry-state.json")
    if state.get("error_code") != "AI_AUTH_REQUIRED":
        return "NOT_BLOCKED"
    try:
        return await send_auth_alert(root, directory, market)
    except Exception as exc:
        return "FAILED_" + type(exc).__name__


async def send_auth_alert(root, directory, market):
    if market not in ("KR", "US"):
        raise ValueError("INVALID_BRIEFING_MARKET")
    root, directory = Path(root), Path(directory)
    config = load_connection(root / "data/discord/connection.json")
    enabled = config.get("schedule_enabled") and config.get("send_enabled") if market == "KR" else (
        config.get("us_schedule_enabled") and config.get("us_send_enabled"))
    if not enabled or config.get("live_trading_enabled") is not False:
        return "DISABLED"
    ledger = directory / "delivery-auth-alert.json"
    if ledger.exists() and read_json(ledger).get("status") in ("SENT", "SENDING", "UNCERTAIN"):
        return "ALREADY_RESERVED"
    channel_id = config["channel_id"] if market == "KR" else config["us_channel_id"]
    title = "국내주식" if market == "KR" else "해외주식"
    recovery = ("Codex 분석 로그인이 거부되었습니다. 실행 장치에서 Codex 로그인을 다시 완료해주세요. "
                if SETTINGS.provider == "codex" else
                f"{SETTINGS.provider} 분석 인증을 확인하지 못했습니다. 실행 장치의 API 키를 확인하고 분석 프로세스를 재시작해주세요. ")
    content = (f"## ⚠️ {title} 브리핑 분석 연결 확인 필요\n\n"
               + recovery +
               "연결이 복구되면 남은 예약 시간 안에 저장된 분석을 이어갑니다.\n\n"
               "-# 아직 검증된 종목 브리핑이 아닙니다. 실거래는 실행하지 않습니다.")
    async with httpx.AsyncClient(base_url="https://discord.com/api/v10/", timeout=20,
                                 follow_redirects=False,
                                 headers={"Authorization": "Bot " + config["bot_token"]}) as http:
        channel = await http.get(f"channels/{channel_id}")
        channel.raise_for_status()
        if str(channel.json().get("guild_id")) != config["guild_id"] or channel.json().get("type") != 0:
            raise ValueError("AUTH_ALERT_CHANNEL_MISMATCH")
        delivery_config = {**config, "channel_id": channel_id, "send_enabled": True}
        return await post_pages(http, delivery_config, [content], ledger,
                                key=f"{market.lower()}-{directory.name}-auth-alert", kind="AUTH_ALERT")
