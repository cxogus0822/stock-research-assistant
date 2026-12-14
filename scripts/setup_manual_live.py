"""Verify the configured account read-only, then enable only human-confirmed limit buys."""

import argparse
import asyncio
import logging
from datetime import datetime
from pathlib import Path

from backend.app.config import Settings
from backend.app.discord_commands import load_connection, write_private_json
from backend.app.korean_manual_broker import ManualBroker, account_fingerprint
from backend.app.korean_manual_orders import persist
from backend.app.korean_research import KST

ROOT=Path(__file__).resolve().parents[1]


async def setup(*, enable=False):
    directory=ROOT/'data/discord'
    load_connection(directory/'connection.json')
    settings=Settings()
    controls={'mode':'HUMAN_CONFIRMED_LIMIT_BUY','enabled':False,
              'account_fingerprint':account_fingerprint(settings),
              'max_order_krw':1_000_000,'max_daily_krw':2_000_000}
    async with ManualBroker(controls,settings=settings) as broker:
        accounts=await broker.client.accounts()
        if not any(str(a.get('accountSeq'))==settings.toss_account_seq for a in accounts):
            raise ValueError('CONFIGURED_ACCOUNT_NOT_AVAILABLE')
        # No submit/cancel calls; permissions to actually trade cannot be proven with GET.
        await broker.client.get('buying-power',{'currency':'KRW'},account=True)
        await broker.client.get('commissions',account=True)
        await broker.client.get('orders',{'status':'OPEN'},account=True)
    controls['account_checked_at']=datetime.now(KST).isoformat()
    write_private_json(ROOT/'data/connection-checks/manual-live-readiness.json',{
        'checked_at':controls['account_checked_at'],'status':'READ_ONLY_ACCOUNT_CHECKED',
        'order_permission':'NOT_PROVEN_BY_READ_ONLY_CHECK','actual_order_tested':False,
        'max_order_krw':controls['max_order_krw'],'max_daily_krw':controls['max_daily_krw']})
    if enable:
        controls['enabled']=True
        persist(directory/'manual-live.json',controls)
    print('MANUAL_CONFIRMATION_ENABLED' if enable else 'READ_ONLY_CHECK_PASSED')
    print('1회 100만원 · 하루 200만원 · 수량 1~20주 · 지정가 필수 · 최종 사용자 확인 필수')
    print('실제 주문 테스트 0건. 전략 엔진의 자동매매 차단 유지.')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enable',action='store_true')
    args=parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(setup(enable=args.enable))
    except Exception:
        print('MANUAL_SETUP_FAILED: 계좌·인증·중복 조회 상태를 확인해주세요.')
        return 1
    return 0


if __name__=='__main__':
    raise SystemExit(main())
