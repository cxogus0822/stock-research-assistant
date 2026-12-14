"""Interactive local credential setup; Discord GET requests only, no messages."""

import asyncio
import getpass
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import httpx

from backend.app.discord_identity import APPLICATION_ID
CONFIG_PATH = Path(__file__).resolve().parents[1] / "data/discord/connection.json"


class SetupError(Exception):
    """Only fixed, non-secret errors may be displayed to the user."""


def snowflake(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{16,19}", value):
        raise SetupError("디스코드 식별 정보를 확인하지 못했습니다.")
    return value


def unique_named(rows, name, *, channel=False, chooser=None):
    if not isinstance(rows, list):
        raise SetupError("디스코드 목록을 확인하지 못했습니다.")
    eligible = [r for r in rows if isinstance(r, dict) and (not channel or r.get("type") == 0)]
    if not eligible:
        if channel:
            raise SetupError("선택한 서버에 텍스트 채널이 없습니다. 채널 생성과 봇 권한을 확인해주세요.")
        raise SetupError("봇이 참여한 서버가 없습니다. 봇 초대를 완료했는지 확인해주세요.")
    if chooser is not None:
        selected_id = chooser("텍스트 채널" if channel else "서버", eligible)
        found = [r for r in eligible if r.get("id") == selected_id]
        if len(found) != 1:
            raise SetupError("목록에 있는 서버 또는 채널 하나를 선택해주세요.")
        return found[0]
    found = [r for r in eligible if r.get("name") == name]
    if len(found) != 1:
        raise SetupError("서버 또는 텍스트 채널 이름이 없거나 중복됩니다. 이름을 확인해주세요.")
    return found[0]


def display_name(value):
    return "".join(c for c in str(value) if c.isprintable())[:100]


def choose_in_terminal(label, rows):
    print(f"\n봇을 연결할 {label}을 번호로 선택해주세요.")
    for number, row in enumerate(rows, 1):
        print(f"  {number}. {display_name(row.get('name', ''))} (ID: {snowflake(row.get('id'))})")
    while True:
        answer = input(f"{label} 번호 (취소: q): ").strip()
        if answer.lower() == "q":
            raise SetupError("설정을 취소했습니다.")
        if answer.isascii() and answer.isdecimal() and len(answer) <= 4:
            index = int(answer) - 1
            if 0 <= index < len(rows):
                return rows[index]["id"]
        print("목록의 번호를 입력해주세요.")


async def verify_connection(token, *, transport=None, chooser=None):
    if not token or any(c.isspace() for c in token) or len(token) > 512:
        raise SetupError("봇 토큰을 다시 확인해주세요.")
    async with httpx.AsyncClient(
        base_url="https://discord.com/api/v10/", timeout=15, follow_redirects=False,
        headers={"Authorization": "Bot " + token}, transport=transport,
    ) as client:
        async def read(path, params=None):
            response = await client.get(path, params=params)
            if response.status_code == 401:
                raise SetupError("봇 토큰 인증에 실패했습니다.")
            if response.status_code == 429:
                raise SetupError("디스코드 조회 제한입니다. 잠시 후 다시 실행해주세요.")
            if response.status_code != 200:
                raise SetupError("디스코드 연결 또는 접근 권한을 확인하지 못했습니다.")
            return response.json()

        app = await read("oauth2/applications/@me")
        bot = await read("users/@me")
        if app.get("id") != APPLICATION_ID or bot.get("bot") is not True:
            raise SetupError("이번에 만든 주식비서 앱의 봇 토큰이 아닙니다.")
        guilds = await read("users/@me/guilds", {"limit": 200})
        if len(guilds) >= 200:
            raise SetupError("서버가 많아 자동 선택할 수 없습니다. 개별 설정이 필요합니다.")
        selected_guild = unique_named(guilds, "주식비서", chooser=chooser)
        guild_id = snowflake(selected_guild.get("id"))
        guild = await read(f"guilds/{guild_id}")
        owner_id = snowflake(guild.get("owner_id"))
        if (app.get("owner") or {}).get("id") != owner_id:
            raise SetupError("앱 소유자와 서버 소유자가 달라 사용자 확인이 필요합니다.")
        channels = await read(f"guilds/{guild_id}/channels")
        selected_channel = unique_named(channels, "한국주식브리핑", channel=True, chooser=chooser)
        channel_id = snowflake(selected_channel.get("id"))
        channel = await read(f"channels/{channel_id}")
        if channel.get("guild_id") != guild_id or channel.get("type") != 0:
            raise SetupError("대상 채널을 확인하지 못했습니다.")
        return {
            "schema_version": 1, "application_id": APPLICATION_ID,
            "bot_id": snowflake(bot.get("id")), "guild_id": guild_id,
            "channel_id": channel_id, "owner_user_id": owner_id,
            "guild_name": selected_guild["name"], "channel_name": selected_channel["name"],
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "status": "CONNECTION_CHECKED", "send_enabled": False,
            "schedule_enabled": False, "live_trading_enabled": False,
        }


def save_private_config(config, token, path=CONFIG_PATH):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.is_symlink():
        raise SetupError("설정 폴더를 확인해주세요.")
    os.chmod(path.parent, 0o700)
    fd, temporary = tempfile.mkstemp(prefix=".connection-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({**config, "bot_token": token}, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    if not re.fullmatch(r"[1-9][0-9]{16,19}", APPLICATION_ID):
        print("먼저 .env에 본인의 DISCORD_APPLICATION_ID를 설정해주세요.")
        return 1
    if not sys.stdin.isatty():
        print("파이의 터미널에서 직접 실행해주세요. 토큰은 명령어에 넣지 않습니다.")
        return 1
    try:
        print("주식비서 연결 확인 · 메시지 발송/예약/실거래 꺼짐")
        print("붙여넣은 토큰은 화면에 표시되지 않습니다. 붙여넣고 Enter를 누르세요.")
        token = getpass.getpass("디스코드 봇 토큰: ").strip()
        config = asyncio.run(verify_connection(token, chooser=choose_in_terminal))
        save_private_config(config, token)
    except SetupError as error:
        print(str(error))
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\n설정을 취소했습니다.")
        return 1
    except Exception:
        # Do not print requests, response bodies, or exceptions containing credentials.
        print("연결 또는 저장을 완료하지 못했습니다. 네트워크와 폴더 권한을 확인해주세요.")
        return 1
    print(f"연결 확인 완료: {display_name(config['guild_name'])} → {display_name(config['channel_name'])}")
    print("토큰은 파이 로컬에 저장했습니다. 발송·예약·실거래는 꺼져 있습니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
