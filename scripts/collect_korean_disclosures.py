"""Manual Open DART collection across both Korean markets, no scheduled work."""

import argparse
import asyncio
import logging
from datetime import datetime
from pathlib import Path

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_disclosures import KST, DartClient, join_universe


async def collect(universe, decision_at):
    path = Path(__file__).resolve().parents[1] / "data/opendart/credentials.json"
    if not path.exists():
        raise ValueError("DART_KEY_REQUIRED")
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("PRIVATE_DART_KEY_REQUIRED")
    client = DartClient(read_json(path, 2000)["api_key"])
    try:
        return join_universe(await client.disclosures(decision_at=decision_at), universe)
    finally:
        await client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--universe", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(collect(read_json(args.universe), datetime.now(KST)))
        write_private_json(args.output, result)
        print(f"공시 {len(result['leads'])}건 / 종목 {len(result['covered_codes'])}개 · 원문 분석 전")
    except Exception:
        print("공시 수집을 완료하지 못했습니다. Open DART 인증키·조회 한도·연결을 확인해주세요.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
