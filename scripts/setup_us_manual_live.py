"""Read-only US account checks, then enable explicitly confirmed limit orders."""

import argparse
import asyncio
import logging
from datetime import datetime
from pathlib import Path

from backend.app.config import Settings
from backend.app.discord_commands import load_connection, write_private_json
from backend.app.korean_manual_broker import account_fingerprint
from backend.app.korean_manual_orders import persist
from backend.app.korean_order_preview import money
from backend.app.korean_research import KST
from backend.app.us_manual_orders import USManualBroker, preview

ROOT = Path(__file__).resolve().parents[1]


async def setup(*, enable=False):
    directory = ROOT / 'data/discord'
    config = load_connection(directory / 'connection.json')
    if not config.get('us_channel_id'):
        raise ValueError('US_CHANNEL_REQUIRED')
    settings = Settings()
    controls = dict(mode='HUMAN_CONFIRMED_US_LIMIT_BUY', enabled=False,
                    account_fingerprint=account_fingerprint(settings), max_order_usd=500, max_daily_usd=1000)
    async with USManualBroker(controls, settings=settings) as broker:
        accounts = await broker.client.accounts()
        if not any(str(a.get('accountSeq')) == settings.toss_account_seq for a in accounts):
            raise ValueError('CONFIGURED_ACCOUNT_NOT_AVAILABLE')
        # GET requests only. This cannot prove permission to place an actual order.
        snapshot = await broker.snapshot('AAPL')
        money(snapshot['cash']['cashBuyingPower'], zero=True)
        result = preview(snapshot, 'AAPL', 1, '1', now=datetime.now(KST))
        await broker.client.get('orders', {'status': 'OPEN', 'symbol': 'AAPL'}, account=True)
    controls['account_checked_at'] = datetime.now(KST).isoformat()
    write_private_json(ROOT / 'data/connection-checks/us-manual-live-readiness.json', {
        'checked_at': controls['account_checked_at'], 'status': 'READ_ONLY_ACCOUNT_CHECKED',
        'order_permission': 'NOT_PROVEN_BY_READ_ONLY_CHECK', 'actual_order_tested': False,
        'snapshot_schema_checked': True, 'snapshot_blockers': result['blockers'],
        'max_order_usd': 500, 'max_daily_usd': 1000})
    if enable:
        controls['enabled'] = True
        persist(directory / 'us-orders/manual-live.json', controls)
    print('US_MANUAL_CONFIRMATION_ENABLED' if enable else 'US_READ_ONLY_CHECK_PASSED')
    print('1회 $500 · 한국 날짜 하루 $1,000 · 1~20주 · 미국 정규장 지정가 · 최종 사용자 확인 필수')
    print('실제 주문 테스트 0건 · 자동 환전 없음')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enable', action='store_true')
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(setup(enable=args.enable))
    except Exception:
        print('US_MANUAL_SETUP_FAILED: 계좌·인증·중복 조회 상태를 확인해주세요.')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
