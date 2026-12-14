"""Revise the existing owner-requested trial preview, preserving its receipt history."""

import asyncio
from datetime import datetime
from pathlib import Path

import httpx

from backend.app.discord_commands import load_connection, read_json, write_private_json
from backend.app.korean_research import KST
from backend.app.morning_delivery import post_pages
from backend.app.us_briefing import session_schedule
from backend.app.us_delivery import validate_us_artifact

ROOT = Path(__file__).resolve().parents[1]


async def main():
    now = datetime.now(KST)
    schedule = session_schedule(now)
    directory = ROOT / 'data/briefings/us' / schedule['date']
    config = load_connection(ROOT / 'data/discord/connection.json')
    if not config.get('us_send_enabled'):
        raise ValueError('US_DELIVERY_DISABLED')
    artifact = read_json(directory / 'test-ready.json')
    pages = validate_us_artifact(artifact, now, schedule, testing=True)
    previous = read_json(directory / f"delivery-us-{schedule['date']}-test.json")
    if previous.get('status') != 'SENT':
        raise ValueError('US_PREVIOUS_TRIAL_REQUIRED')
    old = previous['pages']
    key = 'us-expanded-preview-' + schedule['date'] + '-' + artifact['content_sha256'][:12]
    record_path = directory / (key + '.json')
    record = read_json(record_path) if record_path.exists() else {'status': 'EDITING', 'edits': [], 'key': key}
    if record.get('status') == 'SENT':
        print('US_PREVIEW_ALREADY_UPDATED')
        return
    write_private_json(record_path, record)
    async with httpx.AsyncClient(base_url='https://discord.com/api/v10/', timeout=20, follow_redirects=False,
                                headers={'Authorization': 'Bot ' + config['bot_token']}) as http:
        channel = await http.get(f"channels/{config['us_channel_id']}")
        channel.raise_for_status()
        if channel.json().get('guild_id') != config['guild_id'] or channel.json().get('type') != 0:
            raise ValueError('US_PREVIEW_CHANNEL_MISMATCH')
        for i, page in enumerate(old):
            path = f"channels/{config['us_channel_id']}/messages/{page['message_id']}"
            prior = await http.get(path)
            prior.raise_for_status()
            if prior.json().get('author', {}).get('id') != config['bot_id']:
                raise ValueError('US_PREVIEW_NOT_OWN_MESSAGE')
            content = (pages[i] + f'\n\n-# {i+1}/{len(pages)} 페이지 · 분석 보강 미리보기'
                       if i < len(pages) else '이전 시험 내용은 앞의 새 브리핑으로 갱신했습니다.')
            response = await http.patch(path, json={'content': content, 'allowed_mentions': {'parse': []}, 'flags': 4})
            response.raise_for_status()
            if response.json().get('id') != page['message_id']:
                raise ValueError('US_PREVIEW_EDIT_NOT_VERIFIED')
            record['edits'].append({'message_id': page['message_id'], 'status': 'ACCEPTED'})
            write_private_json(record_path, record)
        remaining = [p + f'\n\n-# {i+1}/{len(pages)} 페이지 · 분석 보강 미리보기'
                     for i, p in enumerate(pages) if i >= len(old)]
        for extra_index, content in enumerate(remaining, len(old)):
            # One page per durable ledger preserves the global page labels.
            extra_key = f'{key}-page-{extra_index+1}'
            status = await post_pages(http, {**config, 'channel_id': config['us_channel_id'], 'send_enabled': True},
                                      [content], directory / (extra_key + '.json'), key=extra_key)
            if status != 'SENT':
                raise ValueError('US_PREVIEW_EXTRA_DELIVERY_NOT_CONFIRMED')
        record.update(status='SENT', finished_at=datetime.now(KST).isoformat(), page_count=len(pages),
                      content_sha256=artifact['content_sha256'])
        write_private_json(record_path, record)
    print(f'US_PREVIEW_UPDATED {len(pages)} pages')


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception as exc:
        print(f'US_PREVIEW_UPDATE_FAILED ({type(exc).__name__})')
        raise SystemExit(1) from None
