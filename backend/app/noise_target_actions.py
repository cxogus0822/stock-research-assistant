"""Offline, provider-observed corporate actions for a single PAPER target day.

Validates preserved supplied bodies, not authenticity of receipt clocks. NYSE
observations cover its public day-filtered list, including undated rows. Issuer
income tables never establish absence of all cash distributions. No I/O or auth.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

from backend.app.market import calendar

VERSION = "noise-target-actions-observed-v1"
MAX_BYTES = 2_000_000
MAX_PAGES = 50
MAX_AGE_SECONDS = 900
NYSE_PATH = "/api/nyseservice/v1/corpax/"
RECEIPT_KEYS = {"request_url", "response_url", "request_sha256", "status", "received_at",
                "raw_sha256", "body_size", "content_type", "date", "age"}
ROW_KEYS = {"action_date", "action_status", "action_type", "issue_symbol", "issuer_name",
            "updated_at", "market_event"}
# This embed was linked from the official issuer distribution page, reviewed
# 2026-10-26. New embeds need an issuer-link review; arbitrary Flourish is not trusted.
INCOME_TABLES = {"30318166": ("2026-09-22", "Sep 22, 2026 Income Distribution")}


class TargetActionsError(ValueError):
    """Fixed validation codes; never echoes raw evidence."""


def _fail(code):
    raise TargetActionsError("NOISE_ACTIONS_" + code)


def _keys(value, keys):
    if type(value) is not dict or set(value) != keys:
        _fail("SCHEMA")


def _time(value):
    try:
        d = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        if d.tzinfo is None or d.utcoffset() is None:
            raise ValueError
        return d.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        _fail("TIME")


def _day(value):
    try:
        if type(value) is not str or date.fromisoformat(value).isoformat() != value:
            raise ValueError
        if not calendar().is_session(value):
            raise ValueError
    except (TypeError, ValueError, KeyError):
        _fail("DAY")
    return value


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            _fail("DUPLICATE_JSON")
        result[key] = value
    return result


def _float(value):
    f = float(value)
    if not math.isfinite(f):
        _fail("NONFINITE_JSON")
    return f


def _decoder():
    return json.JSONDecoder(object_pairs_hook=_pairs, parse_float=_float,
                            parse_constant=lambda _: _fail("NONFINITE_JSON"))


def _text(value, maximum=300):
    return (type(value) is str and 0 < len(value) <= maximum
            and not any(ord(x) < 32 or ord(x) == 127 for x in value))


def _capture(raw, receipt, as_of):
    _keys(receipt, RECEIPT_KEYS)
    if (type(raw) is not bytes or not 0 < len(raw) <= MAX_BYTES
            or type(receipt["status"]) is not int or receipt["status"] != 200
            or type(receipt["body_size"]) is not int or receipt["body_size"] != len(raw)
            or receipt["raw_sha256"] != hashlib.sha256(raw).hexdigest()
            or not _text(receipt["request_url"], 2000)
            or receipt["response_url"] != receipt["request_url"]
            or receipt["request_sha256"] != hashlib.sha256(receipt["request_url"].encode()).hexdigest()
            or not _text(receipt["content_type"], 100)
            or receipt["date"] is not None and not _text(receipt["date"], 100)):
        _fail("CAPTURE")
    at, cutoff = _time(receipt["received_at"]), _time(as_of)
    if type(receipt["received_at"]) is not str or at.isoformat() != receipt["received_at"] or at > cutoff:
        _fail("RECEIPT")
    age = receipt["age"]
    if age is not None and (type(age) is not str or not re.fullmatch(r"0|[1-9][0-9]{0,9}", age)):
        _fail("CACHE_AGE")
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        _fail("UTF8")
    origin_date = None
    if receipt["date"] is not None:
        try:
            origin_date = parsedate_to_datetime(receipt["date"])
            if origin_date.tzinfo is None or origin_date.utcoffset() is None:
                raise ValueError
            if origin_date > at + timedelta(seconds=60):
                _fail("FUTURE_HTTP_DATE")
        except (TypeError, ValueError, OverflowError):
            _fail("HTTP_DATE")
    elapsed = (cutoff - at).total_seconds()
    effective_age = max(0, (at - origin_date).total_seconds() if origin_date else 0, int(age or "0"))
    fresh = origin_date is not None and elapsed + effective_age <= MAX_AGE_SECONDS
    return text, at, fresh, dict(receipt)


def _query(url, day, page, *, response_link=False):
    if type(url) is not str:
        _fail("URL")
    try:
        parsed = urlsplit(url)
        query = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
        host, path = ("api.nyse.com", "/corpax/") if response_link else ("www.nyse.com", NYSE_PATH)
        expected = {"action_date__gte": day, "action_date__lte": day,
                    "page": str(page), "page_size": "20"}
        if (parsed.scheme != "https" or parsed.netloc != host or parsed.path != path
                or parsed.fragment or len(query) != 4 or dict(query) != expected):
            raise ValueError
    except (ValueError, TypeError):
        _fail("URL")


def parse_nyse_target_day(pages, *, symbol, day, as_of):
    """Parse every requested page; none_observed is a bounded provider observation."""
    _day(day)
    if type(symbol) is not str or symbol != "SOXL" or type(pages) is not list or not 1 <= len(pages) <= MAX_PAGES:
        _fail("INPUT")
    opening = calendar().session_open(day).to_pydatetime()
    receipts, rows, seen, counts, times, freshness = [], [], set(), [], [], []
    for number, pair in enumerate(pages, 1):
        if type(pair) not in (tuple, list) or len(pair) != 2:
            _fail("CAPTURE")
        body, at, fresh, receipt = _capture(pair[0], pair[1], as_of)
        _query(receipt["request_url"], day, number)
        if receipt["content_type"].split(";")[0].strip() != "application/json":
            _fail("CONTENT_TYPE")
        try:
            data = _decoder().decode(body)
        except (ValueError, RecursionError):
            _fail("JSON")
        _keys(data, {"count", "next", "previous", "results"})
        count = data["count"]
        if type(count) is not int or not 0 <= count <= MAX_PAGES * 20 or type(data["results"]) is not list:
            _fail("PAGE")
        expected_pages = max(1, (count + 19) // 20)
        if expected_pages != len(pages) or len(data["results"]) != max(0, min(20, count - (number - 1) * 20)):
            _fail("PAGE_COMPLETENESS")
        for key, page, exists in (("previous", number - 1, number > 1),
                                  ("next", number + 1, number < len(pages))):
            if exists:
                _query(data[key], day, page, response_link=True)
            elif data[key] is not None:
                _fail("PAGE_LINK")
        for row in data["results"]:
            _keys(row, ROW_KEYS)
            if (row["action_date"] is not None and row["action_date"] != day
                    or row["action_status"] is not None and not _text(row["action_status"])
                    or not all(_text(row[k]) for k in ("action_type", "issuer_name", "issue_symbol"))):
                _fail("ROW")
            try:
                event = row["market_event"]
                if type(event) is not str or str(UUID(event)) != event or event in seen:
                    raise ValueError
            except (ValueError, TypeError, AttributeError):
                _fail("EVENT_ID")
            if _time(row["updated_at"]) > at:
                _fail("FUTURE_UPDATE")
            seen.add(event)
            rows.append(dict(row))
        receipts.append(receipt)
        counts.append(count)
        times.append(at)
        freshness.append(fresh)
    if len(set(counts)) != 1 or len(rows) != counts[0] or times != sorted(times):
        _fail("PAGE_CONSISTENCY")
    target = [x for x in rows if x["issue_symbol"] == symbol]
    undated = any(x["action_date"] is None for x in target)
    split = any("split" in x["action_type"].lower() for x in target)
    mature, fresh = min(times) >= opening, all(freshness)
    return dict(version=VERSION, provider="NYSE", symbol=symbol, day=day,
                observation="undated_event_observed" if undated else "event_observed" if target else "none_observed",
                split_observation="unknown" if undated else "split_observed" if split else "none_observed",
                target_events=target, observed_rows=rows, count=len(rows), page_count=len(pages),
                coverage="official_public_day_filter_including_undated", mature_after_open=mature,
                fresh=fresh, current_observation_usable=mature and fresh and not undated,
                action_blocked=bool(target), runtime_eligible=False, reason="DISTRIBUTION_EVIDENCE_REQUIRED",
                receipts=receipts)


def _literal(text, name):
    matches = list(re.finditer(r"(?<![A-Za-z0-9_$.])" + re.escape(name) + r"\s*=\s*", text))
    if len(matches) != 1:
        _fail("EMBED_ASSIGNMENT")
    try:
        value, end = _decoder().raw_decode(text, matches[0].end())
        if text[end:].lstrip()[:1] not in (",", ";"):
            _fail("EMBED_LITERAL")
        return value
    except (ValueError, RecursionError):
        _fail("EMBED_JSON")


def parse_direxion_income_table(raw, receipt, *, symbol, day, as_of):
    """Exact published income amount; never infers no special/capital distribution."""
    _day(day)
    text, at, fresh, retained = _capture(raw, receipt, as_of)
    if type(symbol) is not str or symbol != "SOXL" or receipt["content_type"].split(";")[0].strip() != "text/html":
        _fail("INPUT")
    visual = _literal(text, "_Flourish_visualisation_id")
    revision = _literal(text, "_Flourish_visualisation_version_number")
    if type(visual) is not int or str(visual) not in INCOME_TABLES or type(revision) is not int or revision < 1:
        _fail("ISSUER_LINK_UNREVIEWED")
    expected_url = f"https://flo.uri.sh/visualisation/{visual}/embed"
    if receipt["request_url"] != expected_url:
        _fail("URL")
    ex_day, title = INCOME_TABLES[str(visual)]
    metadata = _literal(text, "window.template.metadata")
    if metadata != {"visualization_title": title}:
        _fail("TITLE")
    headers = _literal(text, "_Flourish_data_column_names")
    if headers != {"rows": {"columns": ["Ticker", "CUSIP", "Fund_Name", "Rate_Per_Share"]}}:
        _fail("TABLE_HEADERS")
    stamps = re.findall(r'_Flourish_data_timestamps\s*=\s*\{"rows":\{"last_updated":new Date\(([0-9]{13})\)\}\}', text)
    if len(stamps) != 1 or datetime.fromtimestamp(int(stamps[0]) / 1000, timezone.utc) > at:
        _fail("TABLE_UPDATE")
    data = _literal(text, "_Flourish_data")
    _keys(data, {"rows"})
    if type(data["rows"]) is not list or len(data["rows"]) > 5000:
        _fail("TABLE")
    seen, amount, identity = set(), None, None
    for row in data["rows"]:
        _keys(row, {"columns"})
        cols = row["columns"]
        if type(cols) is not list or len(cols) != 4 or not all(_text(x) for x in cols):
            _fail("TABLE_ROW")
        ticker, cusip, name, rate = cols
        if ticker in seen or not re.fullmatch(r"[A-Z0-9]{9}", cusip) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,12})(?:\.[0-9]{1,12})?", rate):
            _fail("TABLE_ROW")
        seen.add(ticker)
        if ticker == symbol:
            if (name != "Direxion Daily Semiconductor Bull 3X ETF"
                    or cusip != "25459W458" or Decimal(rate) <= 0):
                _fail("IDENTITY")
            amount, identity = rate, {"symbol": ticker, "security_identifier": cusip, "name": name}
    match = ex_day == day
    return dict(version=VERSION, provider="Direxion_embedded_Flourish", symbol=symbol,
                day=day, ex_date=ex_day, kind="income", amount=amount, identity=identity,
                target_day_match=match, cash_status="event_observed" if match and amount else "unknown",
                all_cash_distributions_complete=False, runtime_eligible=False,
                reason="INCOME_TABLE_IS_NOT_ALL_CASH_COVERAGE", amount_basis="USD_per_share_as_declared",
                visualisation_id=visual, revision=revision, table_updated_ms=int(stamps[0]),
                fresh=fresh, receipt=retained)


YAHOO_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/SOXL?range=2y&interval=1d"
             "&includePrePost=false&events=div%2Csplits")
YAHOO_VERSION = "noise-yahoo-target-events-v1"
MERGE_VERSION = "noise-target-actions-merge-v1"
POLICY = "soxl-current-day-provider-observed-v1"
POLICY_PARAMETERS = dict(symbol="SOXL", maturity_minutes=15, max_age_seconds=900,
                         nyse_chain_seconds=60, issuer_visualisation_id=30318166,
                         anchor_tolerance_usd="0.0005", evidence_basis="provider_observed_target_day",
                         paper_only=True, historical_price_basis_attested=False)


def _canonical(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                          allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        _fail("REPORT_JSON")


def _digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _epoch(value):
    if type(value) is not int or not 0 < value < 4_102_444_800:
        _fail("EPOCH")
    return datetime.fromtimestamp(value, timezone.utc)


def _decimal_number(value):
    if type(value) not in (int, Decimal):
        _fail("EVENT_NUMBER")
    result = Decimal(value)
    if (not result.is_finite() or result <= 0 or result > Decimal("1000000000000")
            or len(result.as_tuple().digits) > 64 or not -64 <= result.as_tuple().exponent <= 12):
        _fail("EVENT_NUMBER")
    return result


def _decimal_float(value):
    result = Decimal(value)
    if not result.is_finite():
        _fail("NONFINITE_JSON")
    parts = result.as_tuple()
    # Bound every JSON decimal, including unused metadata, before any formatting
    # or arithmetic can expand a tiny exponent token into an enormous string.
    if len(parts.digits) > 128 or not -128 <= parts.exponent <= 128:
        _fail("JSON_NUMBER_RANGE")
    if not math.isfinite(float(result)):
        _fail("NONFINITE_JSON")
    return result


def _receipt_expiry(receipt):
    """Only call with a capture-validated receipt, or a trusted parsed report."""
    _keys(receipt, RECEIPT_KEYS)
    at = _time(receipt["received_at"])
    if receipt["date"] is None:
        return None
    try:
        origin = parsedate_to_datetime(receipt["date"])
        if origin.tzinfo is None or origin.utcoffset() is None or origin > at + timedelta(seconds=60):
            _fail("HTTP_DATE")
        age = receipt["age"]
        if age is not None and (type(age) is not str or not re.fullmatch(r"0|[1-9][0-9]{0,9}", age)):
            _fail("CACHE_AGE")
        effective = max(0, (at - origin).total_seconds(), int(age or "0"))
        return at + timedelta(seconds=MAX_AGE_SECONDS - effective)
    except (TypeError, ValueError, OverflowError):
        _fail("HTTP_DATE")


def _yahoo_events(result, day):
    from backend.app.market import NY

    events = result.get("events", {})
    if type(events) is not dict or set(events) - {"dividends", "splits", "capitalGains"}:
        _fail("EVENTS")
    values = {"dividends": {}, "splits": {}, "capitalGains": {}}
    for kind, entries in events.items():
        if type(entries) is not dict or len(entries) > 2000:
            _fail("EVENTS")
        for key, item in entries.items():
            expected = ({"date", "numerator", "denominator", "splitRatio"} if kind == "splits"
                        else {"date", "amount"})
            _keys(item, expected)
            at = _epoch(item["date"])
            if type(key) is not str or str(item["date"]) != key:
                _fail("EVENT_DATE")
            event_day = _day(at.astimezone(NY).date().isoformat())
            if event_day in values[kind]:
                _fail("DUPLICATE_EVENT_DAY")
            if kind != "splits":
                value = format(_decimal_number(item["amount"]), "f")
            else:
                numerator = _decimal_number(item["numerator"])
                denominator = _decimal_number(item["denominator"])
                ratio = item["splitRatio"]
                if type(ratio) is not str or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?:[0-9]{1,12}(?:\.[0-9]{1,12})?", ratio):
                    _fail("SPLIT_RATIO")
                left, right = map(Decimal, ratio.split(":"))
                with localcontext() as context:
                    context.prec = 160
                    if left <= 0 or right <= 0 or left * denominator != right * numerator:
                        _fail("SPLIT_RATIO")
                value = dict(numerator=format(numerator, "f"), denominator=format(denominator, "f"),
                             split_ratio=ratio, is_unit=numerator == denominator)
            values[kind][event_day] = value
    return values, bool(values["dividends"] and any(d <= day for d in values["dividends"]))


def parse_yahoo_target_actions(raw, receipt, *, symbol, day, as_of):
    """Target-day event observation; quote values never attest a nominal price basis."""
    from backend.app.market import NY

    _day(day)
    body, at, fresh, retained = _capture(raw, receipt, as_of)
    cutoff = _time(as_of)
    if (type(symbol) is not str or symbol != "SOXL" or receipt["request_url"] != YAHOO_URL
            or receipt["content_type"].split(";")[0].strip() != "application/json"):
        _fail("YAHOO_REQUEST")
    try:
        data = json.loads(body, object_pairs_hook=_pairs, parse_float=_decimal_float,
                          parse_constant=lambda _: _fail("NONFINITE_JSON"))
    except (ValueError, RecursionError):
        _fail("JSON")
    _keys(data, {"chart"})
    _keys(data["chart"], {"result", "error"})
    chart = data["chart"]
    if chart["error"] is not None or type(chart["result"]) is not list or len(chart["result"]) != 1:
        _fail("YAHOO_CHART")
    result = chart["result"][0]
    if (type(result) is not dict or not {"meta", "timestamp", "indicators"} <= set(result)
            or set(result) - {"meta", "timestamp", "indicators", "events"}):
        _fail("YAHOO_RESULT")
    meta = result["meta"]
    identity = dict(symbol=symbol, currency="USD", exchangeName="PCX", exchangeTimezoneName="America/New_York",
                    instrumentType="ETF", dataGranularity="1d", range="2y")
    if type(meta) is not dict or any(meta.get(k) != v for k, v in identity.items()):
        _fail("YAHOO_IDENTITY")
    stamps = result["timestamp"]
    if type(stamps) is not list or not 1 <= len(stamps) <= 1000:
        _fail("YAHOO_TIMESTAMPS")
    times = [_epoch(x) for x in stamps]
    if any(a >= b for a, b in zip(times, times[1:])) or times[-1] > at:
        _fail("YAHOO_TIMESTAMPS")
    for time in times:
        session = _day(time.astimezone(NY).date().isoformat())
        if time != calendar().session_open(session).to_pydatetime():
            _fail("YAHOO_DAILY_STAMP")
    indicators = result["indicators"]
    if type(indicators) is not dict or set(indicators) - {"quote", "adjclose"}:
        _fail("YAHOO_INDICATORS")
    for kind, keys in (("quote", {"open", "high", "low", "close", "volume"}), ("adjclose", {"adjclose"})):
        if kind == "adjclose" and kind not in indicators:
            continue
        series = indicators.get(kind)
        if type(series) is not list or len(series) != 1:
            _fail("YAHOO_INDICATORS")
        _keys(series[0], keys)
        for values in series[0].values():
            if type(values) is not list or len(values) != len(stamps):
                _fail("YAHOO_INDICATORS")
            if any(x is not None and type(x) not in (int, Decimal) for x in values):
                _fail("YAHOO_INDICATORS")
    market = _epoch(meta.get("regularMarketTime"))
    if market > at:
        _fail("FUTURE_MARKET_TIME")
    period = meta.get("currentTradingPeriod")
    if type(period) is not dict or type(period.get("regular")) is not dict:
        _fail("YAHOO_PERIOD")
    regular = period["regular"]
    period_start, period_end = _epoch(regular.get("start")), _epoch(regular.get("end"))
    if period_start >= period_end:
        _fail("YAHOO_PERIOD")
    opening = calendar().session_open(day).to_pydatetime()
    closing = calendar().session_close(day).to_pydatetime()
    floor = opening + timedelta(minutes=15)
    mature = at >= floor and cutoff >= floor
    quote = indicators["quote"][0]
    prices = [quote[k][-1] for k in ("open", "high", "low", "close")]
    volume = quote["volume"][-1]
    observed = (all(type(x) in (int, Decimal) and Decimal(x).is_finite() and x > 0 for x in prices)
                and type(volume) is int and volume > 0)
    if observed:
        op, high, low, close = prices
        observed = low <= min(op, close) <= max(op, close) <= high
    covered = (times[-1] == opening and opening <= market <= closing and observed
               and (period_start, period_end) == (opening, closing))
    market_fresh = floor <= market and (cutoff - market).total_seconds() <= MAX_AGE_SECONDS
    events, healthy = _yahoo_events(result, day)
    target = {k: {d: v for d, v in items.items() if d == day} for k, items in events.items()}
    valid = _receipt_expiry(retained)
    if valid is not None:
        valid = min(valid, market + timedelta(seconds=MAX_AGE_SECONDS))
    usable = fresh and mature and covered and market_fresh and healthy
    return dict(version=YAHOO_VERSION, provider="Yahoo", symbol=symbol, day=day, as_of=cutoff.isoformat(),
                metadata_identity=identity, timestamp_count=len(times), first_timestamp=times[0].isoformat(),
                last_timestamp=times[-1].isoformat(), regular_market_time=market.isoformat(),
                dividend_events=events["dividends"], target_dividends=target["dividends"],
                target_splits=target["splits"], unsupported_target_events=target["capitalGains"],
                events_healthy=healthy, mature_after_open=mature, target_day_covered=covered,
                current_quote_observed=observed,
                fresh=fresh, market_fresh=market_fresh, current_observation_usable=usable,
                valid_until=valid.isoformat() if valid else None, receipt=retained,
                runtime_eligible=False, all_actions_complete=False,
                amount_basis="provider_reported_target_day_USD_per_share",
                historical_price_basis_attested=False,
                reason="OBSERVATION_ONLY" if usable else "CURRENT_EVENT_OBSERVATION_UNAVAILABLE")


def merge_target_actions(nyse, yahoo, issuer_anchor, *, day, as_of, policy=POLICY):
    """Merge freshly parsed trusted reports; use derive_target_actions for raw inputs.

    These dicts are not authenticated or tamper-proof. A persisted report, even
    with recomputed hashes, must NEVER replace reloading and deriving raw evidence.
    """
    _day(day)
    cutoff = _time(as_of)
    if type(policy) is not str or policy != POLICY:
        _fail("POLICY")
    reports = json.loads(_canonical(dict(nyse=nyse, yahoo=yahoo, issuer=issuer_anchor)))
    for name, version in (("nyse", VERSION), ("yahoo", YAHOO_VERSION), ("issuer", VERSION)):
        item = reports[name]
        if (type(item) is not dict or item.get("version") != version or item.get("symbol") != "SOXL"
                or item.get("day") != day):
            _fail("REPORT_BINDING")
    nyse, yahoo, issuer = reports["nyse"], reports["yahoo"], reports["issuer"]
    try:
        nyse_receipts = nyse["receipts"]
        if type(nyse_receipts) is not list or not nyse_receipts:
            _fail("REPORT_RECEIPTS")
        receipts = [*nyse_receipts, yahoo["receipt"]]
        if nyse.get("recheck_receipt") is not None:
            receipts.append(nyse["recheck_receipt"])
        for receipt in [*receipts, issuer["receipt"]]:
            if _time(receipt["received_at"]) > cutoff:
                _fail("FUTURE_RECEIPT")
        expiries = [_receipt_expiry(r) for r in receipts]
        market = _time(yahoo["regular_market_time"])
        expiries.append(market + timedelta(seconds=MAX_AGE_SECONDS))
        expiry = min(expiries) if all(x is not None for x in expiries) else None
        opening = calendar().session_open(day).to_pydatetime()
        floor = opening + timedelta(minutes=15)
        reasons = []
        if expiry is None or cutoff > expiry:
            reasons.append("CURRENT_SOURCE_STALE_OR_UNDATED")
        if (any(_time(r["received_at"]) < opening for r in nyse_receipts)
                or _time(yahoo["receipt"]["received_at"]) < floor or market < floor):
            reasons.append("CURRENT_SOURCE_NOT_MATURE")
        if (nyse["observation"] != "none_observed" or nyse["target_events"]
                or nyse["action_blocked"] is not False):
            reasons.append("NYSE_TARGET_ACTION_OBSERVED")
        if (yahoo["events_healthy"] is not True or yahoo["target_day_covered"] is not True
                or _time(yahoo["last_timestamp"]) != opening):
            reasons.append("YAHOO_TARGET_COVERAGE_UNKNOWN")
        if yahoo["unsupported_target_events"]:
            reasons.append("UNSUPPORTED_TARGET_CASH_EVENT")
        splits = yahoo["target_splits"]
        if any(x["is_unit"] is not True for x in splits.values()):
            reasons.append("CURRENT_SPLIT_UNSUPPORTED")
        anchor_day, anchor_amount = issuer["ex_date"], issuer["amount"]
        positive_anchor = (issuer["identity"] == {"symbol": "SOXL", "security_identifier": "25459W458",
                                                 "name": "Direxion Daily Semiconductor Bull 3X ETF"}
                           and issuer["visualisation_id"] == 30318166 and issuer["kind"] == "income"
                           and type(anchor_amount) is str and Decimal(anchor_amount) > 0
                           and anchor_day <= day)
        past = {d: amount for d, amount in yahoo["dividend_events"].items() if d <= day}
        latest = max(past) if past else None
        difference = None
        if not positive_anchor or latest != anchor_day:
            reasons.append("LATEST_ISSUER_ANCHOR_UNRECONCILED")
        else:
            with localcontext() as context:
                context.prec = 160
                difference = abs(_decimal_number(Decimal(past[anchor_day]))
                                 - _decimal_number(Decimal(anchor_amount)))
            if difference > Decimal(POLICY_PARAMETERS["anchor_tolerance_usd"]):
                reasons.append("ISSUER_ANCHOR_AMOUNT_CONFLICT")
        target = yahoo["target_dividends"].get(day)
        if target is not None:
            issuer_expiry = _receipt_expiry(issuer["receipt"])
            if anchor_day != day or issuer_expiry is None or cutoff > issuer_expiry:
                reasons.append("TARGET_CASH_AMOUNT_UNRESOLVED")
            elif expiry is not None:
                expiry = min(expiry, issuer_expiry)
        elif anchor_day == day:
            reasons.append("TARGET_CASH_EVENT_CONFLICT")
    except (KeyError, TypeError, ValueError, ArithmeticError):
        _fail("REPORT_CONTENT")
    accepted = not reasons
    amount = anchor_amount if accepted and target is not None else "0" if accepted else None
    cash = dict(status="event_observed" if target is not None else "none_observed" if accepted else "unknown",
                amount_usd=amount)
    split = dict(status="unit_ratio_observed" if splits and accepted else "none_observed" if accepted else "unknown")
    params = dict(POLICY_PARAMETERS)
    provenance = dict(parser_version=VERSION, yahoo_parser_version=YAHOO_VERSION,
                      merger_version=MERGE_VERSION, policy=policy, parameters=params,
                      policy_sha256=_digest(dict(policy=policy, parameters=params)),
                      raw_receipt_authentication="caller_preserved_source_evidence_required")
    sources = {name: dict(normalized_report_sha256=_digest(item),
                         receipts=list(item["receipts"]) if name == "nyse" else [item["receipt"]])
               for name, item in reports.items()}
    if nyse.get("recheck_receipt") is not None:
        sources["nyse"]["receipts"].append(nyse["recheck_receipt"])
    output = dict(version=MERGE_VERSION, policy=policy, symbol="SOXL", day=day, as_of=cutoff.isoformat(),
                  valid_until=expiry.isoformat() if expiry else None, usable_for_paper_context=accepted,
                  cash=cash, split=split, dividends=({day: amount} if target is not None else {}) if accepted else None,
                  splits=({day: "1"} if splits else {}) if accepted else None,
                  anchor_comparison=dict(ex_date=anchor_day, issuer_amount=anchor_amount,
                                         yahoo_amount=past.get(anchor_day),
                                         absolute_difference=str(difference) if difference is not None else None,
                                         exact_match=difference == 0 if difference is not None else False),
                  sources=sources, model_provenance=provenance, evidence_basis="provider_observed_target_day",
                  all_actions_complete=False, future_revisions_possible=True, paper_only=True,
                  runtime_eligible=False, entry_authorized=False,
                  reason="PAPER_ACTIONS_OBSERVATION_ACCEPTED" if accepted else reasons[0], reasons=reasons)
    output["evidence_sha256"] = _digest(output)
    return output


def derive_target_actions(nyse_pages, yahoo_capture, issuer_capture, *, day, as_of,
                          symbol="SOXL", policy=POLICY, nyse_recheck=None):
    """Raw source boundary: verify hashes and parse every source again at this cutoff."""
    nyse = parse_nyse_target_day(nyse_pages, symbol=symbol, day=day, as_of=as_of)
    if len(nyse_pages) > 1:
        if type(nyse_recheck) not in (list, tuple) or len(nyse_recheck) != 2:
            _fail("NYSE_RECHECK_REQUIRED")
        text, rechecked_at, _, record = _capture(*nyse_recheck, as_of)
        _query(record["request_url"], day, 1)
        if record["content_type"].split(";")[0].strip() != "application/json":
            _fail("CONTENT_TYPE")
        try:
            first = _decoder().decode(nyse_pages[0][0].decode("utf-8"))
            repeated = _decoder().decode(text)
        except (ValueError, RecursionError, UnicodeError):
            _fail("JSON")
        if (_canonical(first) != _canonical(repeated)
                or rechecked_at < _time(nyse_pages[-1][1]["received_at"])):
            _fail("NYSE_RECHECK_CHANGED")
        if (rechecked_at - _time(nyse_pages[0][1]["received_at"])).total_seconds() > 60:
            _fail("NYSE_CHAIN_TOO_LONG")
        nyse["recheck_receipt"] = record
    elif nyse_recheck is not None:
        _fail("NYSE_RECHECK_UNEXPECTED")
    for capture in (yahoo_capture, issuer_capture):
        if type(capture) not in (tuple, list) or len(capture) != 2:
            _fail("CAPTURE")
    yahoo = parse_yahoo_target_actions(*yahoo_capture, symbol=symbol, day=day, as_of=as_of)
    issuer = parse_direxion_income_table(*issuer_capture, symbol=symbol, day=day, as_of=as_of)
    return merge_target_actions(nyse, yahoo, issuer, day=day, as_of=as_of, policy=policy)
