"""Local, owner-only autocomplete. Selecting a suggestion never places an order."""

import re
import unicodedata
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.app.discord_commands import authorized, read_json
from backend.app.korean_manual_orders import LABELS
from backend.app.korean_research import KST, instant, safe_text
from backend.app.us_sources import SYMBOL


def normalized(value):
    return ''.join(c for c in unicodedata.normalize('NFKC', str(value)).casefold() if c.isalnum())


class Choices:
    def __init__(self, config, directory):
        self.config, self.directory = config, Path(directory)
        self.cache = {}

    def market(self, context):
        if authorized(self.config, context):
            return 'KR'
        if self.config.get('us_channel_id') and authorized(
                {**self.config, 'channel_id': self.config['us_channel_id']}, context):
            return 'US'
        return None

    def read(self, path):
        stamp = (path.stat().st_mtime_ns, path.stat().st_size)
        if path not in self.cache or self.cache[path][0] != stamp:
            self.cache[path] = (stamp, read_json(path, 10_000_000))
        return self.cache[path][1]

    def stocks(self, context, current, *, now=None, domestic_only=False):
        market = self.market(context)
        if not market or (domestic_only and market != 'KR'):
            return []
        now = now or datetime.now(KST)
        is_us = market == 'US'
        universe_dir = self.directory.parent / 'briefings'
        rows = []
        try:
            if is_us:
                rows = list(self.read(universe_dir / 'us/universe.json').values())
            else:
                paths = sorted((universe_dir / 'korean-universe').glob('*.json'))
                rows = self.read(paths[-1])['stocks'] if paths else []
        except (OSError, ValueError, TypeError, KeyError):
            pass
        today = {}
        try:
            report = self.read(self.directory / ('us-briefing.json' if is_us else 'briefing.json'))
            day = now.astimezone(ZoneInfo('America/New_York') if is_us else KST).date().isoformat()
            if (report.get('date' if is_us else 'as_of') == day
                    and instant(report['generated_at' if is_us else 'decision_at']) <= now):
                for r in report['stocks' if is_us else 'all_rows']:
                    code = r['symbol' if is_us else 'code']
                    today[code] = r
        except (OSError, ValueError, TypeError, KeyError):
            pass
        key = 'symbol' if is_us else 'code'
        universe = {r[key]: r for r in rows if isinstance(r, dict) and key in r}
        for code, row in today.items():
            universe.setdefault(code, row)
        query = normalized(current)
        candidates = []
        for code, r in universe.items():
            if not (SYMBOL.fullmatch(code) if is_us else re.fullmatch(r'[A-Z0-9]{6}', code)):
                continue
            name = r.get('name', code)
            fields = [normalized(v) for v in (code, name, r.get('englishName', ''))]
            if query and not any(query in field for field in fields):
                continue
            score = 0 if query in fields else 1 if any(f.startswith(query) for f in fields) else 2
            label = f"{'오늘 브리핑 · ' if code in today else ''}{safe_text(name, 65)} · {code}"
            candidates.append(((score if query else 0, 0 if code in today else 1, code), label[:100], code))
        candidates.sort(key=lambda r: r[0])
        return [(label, code) for _, label, code in candidates[:25]]

    def prices(self, context, current, *, code=None, now=None):
        """Briefing references only: no network requests, live quote claims, or order effects."""
        market = self.market(context)
        if not market:
            return []
        is_us = market == 'US'
        from backend.app.korean_order_preview import validate_input as kr_input
        from backend.app.us_manual_orders import validate_input as us_input
        validate = us_input if is_us else kr_input
        direct = []
        typed = current.strip() if isinstance(current, str) else ''
        if re.fullmatch(r'[0-9]+(?:\.[0-9]{1,4})?', typed):
            try:
                _, _, value = validate(code if isinstance(code, str) and code.strip() else
                                       ('AAPL' if is_us else '005930'), 1, typed)
                amount = Decimal(value)
                display = (f'${amount:,.4f}' if amount % Decimal('.01') else f'${amount:,.2f}') if is_us else f'{amount:,.0f}원'
                direct = [(f'{display} · 직접 입력한 지정가 · 참고가격 아님', value)]
            except (ValueError, TypeError):
                pass
        def notice(label):
            return direct or [(label, '참고가격없음')]
        if not isinstance(code, str) or not code.strip():
            return notice('먼저 종목을 선택해주세요 · 참고가격은 종목별로 표시됩니다')
        code = code.strip().upper()
        now = now or datetime.now(KST)
        try:
            report = self.read(self.directory / ('us-briefing.json' if is_us else 'briefing.json'))
            day = now.astimezone(ZoneInfo('America/New_York') if is_us else KST).date().isoformat()
            if (report.get('report_type') != ('US_RESEARCH_V1' if is_us else 'RESEARCH_V1')
                    or report.get('date' if is_us else 'as_of') != day
                    or instant(report['generated_at' if is_us else 'decision_at']) > now):
                return notice('당일 브리핑 참고가격 없음 · /브리핑 확인 또는 지정가 직접 입력')
            row = next((r for r in report['stocks' if is_us else 'all_rows']
                        if r.get('symbol' if is_us else 'code') == code), None)
            if row is None and is_us and SYMBOL.fullmatch(code):
                # The public briefing shows at most ten stocks; the same day's
                # completed analyses for other stocks retain their price plans.
                day_dir = self.directory.parent / 'briefings/us' / day
                audit_row = self.read(day_dir / 'coverage-audit.json')['stocks'].get(code, {})
                cache_name = audit_row.get('analysis_cache', '')
                if (audit_row.get('status') in ('ANALYZED', 'ANALYZED_NOT_FEATURED')
                        and re.fullmatch(r'analysis-[a-f0-9]{64}\.json', cache_name)):
                    cached = self.read(day_dir / 'research-cache' / cache_name)
                    if (cached.get('date') == day and cached.get('packet', {}).get('symbol') == code
                            and instant(cached['generated_at']) <= now):
                        row = {'symbol': code, 'plan': cached['packet'].get('plan', {}),
                               'action': cached['response']['stocks'][0].get('action')}
            if row is None:
                return notice('이 종목의 당일 분석 가격 없음 · 지정가를 직접 입력해주세요')
            plan = row.get('plan' if is_us else 'entry_plan') or {}
            basis = datetime.fromisoformat(plan['basis_date']).date().isoformat()
            if basis >= day:
                return notice('참고가격 기준일 확인 필요 · /브리핑에서 확인해주세요')
            if is_us and plan.get('currency', 'USD') != 'USD':
                return notice('참고가격 통화 확인 필요 · /브리핑에서 확인해주세요')
            status = '조건부' if plan.get('status') == 'CONDITIONAL' else '분석상 대기'
            action = row.get('action') if is_us else (row.get('analysis') or {}).get('action')
            if action in ('관망', '추천 제외'):
                status = action
            references = [('entry_low', '진입 하한'), ('entry_high', '진입 상한·추격 금지'),
                          ('close', '기준일 종가·현재가 아님'), ('stop', '손절 참고·매수가 아님'),
                          ('resistance' if is_us else 'target', '저항 참고·매수가 아님')]
            found = []
            query = normalized(current)
            for key, title in references:
                if key not in plan:
                    continue
                try:
                    _, _, value = validate(code, 1, plan[key])
                except (ValueError, TypeError):
                    continue
                amount = Decimal(value)
                price = (f'${amount:,.4f}' if amount % Decimal('.01') else f'${amount:,.2f}') if is_us else f'{amount:,.0f}원'
                label = f'{price} · {title} · 참고 {status} · {basis} 기준'
                if query and query not in normalized(label + value):
                    continue
                found.append((label[:100], value))
            if found:
                # An exact price the owner typed must precede prefix matches
                # such as 118.64 when the owner entered 118.
                return (direct + found)[:25]
            return notice('일치하는 참고가격 없음 · /브리핑 확인 또는 지정가 직접 입력')
        except (OSError, ValueError, TypeError, KeyError):
            return notice('브리핑 참고가격 미산정 · 지정가를 직접 입력해주세요')

    def orders(self, context, current, *, command, now=None):
        market = self.market(context)
        if not market:
            return []
        directory = self.directory / 'us-orders' if market == 'US' else self.directory
        try:
            orders = self.read(directory / 'manual-orders.json')['orders']
        except (OSError, ValueError, TypeError, KeyError):
            return []
        now = now or datetime.now(KST)
        found = []
        for row in sorted(orders.values(), key=lambda r: r.get('created_at', ''), reverse=True):
            if row.get('owner') != str(context.get('user_id')) or not re.fullmatch(r'[a-f0-9]{16}', row.get('id', '')):
                continue
            try:
                if command == '실주문확인' and (row['status'] not in ('PREVIEW','RESERVATION_PREVIEW') or instant(row['expires_at']) <= now):
                    continue
                if command == '실주문연결' and (row['status'] not in ('SUBMITTING', 'UNKNOWN') or row.get('broker_id')):
                    continue
                currency = '$' if market == 'US' else '₩'
                label = f"{row['name']} · {row['code']} · {row['quantity']}주 × {currency}{row['limit']} · {LABELS.get(row['status'], '상태 확인 필요')}"
                if normalized(current) not in normalized(label + row['id']):
                    continue
                found.append((safe_text(label, 100), row['id']))
            except (ValueError, TypeError, KeyError):
                continue
            if len(found) == 25:
                break
        return found
