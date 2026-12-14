"""Shared GET-only freshness checks for KRW and USD order previews."""

from datetime import datetime

from backend.app.korean_research import KST, instant


async def read_fresh_quotes(client, code, *, currency='USD', clock=lambda: datetime.now(KST)):
    """Bounded GET-only refresh. Re-query stale timestamps, never invent fresh ones."""
    for attempt in (1, 2):
        cash = await client.get('buying-power', {'currency': currency}, account=True)
        cash_at = clock().isoformat()
        prices = await client.get('prices', {'symbols': code})
        book = await client.get('orderbook', {'symbol': code})
        checked_at = clock()
        if len(prices) != 1 or prices[0].get('symbol') != code:
            raise ValueError('QUOTE_MISMATCH')
        result = dict(cash=cash, cash_at=cash_at, prices=prices, book=book,
                      quote_reads=attempt, quote_requested_at=checked_at.isoformat())
        if all(0 <= (checked_at - instant(at)).total_seconds() <= 30
               for at in (prices[0]['timestamp'], book['timestamp'], cash_at)):
            return result
    return result


