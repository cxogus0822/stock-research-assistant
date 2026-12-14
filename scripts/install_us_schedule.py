"""Install US timers after a successful analysis and explicitly sent trial."""

import subprocess
from datetime import datetime
from pathlib import Path

from backend.app.discord_commands import load_connection, read_json, write_private_json
from backend.app.korean_research import KST
from backend.app.us_briefing import session_schedule
from backend.app.us_delivery import validate_us_artifact

ROOT = Path(__file__).resolve().parents[1]
UNITS = ('stock-assistant-us.service', 'stock-assistant-us.timer',
         'stock-assistant-us-news.service', 'stock-assistant-us-news.timer')


def main():
    now = datetime.now(KST)
    schedule = session_schedule(now)
    directory = ROOT / 'data/briefings/us' / schedule['date']
    validate_us_artifact(read_json(directory / 'test-ready.json'), now, schedule, testing=True)
    receipt = read_json(directory / f"delivery-us-{schedule['date']}-test.json")
    if receipt.get('status') != 'SENT':
        raise ValueError('US_SUCCESSFUL_TEST_DELIVERY_REQUIRED')
    path = ROOT / 'data/discord/connection.json'
    config = load_connection(path)
    if not config.get('us_channel_id'):
        raise ValueError('US_CHANNEL_REQUIRED')
    target = Path.home() / '.config/systemd/user'
    target.mkdir(parents=True, exist_ok=True)
    for name in UNITS:
        destination = target / name
        if destination.is_symlink():
            raise ValueError('US_UNIT_SYMLINK_NOT_ALLOWED')
        destination.write_bytes((ROOT / 'deploy/systemd' / name).read_bytes())
    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
    config.update(us_send_enabled=True, us_schedule_enabled=True)
    write_private_json(path, config)
    subprocess.run(['systemctl', '--user', 'enable', '--now',
                    'stock-assistant-us.timer', 'stock-assistant-us-news.timer'], check=True)
    subprocess.run(['systemctl', '--user', 'restart', 'stock-assistant-discord.service'], check=True)
    print('US_SCHEDULE_ENABLED')


if __name__ == '__main__':
    main()
