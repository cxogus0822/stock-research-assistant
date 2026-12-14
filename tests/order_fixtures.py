from datetime import datetime
from unittest.mock import AsyncMock
from backend.app.discord_commands import APPLICATION_ID
from backend.app.korean_research import KST

NOW = datetime(2026, 9, 29, 10, 0, tzinfo=KST)


def snapshot():
    return {'stock': {'symbol': '005930', 'name': '삼성전자', 'market': 'KOSPI', 'currency': 'KRW',
                     'status': 'ACTIVE', 'securityType': 'STOCK', 'isCommonShare': True,
                     'koreanMarketDetail': {'liquidationTrading': False, 'krxTradingSuspended': False, 'nxtSupported': False}},
            'calendar': {'today': {'date': '2026-09-29', 'integrated': {'regularMarket': {
                'startTime': '2026-09-29T09:00:00+09:00', 'endTime': '2026-09-29T15:30:00+09:00',
                'singlePriceAuctionStartTime': '2026-09-29T15:20:00+09:00'}}}},
            'warnings': [], 'commissions': [{'marketCountry': 'KR', 'commissionRate': '0.00015'}],
            'limits': {'currency': 'KRW', 'timestamp': NOW.isoformat(), 'lowerLimitPrice': '7000', 'upperLimitPrice': '13000'},
            'cash': {'currency': 'KRW', 'cashBuyingPower': '1000000'}, 'cash_at': NOW.isoformat(),
            'prices': [{'symbol': '005930', 'currency': 'KRW', 'lastPrice': '10000', 'timestamp': NOW.isoformat()}],
            'book': {'currency': 'KRW', 'timestamp': NOW.isoformat(), 'asks': [{'price': '10000', 'volume': '1'}],
                     'bids': [{'price': '9990', 'volume': '50'}]}}


def setup_order_context(tmp_path):
    config = {'application_id': APPLICATION_ID, 'bot_id': APPLICATION_ID, 'guild_id': '1554000000000000001',
              'channel_id': '1554000000000000002', 'owner_user_id': '1554000000000000003', 'bot_token': 'test-only',
              'status': 'CONNECTION_CHECKED', 'send_enabled': True, 'schedule_enabled': True, 'live_trading_enabled': False}
    context = {'application_id': APPLICATION_ID, 'guild_id': config['guild_id'], 'channel_id': config['channel_id'],
               'user_id': config['owner_user_id'], 'interaction_id': '1554000000000000004'}
    provider = AsyncMock(return_value=snapshot())
    return config, context, provider, None

