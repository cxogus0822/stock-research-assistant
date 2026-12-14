"""Sell reviews use the configured server channel without a DM fallback."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from backend.app.discord_commands import load_connection, write_private_json
from scripts.discord_bot import BriefingClient
from tests.test_discord_choices import files


@pytest.mark.asyncio
async def test_exit_review_sent_to_configured_server_channel(tmp_path):
    config, _, _, _, _ = files(tmp_path)
    config["exit_channel_id"] = "1554000000000000999"
    directory = tmp_path / "discord"
    write_private_json(directory / "exit-live.json", {
        "mode": "OWNER_CLICK_LIMIT_SELL", "enabled": True,
        "ai_data_sharing_enabled": True, "account_fingerprint": "a" * 64,
    })
    row = {"id": "b" * 16, "name": "시험 종목", "symbol": "439260", "currency": "KRW",
           "quantity": 1, "limit": "35000", "reason": "시험", "basis": "시험 근거",
           "basis_date": "2026-11-23",
           "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()}
    async with BriefingClient(config, directory=directory) as client:
        client.exit_reviews.pending = MagicMock(return_value=[row])
        client.exit_reviews.mark_sending = MagicMock(return_value=True)
        client.exit_reviews.mark_sent = MagicMock()
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = int(config["exit_channel_id"])
        channel.guild.id = int(config["guild_id"])
        channel.send = AsyncMock(return_value=SimpleNamespace(id=123))
        client.fetch_channel = AsyncMock(return_value=channel)
        client.fetch_user = AsyncMock()
        await client.send_exit_reviews()
        client.fetch_channel.assert_awaited_once_with(int(config["exit_channel_id"]))
        client.fetch_user.assert_not_awaited()
        channel.send.assert_awaited_once()
        client.exit_reviews.mark_sent.assert_called_once_with(row["id"], 123, channel.id)


@pytest.mark.asyncio
async def test_missing_exit_channel_never_sends_dm(tmp_path):
    config, _, _, _, _ = files(tmp_path)
    directory = tmp_path / "discord"
    write_private_json(directory / "exit-live.json", {
        "mode": "OWNER_CLICK_LIMIT_SELL", "enabled": True,
        "ai_data_sharing_enabled": True, "account_fingerprint": "a" * 64,
    })
    async with BriefingClient(config, directory=directory) as client:
        client.exit_reviews.pending = MagicMock(return_value=[{"id": "b" * 16}])
        client.fetch_user = AsyncMock()
        with pytest.raises(ValueError, match="EXIT_CHANNEL_NOT_CONFIGURED"):
            await client.send_exit_reviews()
        client.fetch_user.assert_not_awaited()


def test_exit_channel_must_differ_from_briefing_channels(tmp_path):
    config, _, _, _, _ = files(tmp_path)
    config["exit_channel_id"] = config["channel_id"]
    path = tmp_path / "connection.json"
    write_private_json(path, config)
    with pytest.raises(ValueError, match="INVALID_EXIT_CHANNEL"):
        load_connection(path)
