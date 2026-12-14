"""Manually fetch original documents referenced by the current research report."""

import asyncio
import logging
from pathlib import Path

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_disclosures import DartClient

ROOT = Path(__file__).resolve().parents[1]


async def collect():
    keyfile = ROOT / "data/opendart/credentials.json"
    if keyfile.is_symlink() or keyfile.stat().st_mode & 0o077:
        raise ValueError("PRIVATE_KEY_REQUIRED")
    report = read_json(ROOT / "data/discord/briefing.json")
    receipts = sorted({e["rcept_no"] for s in report["research_input"]["stocks"]
                       for e in s["events"] if e.get("rcept_no")})
    client = DartClient(read_json(keyfile, 2000)["api_key"])
    try:
        for receipt in receipts:
            result = await client.document(receipt)
            write_private_json(ROOT / "data/briefings/research/disclosure-originals" / f"{receipt}.json", result)
            print(f"공시 {receipt} · 본문 {len(result['documents'])}개 수집", flush=True)
    finally:
        await client.close()


def main():
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(collect())
    except Exception:
        print("공시 원문 수집 실패: 인증키·원문 제공 여부·연결을 확인해주세요.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
