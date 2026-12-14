"""Read-only connectivity check; prints no credentials, balances or account IDs."""
import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from backend.app.briefing import broker_inputs
from backend.app.config import Settings


async def main():
    root = Path(__file__).resolve().parents[1]
    os.chdir(root)
    os.umask(0o077)
    config = Settings()
    if not config.dry_run or config.data_source != 'toss':
        raise SystemExit('READ_ONLY_TOSS_CONFIGURATION_REQUIRED')
    result = await broker_inputs(config, datetime.now(timezone.utc), ('SOXL', 'TQQQ'))
    stamp = datetime.now(timezone.utc)
    summary = {
        'checked_at': stamp.isoformat(),
        'mode': result['mode'],
        'account_status': result['account_status'],
        'holdings_count': len(result['holdings']) if result['holdings'] is not None else None,
        'prices': [{'symbol': p['symbol'], 'price_present': p['price'] is not None,
                    'quote_at': p['quote_at'], 'status': p['status']} for p in result['prices']],
        'buying_power': [{'currency': p['currency'], 'value_present': p['cash_buying_power'] is not None}
                         for p in result['buying_power']],
        'errors': result['errors'], 'dry_run': config.dry_run,
        'orders_submitted': 0,
    }
    summary['success'] = (
        summary['mode'] == 'TOSS_READ_ONLY' and summary['account_status'] == 'FETCHED'
        and not summary['errors']
        and {'SOXL', 'TQQQ'} <= {p['symbol'] for p in summary['prices'] if p['price_present']}
        and {'KRW', 'USD'} <= {p['currency'] for p in summary['buying_power'] if p['value_present']}
    )
    folder = root / 'data/connection-checks'
    folder.mkdir(exist_ok=True)
    path = folder / (stamp.strftime('%Y%m%dT%H%M%S%fZ') + '-pi-toss.json')
    path.write_text(json.dumps(summary, indent=2), encoding='utf-8')
    print(json.dumps(summary))


if __name__ == '__main__':
    asyncio.run(main())
