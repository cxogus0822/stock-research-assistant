import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.app.discord_commands import (
    APPLICATION_ID,
    KST,
    CommandService,
    load_connection,
    write_private_json,
)
from scripts.discord_bot import BriefingClient

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=KST)


@pytest.fixture
def setup(tmp_path):
    config = {"application_id": APPLICATION_ID, "bot_id": APPLICATION_ID,
              "guild_id": "1554000000000000001", "channel_id": "1554000000000000002",
              "owner_user_id": "1554000000000000003", "bot_token": "test-only-token",
              "status": "CONNECTION_CHECKED", "send_enabled": False,
              "schedule_enabled": False, "live_trading_enabled": False}
    context = {"application_id": APPLICATION_ID, "guild_id": config["guild_id"],
               "channel_id": config["channel_id"], "user_id": config["owner_user_id"],
               "interaction_id": "1554000000000000004"}
    write_private_json(tmp_path / "connection.json", config)
    return config, context, CommandService(config, tmp_path)


@pytest.mark.parametrize("field", ["application_id", "guild_id", "channel_id", "user_id"])
def test_unauthorized_context_cannot_read_or_record_requests(setup, tmp_path, field):
    _, context, service = setup
    context[field] = "1554000000000000009"
    result = service.handle("매수검토", context, code="005930", quantity=2, now=NOW)
    assert result["status"] == "DENIED"
    assert not (tmp_path / "requests").exists()
    assert not (tmp_path / "last-command.json").exists()


@pytest.mark.parametrize("flag", ["live_trading_enabled"])
def test_active_actions_refuse_startup(setup, tmp_path, flag):
    config, _, _ = setup
    config[flag] = True
    write_private_json(tmp_path / "connection.json", config)
    with pytest.raises(ValueError, match="DISABLED_ACTIONS_REQUIRED"):
        load_connection(tmp_path / "connection.json")


def test_briefing_schedule_allowed_without_enabling_trading(setup, tmp_path):
    config, context, _ = setup
    config.update(send_enabled=True, schedule_enabled=True)
    write_private_json(tmp_path / "connection.json", config)
    loaded = load_connection(tmp_path / "connection.json")
    service = CommandService(loaded, tmp_path)
    assert "08:30" in service.handle("상태", context, now=NOW)["content"]
    assert loaded["live_trading_enabled"] is False
    config["send_enabled"] = False
    write_private_json(tmp_path / "connection.json", config)
    with pytest.raises(ValueError, match="SCHEDULE_REQUIRES_DELIVERY"):
        load_connection(tmp_path / "connection.json")


def test_private_file_required(setup, tmp_path):
    path = tmp_path / "connection.json"
    path.chmod(0o644)
    with pytest.raises(ValueError, match="PRIVATE_CONNECTION_FILE_REQUIRED"):
        load_connection(path)


def test_old_audit_only_review_path_is_removed(setup, tmp_path):
    _, context, service = setup
    assert service.handle("매수검토",context,code="005930",quantity=1,now=NOW)['status']=='UNKNOWN_COMMAND'
    assert not (tmp_path/'requests').exists()


def report():
    return {"as_of": "2026-09-29", "overall_status": "평가 보류", "available_by_decision_at": False,
            "pre_move_candidates": [], "instruments": [{"rating": None, "technical_status": "계산 완료"}]}


def test_briefing_does_not_promote_post_cutoff_data_or_stored_message(setup, tmp_path):
    _, context, service = setup
    data = report()
    data["message_draft"] = {"content": "BUY NOW @everyone"}
    write_private_json(tmp_path / "briefing.json", data)
    text = service.handle("브리핑", context, now=NOW)["content"]
    assert "BUY NOW" not in text and "@everyone" not in text
    assert "08:30 이후" in text and "평가 보류" in text


@pytest.mark.parametrize("change", [{"as_of": "2026-09-28"}, {"pre_move_candidates": [{"rating": 5}]},
                                    {"instruments": [{"rating": 5}]}])
def test_stale_or_unverified_ratings_are_not_shown(setup, tmp_path, change):
    _, context, service = setup
    write_private_json(tmp_path / "briefing.json", {**report(), **change})
    text = service.handle("브리핑", context, now=NOW)["content"]
    assert "분석 미완료" not in text  # The normal report renderer was not used.
    assert "추천" in text


def interaction(context):
    response = SimpleNamespace(send_message=AsyncMock(), is_done=lambda: False)
    return SimpleNamespace(application_id=int(context["application_id"]),
                           guild_id=int(context["guild_id"]), channel_id=int(context["channel_id"]),
                           user=SimpleNamespace(id=int(context["user_id"])),
                           id=int(context["interaction_id"]), response=response,
                           followup=SimpleNamespace(send=AsyncMock()))


async def test_sdk_response_is_ephemeral_and_mentions_are_disabled(setup, tmp_path):
    config, context, _ = setup
    async with BriefingClient(config, directory=tmp_path) as client:
        message = interaction(context)
        await client.respond(message, "상태")
        kwargs = message.response.send_message.call_args.kwargs
        assert kwargs["ephemeral"] is True
        assert kwargs["allowed_mentions"].to_dict() == {"parse": []}
        assert json.loads((tmp_path / "last-command.json").read_text())["response_delivery"] == "ACCEPTED"
        commands = client.tree.get_commands(guild=client.target_guild)
        assert {c.name for c in commands} == {"상태", "브리핑", "매수검토", "실주문확인", "주문조회", "실주문취소", "실주문중지", "실주문연결"}
        assert not client.intents.message_content and not client.intents.members


async def test_config_change_stops_command_processing(setup, tmp_path):
    config, context, _ = setup
    async with BriefingClient(config, directory=tmp_path) as client:
        write_private_json(tmp_path / "connection.json", {**config, "live_trading_enabled": True})
        message = interaction(context)
        await client.respond(message, "매수검토", code="005930", quantity=1)
        assert "결과를 확인하지 못했습니다" in message.response.send_message.call_args.args[0]
        assert not (tmp_path / "requests").exists()


async def test_long_briefing_followups_stay_private_and_keep_all_pages(setup, tmp_path, monkeypatch):
    config, context, _ = setup
    content = "\n\n".join(f"### 종목 {i}\n" + "근거 " * 250 for i in range(5))
    async with BriefingClient(config, directory=tmp_path) as client:
        monkeypatch.setattr(client.service, "briefing_text", lambda now, code=None: content)
        message = interaction(context)
        await client.respond(message, "브리핑")
        calls = [message.response.send_message.call_args, *message.followup.send.call_args_list]
        assert len(calls) == 3
        for index, call in enumerate(calls, 1):
            assert len(call.args[0]) <= 2000 and f"{index}/3 페이지" in call.args[0]
            assert call.kwargs["ephemeral"] is True and call.kwargs["suppress_embeds"] is True
            assert call.kwargs["allowed_mentions"].to_dict() == {"parse": []}
        assert "종목 4" in calls[-1].args[0]
        assert json.loads((tmp_path / "last-command.json").read_text())["response_delivery"] == "ACCEPTED"
