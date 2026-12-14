"""Read-only public inputs for the morning job. No account/order endpoints."""

import re
from datetime import date, datetime
from html.parser import HTMLParser

import httpx

from backend.app.broker_runtime import broker_session
from backend.app.config import Settings
from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_disclosures import DartClient, join_universe
from backend.app.korean_discovery import discover_filings
from backend.app.korean_research import KST, instant, source_available
from backend.app.toss import TossClient


def analysis_window(calendar, cutoff):
    """Use the exchange's previous trading session, including every intervening day."""
    cutoff = instant(cutoff.isoformat())
    try:
        current = date.fromisoformat(calendar["today"]["date"])
        previous = date.fromisoformat(calendar["previousBusinessDay"]["date"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("PREVIOUS_TRADING_DAY_REQUIRED") from None
    gap = (current - previous).days
    if current != cutoff.date() or gap < 1:
        raise ValueError("INVALID_TRADING_DAY_WINDOW")
    # Keep two weeks of background risk evidence, expanding for longer closures.
    # Refuse an unsupported window instead of silently dropping the oldest days.
    if gap > 90:
        raise ValueError("DISCLOSURE_WINDOW_EXCEEDS_SUPPORTED_RANGE")
    return {"start_date": previous.isoformat(), "information_cutoff": cutoff.isoformat(),
            "intervening_closed_days": gap - 1, "lookback_days": max(14, gap),
            "basis": "PREVIOUS_EXCHANGE_TRADING_DAY_INCLUSIVE"}


def filings_in_window(scan, window):
    start = date.fromisoformat(window["start_date"])
    cutoff = instant(window["information_cutoff"])
    return [row for row in scan["all_filings"]
            if start <= instant(row["published_at"]).date() <= cutoff.date()
            and instant(row["published_at"]) <= cutoff]


class DailyTimes(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.parts, self.receipt, self.inside, self.total = {}, [], None, False, None

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "input" and attr.get("name") == "totalCnt":
            self.total = int(attr["value"])
        if tag == "tr":
            self.inside, self.parts, self.receipt = True, [], None
        if self.inside and tag == "a":
            match = re.search(r"rcpNo=([0-9]{14})", attr.get("href", ""))
            if match:
                self.receipt = match[1]

    def handle_data(self, data):
        if self.inside:
            self.parts.append(data.strip())

    def handle_endtag(self, tag):
        if tag == "tr" and self.inside:
            if self.receipt:
                match = re.search(r"\b([0-2][0-9]:[0-5][0-9])\b", " ".join(self.parts))
                if not match or self.receipt in self.rows:
                    raise ValueError("DART_TIME_TABLE_INVALID")
                self.rows[self.receipt] = match[1]
            self.inside = False


async def morning_filings(client, universe, cutoff, directory):
    """Join exact public table times to API identifiers. Date alone is insufficient."""
    raw, times = [], {}
    async with httpx.AsyncClient(timeout=25, follow_redirects=False) as http:
        for market in ("Y", "K"):
            market_times, expected = {}, None
            for table_page in range(1, 51):
                response = await http.get(f"https://dart.fss.or.kr/dsac001/main{market}.do", params={
                    "selectDate": cutoff.strftime("%Y.%m.%d"), "mdayCnt": 0,
                    "maxResults": 100, "currentPage": table_page})
                response.raise_for_status()
                parser = DailyTimes()
                parser.feed(response.text)
                if (parser.total is None or (expected is not None and expected != parser.total)
                        or set(market_times).intersection(parser.rows)):
                    raise ValueError("DART_MORNING_TABLE_CHANGED")
                expected = parser.total
                market_times.update(parser.rows)
                (directory / f"morning-{market}-{table_page}.html").write_text(response.text)
                if len(market_times) >= expected:
                    break
            if len(market_times) != expected:
                raise ValueError("DART_MORNING_TABLE_INCOMPLETE")
            times.update(market_times)
            for page in range(1, 201):
                result = await client.read("list.json", {"bgn_de": cutoff.strftime("%Y%m%d"),
                    "end_de": cutoff.strftime("%Y%m%d"), "corp_cls": market, "page_count": 100,
                    "page_no": page, "last_reprt_at": "N"})
                raw.extend(result["list"])
                if page >= int(result.get("total_page", 0)):
                    break
            else:
                raise ValueError("DART_MORNING_API_INCOMPLETE")
    rows = join_universe({"disclosures": raw}, universe)["leads"]
    for row in rows:
        if row["rcept_no"] in times:
            row["published_at"] = cutoff.date().isoformat() + "T" + times[row["rcept_no"]] + ":00+09:00"
            row["timestamp_source"] = "DART market daily publication table"
    return rows


async def collect_discovery(root, universe, cutoff, directory, *, window):
    keyfile = root / "data/opendart/credentials.json"
    if keyfile.is_symlink() or keyfile.stat().st_mode & 0o077:
        raise ValueError("PRIVATE_DART_KEY_REQUIRED")
    client = DartClient(read_json(keyfile, 2000)["api_key"])
    try:
        prior = join_universe(await client.disclosures(decision_at=cutoff, days=window["lookback_days"]), universe)
        today = await morning_filings(client, universe, cutoff, directory)
        scan = discover_filings(prior["leads"] + today, information_cutoff=cutoff.isoformat())
        scan["analysis_window"] = window
        write_private_json(directory / "discovery.json", scan)
        return scan
    finally:
        await client.close()


async def market_calendar(day, *, runtime=None):
    settings = Settings()
    if not settings.dry_run or settings.data_source != "toss":
        raise ValueError("READ_ONLY_CONFIGURATION_REQUIRED")
    async with broker_session(settings, runtime=runtime, client_factory=TossClient,
                              priority="foreground", operation_timeout=120) as client:
        result = await client.get("market-calendar/KR", {"date": day.isoformat()})
        if result.get("today", {}).get("date") != day.isoformat():
            raise ValueError("CALENDAR_DATE_MISMATCH")
        return result


async def enrich_originals(root, scan, codes, cutoff, directory):
    client = DartClient(read_json(root / "data/opendart/credentials.json", 2000)["api_key"])
    packets = []
    try:
        for code in codes:
            rows = [r for r in scan["all_filings"] if r["code"] == code]
            relevant = [r for r in rows if r["catalyst_review"] or r["risk_review"]
                        or r["rcept_no"] in scan.get("screening_receipts", [])]
            relevant.sort(key=lambda r: r["published_at"], reverse=True)
            packet = {"code": code, "filings": rows, "originals": [], "failures": [], "financials": []}
            # Every filing selected by the full screen is required. The eight-file
            # budget applies only to additional background, not current catalysts/risks.
            required = [r for r in relevant if r['rcept_no'] in scan.get('screening_receipts', [])]
            background = [r for r in relevant if r not in required]
            chosen = required + background[:max(0, 8 - len(required))]
            for row in chosen:
                receipt = row["rcept_no"]
                cache = root / "data/briefings/research/disclosure-originals" / f"{receipt}.json"
                try:
                    if not cache.exists():
                        write_private_json(cache, await client.document(receipt))
                    original = read_json(cache, 20_000_000)
                    if original.get("rcept_no") != receipt:
                        raise ValueError("ORIGINAL_RECEIPT_MISMATCH")
                    content = "\n".join(d["text"] for d in original["documents"])
                    if len(content) > 45_000:
                        raise ValueError("ORIGINAL_TOO_LARGE_FOR_REVIEW")
                    evidence = {**row, "text": content, "captured_at": original["captured_at"],
                                "archive_sha256": original["archive_sha256"]}
                    if not source_available(evidence, datetime.now(KST)):
                        raise ValueError("ORIGINAL_TIMESTAMP_INVALID")
                    packet["originals"].append(evidence)
                except Exception:
                    packet["failures"].append(receipt)
            packet["omitted_originals"] = len(relevant) - len(chosen)
            # Use the most recent regular period expected to be available, with explicit fallback.
            periods = [(cutoff.year, r) for month, r in ((11, "11014"), (8, "11012"), (5, "11013"))
                       if cutoff.month > month or (cutoff.month == month and cutoff.day >= 16)]
            periods.append((cutoff.year - 1, "11011"))
            if not rows:
                packet["financial_error"] = "CORP_CODE_UNAVAILABLE_FOR_NEWS_ONLY_CANDIDATE"
            for year, report in (periods if rows else []):
                try:
                    financial = await client.financial_statements(rows[0]["corp_code"], year, report)
                    basis = "CFS"
                    if not financial["accounts"]:
                        financial = await client.financial_statements(rows[0]["corp_code"], year, report,
                                                                     consolidated=False)
                        basis = "OFS"
                    accounts = financial["accounts"]
                    if not accounts:
                        continue
                    # No historical snapshots claimed: these are current API accounts.
                    keys = ("rcept_no", "bsns_year", "reprt_code", "sj_div", "account_id", "account_nm",
                            "thstrm_nm", "thstrm_amount", "thstrm_add_amount", "frmtrm_nm",
                            "frmtrm_amount", "frmtrm_add_amount", "currency")
                    packet["financials"] = [{k: a.get(k) for k in keys} for a in accounts
                                             if a.get("sj_div") in ("BS", "CIS", "IS", "CF")]
                    packet["financial_period"] = {"year": year, "report_code": report,
                                                   "captured_at": financial["captured_at"], "basis": basis}
                    break
                except Exception:
                    packet["financial_error"] = "FINANCIALS_UNAVAILABLE"
                    break
            packets.append(packet)
        write_private_json(directory / "company-evidence.json", {"packets": packets})
        return packets
    finally:
        await client.close()


def validate_cutoff(cutoff, now):
    if instant(cutoff) > now:
        raise ValueError("FUTURE_INFORMATION_CUTOFF")
    if instant(cutoff).date() != now.date():
        raise ValueError("SAME_DAY_RUN_REQUIRED")
