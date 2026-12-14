"""Install the tested morning pipeline into this user's systemd manager."""

import subprocess
from pathlib import Path

from backend.app.discord_commands import load_connection, read_json, write_private_json
from backend.app.morning_briefing import now_kst

ROOT = Path(__file__).resolve().parents[1]
UNITS = tuple(f"stock-assistant-morning-{job}.{kind}" for job in ("prepare", "send") for kind in ("service", "timer")) + (
    "stock-assistant-news.service", "stock-assistant-news.timer",
    "stock-assistant-news-cleanup.service", "stock-assistant-news-cleanup.timer")


def main():
    directory = ROOT / "data/briefings/morning" / now_kst().date().isoformat()
    artifact = read_json(directory / "test-ready.json", 30_000_000)
    receipt = read_json(directory / f"delivery-{now_kst().date().isoformat()}-test.json")
    if artifact.get("status") != "READY" or receipt.get("status") != "SENT":
        raise ValueError("SUCCESSFUL_ANALYSIS_AND_TEST_DELIVERY_REQUIRED")
    target = Path.home() / ".config/systemd/user"
    target.mkdir(parents=True, exist_ok=True)
    for unit in UNITS:
        source = ROOT / "deploy/systemd" / unit
        destination = target / unit
        if destination.is_symlink():
            raise ValueError("UNIT_SYMLINK_NOT_ALLOWED")
        destination.write_bytes(source.read_bytes())
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    config_path = ROOT / "data/discord/connection.json"
    config = load_connection(config_path)
    config.update(send_enabled=True, schedule_enabled=True, live_trading_enabled=False)
    write_private_json(config_path, config)
    subprocess.run(["systemctl", "--user", "enable", "--now", *[u for u in UNITS if u.endswith(".timer")]], check=True)
    subprocess.run(["systemctl", "--user", "restart", "stock-assistant-discord.service"], check=True)
    print("MORNING_SCHEDULE_ENABLED · trading remains disabled")


if __name__ == "__main__":
    main()
