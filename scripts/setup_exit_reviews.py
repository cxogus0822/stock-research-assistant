"""Check the configured Toss account; optionally enable owner-click sell reviews.

This command only performs GET requests. It never creates or cancels an order.
"""

import argparse
import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.app.broker_process import broker_process_scope
from backend.app.broker_runtime import broker_session
from backend.app.config import Settings
from backend.app.discord_commands import load_connection
from backend.app.exit_reviews import load_controls
from backend.app.korean_manual_broker import account_fingerprint
from backend.app.korean_manual_orders import persist

ROOT = Path(__file__).resolve().parents[1]


async def run(*, enable=False, allow_ai_data=False, shared_broker_root=None):
    os.chdir(ROOT)
    os.umask(0o077)
    settings = Settings()
    if not settings.dry_run or settings.data_source != "toss" or not settings.toss_account_seq:
        raise ValueError("READ_ONLY_TOSS_CONFIGURATION_REQUIRED")
    directory = ROOT / "data/discord"
    connection = load_connection(directory / "connection.json")
    if not connection.get("owner_user_id"):
        raise ValueError("OWNER_NOT_CONFIGURED")
    async with broker_process_scope(shared_broker_root=shared_broker_root, config=settings) as runtime:
        async with broker_session(settings, runtime=runtime, priority="foreground") as client:
            accounts = await client.accounts()
            if not isinstance(accounts, list) or not any(str(a.get("accountSeq")) == settings.toss_account_seq
                                                          for a in accounts if isinstance(a, dict)):
                raise ValueError("CONFIGURED_ACCOUNT_NOT_FOUND")
            holdings = await client.holdings()
            if not isinstance(holdings, dict) or not isinstance(holdings.get("items"), list):
                raise ValueError("HOLDINGS_SCHEMA_INVALID")
    path = directory / "exit-live.json"
    if enable:
        if allow_ai_data is not True:
            raise ValueError("AI_DATA_SHARING_APPROVAL_REQUIRED")
        if path.exists():
            controls = load_controls(directory)
            if controls["account_fingerprint"] != account_fingerprint(settings):
                raise ValueError("EXIT_ACCOUNT_CHANGED")
            controls["enabled"] = True
            controls["ai_data_sharing_enabled"] = True
        else:
            controls = {"mode": "OWNER_CLICK_LIMIT_SELL", "enabled": True,
                        "account_fingerprint": account_fingerprint(settings),
                        "ai_data_sharing_enabled": True}
        persist(path, controls)
    print(json.dumps({"checked_at_kst": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(timespec="seconds"),
                      "account_count": len(accounts), "configured_account_found": True,
                      "holdings_count": len(holdings["items"]), "sell_review_enabled": bool(enable)},
                     ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enable", action="store_true")
    parser.add_argument("--allow-ai-data", action="store_true",
                        help="User-approved Codex analysis of holdings, cost basis, and prices")
    parser.add_argument("--shared-broker-root", type=Path)
    args = parser.parse_args()
    asyncio.run(run(enable=args.enable, allow_ai_data=args.allow_ai_data,
                    shared_broker_root=args.shared_broker_root))


if __name__ == "__main__":
    main()
