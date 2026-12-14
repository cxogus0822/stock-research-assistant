"""Show safe analysis settings; --smoke explicitly makes one tiny model request."""

import argparse
import asyncio
import json

from backend.app.analysis_provider import SETTINGS
from backend.app.briefing_ai import analyze_json, object_schema


async def run(smoke=False):
    print(json.dumps({**SETTINGS.profile, "api_key_configured": bool(SETTINGS.api_key)}, ensure_ascii=False))
    if smoke:
        result = await analyze_json('연결 점검입니다. status 필드에 ok를 반환하세요. 분석·발송·주문하지 마세요.',
                                    object_schema({"status": {"type": "string", "enum": ["ok"]}}), timeout=90)
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="Make one real request (may incur API charges)")
    asyncio.run(run(parser.parse_args().smoke))
