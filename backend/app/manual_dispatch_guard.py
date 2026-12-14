"""Synchronous service-owned authorization immediately before one manual write."""

from copy import deepcopy

from backend.app import order_reservations as reservations
from backend.app.discord_commands import read_json
from backend.app.korean_order_preview import money
from backend.app.korean_research import KST, instant


class ManualLedgerChanged(ValueError):
    """Concurrent journal evidence must be preserved for explicit review."""


def build_dispatch_guard(service, orders, row, context, controls, *, ledger, action,
                         checked=None, payload=None, broker_id=None):
    """Bind a saved intent and current review to a repeatable, read-only check."""
    from backend.app.korean_manual_orders import UNCERTAIN

    frozen_ledger = deepcopy(ledger)
    frozen_row = deepcopy(row)
    frozen_context = deepcopy(context)
    frozen_controls = deepcopy(controls)
    frozen_checked = deepcopy(checked)
    frozen_payload = deepcopy(payload)
    frozen_config = deepcopy(service.config)
    directory, currency = service.directory, service.currency
    path = directory / 'manual-orders.json'
    review_id = frozen_row['id']

    def check_ledger_unchanged():
        try:
            unchanged = (
                ledger.get('orders') is orders
                and ledger == frozen_ledger
                and orders.get(review_id) is row
                and row == frozen_row
                and sum(other.get('id') == review_id for other in orders.values()) == 1
                and not path.is_symlink()
                and read_json(path, 10_000_000) == frozen_ledger)
        except Exception:
            unchanged = False
        if not unchanged:
            raise ManualLedgerChanged('MANUAL_LEDGER_CHANGED')

    def before_send():
        try:
            if (action not in ('submit', 'cancel') or service.directory != directory
                    or service.currency != currency or service.config != frozen_config
                    or context != frozen_context or controls != frozen_controls
                    or row != frozen_row or payload != frozen_payload or checked != frozen_checked
                    or orders.get(review_id) is not row
                    or sum(other.get('id') == review_id for other in orders.values()) != 1):
                return False
            service.authorize(context)
            service.controls(frozen_controls, require_enabled=action == 'submit')
            if (str(context['user_id']) != row['owner']
                    or row['account_fingerprint'] != frozen_controls['account_fingerprint']):
                return False
            # The service holds the ledger flock through dispatch and persistence.
            check_ledger_unchanged()
            if frozen_ledger.get('mode') != 'HUMAN_CONFIRMED_LIVE':
                return False
            now = service.clock()
            if now.tzinfo is None or now.utcoffset() is None:
                return False

            def fresh(at):
                return 0 <= (now - instant(at)).total_seconds() <= 30

            interaction = str(context['interaction_id'])
            if action == 'cancel':
                return bool(
                    row['status'] == 'CANCEL_SUBMITTING'
                    and isinstance(broker_id, str) and broker_id
                    and row.get('broker_id') == broker_id
                    and sum(other.get('broker_id') == broker_id for other in orders.values()) == 1
                    and row.get('cancel_interactions', []).count(interaction) == 1
                    and row.get('broker_status') in ('PENDING', 'PARTIAL_FILLED')
                    and 0 <= row.get('filled', 0) < row['quantity']
                    and fresh(row['last_checked_at']))

            if (row['status'] != 'SUBMITTING' or row.get('broker_id')
                    or row.get('confirm_interaction') != interaction
                    or not fresh(row['submitted_at'])
                    or instant(row['submitted_at']).astimezone(KST).date() != now.astimezone(KST).date()
                    or sum(other.get('client_id') == row['client_id'] for other in orders.values()) != 1
                    or any(other['status'] in UNCERTAIN | {'BROKER_UNKNOWN'}
                           for other in orders.values() if other is not row)):
                return False
            expected_payload = {
                'clientOrderId': row['client_id'], 'symbol': row['code'], 'side': 'BUY',
                'orderType': 'LIMIT', 'timeInForce': 'DAY',
                'quantity': str(row['quantity']), 'price': row['limit'],
            }
            if (payload != expected_payload or not isinstance(checked, dict)
                    or checked.get('code') != row['code']
                    or checked.get('quantity') != row['quantity']
                    or checked.get('limit') != row['limit']
                    or checked.get('blockers') != []
                    or instant(checked['checked_at']).astimezone(KST).date() != now.astimezone(KST).date()
                    or (checked.get('currency') is not None and checked['currency'] != currency)
                    or not all(fresh(checked[key]) for key in ('quote_at', 'book_at', 'cash_at', 'checked_at'))
                    or not checked.get('session_end') or now >= instant(checked['session_end'])):
                return False
            required = money(checked['required'])
            amount = money(row['limit']) * row['quantity']
            if (money(checked['amount']) != amount
                    or required != amount + money(checked['fee'], zero=True)
                    or required > money(row['required'])
                    or required > money(checked['cash'], zero=True)
                    or required > frozen_controls['max_order_usd' if currency == 'USD' else 'max_order_krw']
                    or reservations.daily_used(orders, now, exclude=review_id) + required
                    > frozen_controls[service.daily_limit_key]):
                return False
            if row.get('execution_mode') == 'OPEN':
                window = row['reservation']
                opening, deadline, closing = (instant(window[key])
                                              for key in ('open_at', 'deadline', 'session_end'))
                confirmed = instant(row['reservation_confirmed_at'])
                return bool(
                    opening <= now < deadline <= closing
                    and closing == instant(checked['session_end'])
                    and confirmed < opening and confirmed < instant(row['expires_at'])
                    and row['reservation_context'] == {
                        key: str(context[key]) for key in
                        ('application_id', 'guild_id', 'channel_id', 'user_id', 'interaction_id')})
            return now < instant(row['expires_at'])
        except Exception:
            return False

    before_send.check_ledger_unchanged = check_ledger_unchanged
    return before_send
