import json
import stat

import httpx
import pytest

from scripts.setup_discord import (
    APPLICATION_ID,
    SetupError,
    choose_in_terminal,
    save_private_config,
    unique_named,
    verify_connection,
)

GUILD = "1554000000000000001"
CHANNEL = "1554000000000000002"
OWNER = "1554000000000000003"


def transport(*, wrong_app=False, duplicate=False, renamed=False):
    routes = {
        "/api/v10/oauth2/applications/@me": {
            "id": "other" if wrong_app else APPLICATION_ID, "owner": {"id": OWNER}},
        "/api/v10/users/@me": {"id": APPLICATION_ID, "bot": True},
        "/api/v10/users/@me/guilds": [{"id": GUILD, "name": "주식 비서" if renamed else "주식비서"}],
        f"/api/v10/guilds/{GUILD}": {"owner_id": OWNER},
        f"/api/v10/guilds/{GUILD}/channels": [
            {"id": CHANNEL, "name": "한국주식-브리핑" if renamed else "한국주식브리핑", "type": 0}]
            * (2 if duplicate else 1),
        f"/api/v10/channels/{CHANNEL}": {"guild_id": GUILD, "type": 0},
    }

    def respond(request):
        assert request.method == "GET"
        assert request.url.host == "discord.com"
        assert request.headers["Authorization"] == "Bot test-only-token"
        assert "test-only-token" not in str(request.url)
        return httpx.Response(200, json=routes[request.url.path])

    return httpx.MockTransport(respond)


async def test_connection_checks_only_read_and_leave_actions_disabled():
    config = await verify_connection("test-only-token", transport=transport())
    assert config["channel_id"] == CHANNEL
    assert config["owner_user_id"] == OWNER
    assert "bot_token" not in config
    assert all(config[key] is False for key in [
        "send_enabled", "schedule_enabled", "live_trading_enabled"])


@pytest.mark.parametrize("kwargs", [{"wrong_app": True}, {"duplicate": True}])
async def test_wrong_app_or_ambiguous_destination_rejected(kwargs):
    with pytest.raises(SetupError) as error:
        await verify_connection("test-only-token", transport=transport(**kwargs))
    assert "test-only-token" not in str(error.value)


def test_secret_file_is_private_and_replacement_keeps_private_mode(tmp_path):
    path = tmp_path / "discord/connection.json"
    save_private_config({"send_enabled": False}, "first-test-token", path)
    path.chmod(0o644)
    save_private_config({"send_enabled": False}, "second-test-token", path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert json.loads(path.read_text())["bot_token"] == "second-test-token"
    assert list(path.parent.iterdir()) == [path]


async def test_named_differently_can_be_selected_and_actual_names_saved():
    selected = []

    def choose(label, rows):
        selected.append(label)
        return rows[0]["id"]

    config = await verify_connection("test-only-token", transport=transport(renamed=True), chooser=choose)
    assert selected == ["서버", "텍스트 채널"]
    assert config["guild_name"] == "주식 비서"
    assert config["channel_name"] == "한국주식-브리핑"
    assert config["channel_id"] == CHANNEL


def test_duplicate_names_select_by_id_and_exclude_voice_channels():
    rows = [{"id": CHANNEL, "name": "브리핑", "type": 0},
            {"id": "1554000000000000004", "name": "브리핑", "type": 0},
            {"id": "1554000000000000005", "name": "음성", "type": 2}]

    def choose(label, options):
        assert len(options) == 2
        return options[1]["id"]

    assert unique_named(rows, "브리핑", channel=True, chooser=choose) == rows[1]
    with pytest.raises(SetupError):
        unique_named(rows, "브리핑", channel=True, chooser=lambda *_: rows[2]["id"])


def test_terminal_retries_invalid_number_and_hides_control_characters(monkeypatch, capsys):
    answers = iter(["bad", "0", "2", "1"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert choose_in_terminal("서버", [{"id": GUILD, "name": "주식\n\x1b비서"}]) == GUILD
    output = capsys.readouterr().out
    assert output.count("목록의 번호를 입력해주세요.") == 3
    assert "\x1b" not in output


@pytest.mark.parametrize("channel,fragment", [(False, "봇이 참여한 서버"), (True, "텍스트 채널")])
def test_empty_lists_identify_which_step_failed(channel, fragment):
    with pytest.raises(SetupError, match=fragment):
        unique_named([], "브리핑", channel=channel)
