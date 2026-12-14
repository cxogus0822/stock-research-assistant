"""Connect the existing owner's US channel without exposing credentials."""

import asyncio
from pathlib import Path

import httpx

from backend.app.discord_commands import load_connection, write_private_json

ROOT = Path(__file__).resolve().parents[1]


async def main():
    path = ROOT / 'data/discord/connection.json'
    config = load_connection(path)
    async with httpx.AsyncClient(base_url='https://discord.com/api/v10/', timeout=15, follow_redirects=False,
                                headers={'Authorization': 'Bot ' + config['bot_token']}) as http:
        response = await http.get(f"guilds/{config['guild_id']}/channels")
        response.raise_for_status()
        rows = [r for r in response.json() if r.get('type') == 0 and r.get('name') == '해외주식-브리핑']
        if len(rows) != 1 or rows[0]['id'] == config['channel_id']:
            raise ValueError('UNIQUE_US_CHANNEL_REQUIRED')
        if config.get('us_channel_id') and config['us_channel_id'] != rows[0]['id']:
            raise ValueError('US_CHANNEL_CHANGED')
        config.update(us_channel_id=rows[0]['id'], us_send_enabled=True,
                      us_schedule_enabled=config.get('us_schedule_enabled', False))
        write_private_json(path, config)
        load_connection(path)
        print('US_CHANNEL_CONNECTED · automatic schedule awaits successful trial')


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception as exc:
        print(f'US_CHANNEL_SETUP_FAILED ({type(exc).__name__})')
        raise SystemExit(1) from None
