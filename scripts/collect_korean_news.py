"""Archive public news on every calendar day, without AI, Discord or broker calls."""

import asyncio
import fcntl
import logging
from datetime import datetime, timedelta
from pathlib import Path

from backend.app.discord_commands import write_private_json
from backend.app.korean_news import collect_news
from backend.app.korean_research import KST

ROOT = Path(__file__).resolve().parents[1]


async def run():
    now = datetime.now(KST)
    # Scan up to 14 days; the shared collector respects the weekly retention boundary.
    window = {"start_date": (now - timedelta(days=14)).date().isoformat(),
              "information_cutoff": now.isoformat()}
    archive = ROOT / "data/briefings/news"
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (archive / "collector.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = await collect_news(ROOT, window)
        write_private_json(archive / "scheduled-collection.json", {k: v for k, v in result.items() if k != "articles"})
        print(f"NEWS_ARCHIVED originals={len(result['articles'])} "
              f"source_failures={sum(s['status'] != 'FETCHED' for s in result['sources'])}")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run())
    except Exception as exc:
        print(f"NEWS_COLLECTION_FAILED ({type(exc).__name__})")
        raise SystemExit(1) from None
