"""SEC market-wide filing discovery, original documents and comparable XBRL facts."""

import asyncio
import gzip
import hashlib
import json
import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_news import VOID, xml_root
from backend.app.korean_research import KST, instant
from backend.app.us_research_coverage import canonical_symbol
from backend.app.us_security_registry import verified_securities
from backend.app.us_sources import fetch

NY = ZoneInfo("America/New_York")
USER_AGENT = "StockAssistantResearch/1.0 (personal equity research)"
FORMS = {
    "8-K",
    "8-K/A",
    "6-K",
    "6-K/A",
    "10-Q",
    "10-Q/A",
    "10-K",
    "10-K/A",
    "20-F",
    "20-F/A",
    "40-F",
    "40-F/A",
    "S-1",
    "S-1/A",
    "S-3",
    "S-3/A",
    "424B5",
    "S-4",
    "S-4/A",
    "SC 13D",
    "SC 13D/A",
    "SCHEDULE 13D",
    "SCHEDULE 13D/A",
    "NT 10-K",
    "NT 10-Q",
}
NS = {"a": "http://www.w3.org/2005/Atom"}


class FilingText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.parts = [], []

    def handle_starttag(self, tag, attrs):
        if tag not in VOID:
            self.stack.append((tag, tag in {"script", "style", "ix:hidden", "head"}))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                self.stack = self.stack[:i]
                break

    def handle_data(self, data):
        if not any(hidden for _, hidden in self.stack) and data.strip():
            self.parts.append(data.strip())


def ticker_mapping(payload, universe):
    if payload.get("fields") != ["cik", "name", "ticker", "exchange"]:
        raise ValueError("SEC_MAPPING_SCHEMA_CHANGED")
    result = defaultdict(list)
    for cik, name, ticker, exchange in payload["data"]:
        symbol = canonical_symbol(ticker, universe)
        if symbol and str(cik).isdigit():
            result[str(int(cik))].append(symbol)
    return dict(result)


def index_filings(raw, mapping, start, end):
    rows = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        parts = line.split("|")
        if len(parts) != 5 or not parts[0].isdigit():
            continue
        cik, company, form, stamp, path = parts
        cik = str(int(cik))
        if cik not in mapping or form not in FORMS:
            continue
        filed = date.fromisoformat(stamp)
        match = re.fullmatch(r"edgar/data/(\d+)/(\d{10}-\d{2}-\d{6})\.txt", path)
        if not match or match[1] != cik or not start <= filed <= end:
            continue
        rows.append(
            {
                "cik": cik,
                "symbols": mapping[cik],
                "company": company,
                "form": form,
                "accession": match[2],
                "filing_date": filed.isoformat(),
                "url": "https://www.sec.gov/Archives/" + path,
            }
        )
    return rows


def atom_filings(raw, mapping, cutoff):
    rows, earliest = [], None
    for entry in xml_root(raw).findall("a:entry", NS):
        published = instant(entry.findtext("a:updated", "", NS))
        earliest = min(earliest, published) if earliest else published
        form = entry.find("a:category", NS).get("term")
        href = entry.find("a:link", NS).get("href")
        match = re.fullmatch(
            r"https://www.sec.gov/Archives/edgar/data/(\d+)/\d+/(\d{10}-\d{2}-\d{6})-index\.htm[l]?", href
        )
        if not match or form not in FORMS or published > cutoff:
            continue
        cik, accession = match.groups()
        if cik in mapping:
            rows.append(
                {
                    "cik": cik,
                    "symbols": mapping[cik],
                    "form": form,
                    "accession": accession,
                    "filing_date": published.astimezone(NY).date().isoformat(),
                    "published_at": published.isoformat(),
                    "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession}.txt",
                }
            )
    return rows, earliest


def filing_original(raw, filing, cutoff):
    text = raw.decode("utf-8", errors="replace")
    acceptance = re.search(r"<ACCEPTANCE-DATETIME>(\d{14})", text)
    if not acceptance:
        raise ValueError("SEC_ACCEPTANCE_TIME_REQUIRED")
    stamp = datetime.strptime(acceptance[1], "%Y%m%d%H%M%S").replace(tzinfo=NY)
    if stamp > cutoff:
        raise ValueError("SEC_AFTER_CUTOFF")
    # Issuer accession and CIK come from SEC's index, not a model-supplied URL.
    documents = []
    for part in re.findall(r"<DOCUMENT>(.*?)</DOCUMENT>", text, re.S | re.I):
        kind = re.search(r"<TYPE>([^\r\n<]+)", part)
        body = re.search(r"<TEXT>(.*?)</TEXT>", part, re.S | re.I)
        if not kind or not body:
            continue
        kind = kind[1].strip()
        if kind != filing["form"] and not kind.startswith("EX-99"):
            continue
        parser = FilingText()
        parser.feed(body[1])
        content = re.sub(r"\s+", " ", " ".join(parser.parts)).strip()
        if content:
            documents.append((kind, content))
    if not documents:
        raise ValueError("SEC_ORIGINAL_BODY_REQUIRED")
    complete = "\n\n".join(f"[{kind}] {content}" for kind, content in documents)
    # Preserve the downloaded submission separately; disclose model-input truncation.
    excerpt = complete[:100_000]
    return {
        "id": "sec-" + filing["accession"],
        "url": filing["url"],
        "title": f"{filing.get('company', '')} {filing['form']} {filing['filing_date']}",
        "published_at": stamp.isoformat(),
        "captured_at": datetime.now(KST).isoformat(),
        "modified_at": None,
        "source": "SEC EDGAR",
        "kind": "sec_filing",
        "symbols": filing["symbols"],
        "form": filing["form"],
        "accession": filing["accession"],
        "cik": filing["cik"],
        "text": excerpt,
        "sha256": hashlib.sha256(excerpt.encode()).hexdigest(),
        "raw_sha256": hashlib.sha256(raw).hexdigest(),
        "original_characters": len(complete),
        "truncated": len(complete) > len(excerpt),
    }


async def collect_sec(root, universe, start, cutoff, *, http=None, max_originals=None):
    if http is None:
        async with httpx.AsyncClient(
            timeout=20, follow_redirects=False, headers={"User-Agent": USER_AGENT}
        ) as client:
            return await collect_sec(root, universe, start, cutoff, http=client, max_originals=max_originals)
    archive = root / "data/briefings/us/sec"
    failures, rows, index_days = [], {}, []
    raw, _ = await fetch(http, "https://www.sec.gov/files/company_tickers_exchange.json")
    payload = json.loads(raw)
    mapping = ticker_mapping(payload, universe)
    names = {str(int(r[0])): r[1] for r in payload["data"] if str(r[0]).isdigit()}
    try:
        extra, _ = await fetch(http, "https://www.sec.gov/files/company_tickers.json")
        supplement = json.loads(extra)
        known = {s for ss in mapping.values() for s in ss}
        for item in supplement.values():
            symbol = canonical_symbol(item["ticker"], universe)
            cik = str(int(item["cik_str"]))
            if symbol and symbol not in known:
                mapping.setdefault(cik, []).append(symbol)
                known.add(symbol)
                names[cik] = item["title"]
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        failures.append({"stage": "mapping_supplement", "error": type(exc).__name__})
    verified = verified_securities(universe, cutoff)
    for symbol, item in verified.items():
        if item.get("cik"):
            cik = item["cik"]
            # Preserve correct historical issuer identity even after exchange delisting.
            for other_cik in list(mapping):
                if other_cik != cik and symbol in mapping[other_cik]:
                    mapping[other_cik].remove(symbol)
            if symbol not in mapping.setdefault(cik, []):
                mapping[cik].append(symbol)
            names[cik] = item["name"]
    mapping = {cik: symbols for cik, symbols in mapping.items() if symbols}
    write_private_json(archive / "security-verification.json", verified)
    write_private_json(archive / "company-names.json", names)
    write_private_json(archive / "mapping.json", mapping)
    day = start.astimezone(NY).date()
    current = cutoff.astimezone(NY).date()
    if (current - day).days > 14:
        raise ValueError("SEC_INDEX_WINDOW_TOO_LONG")
    while day < current:
        if day.weekday() < 5:
            quarter = (day.month - 1) // 3 + 1
            url = f"https://www.sec.gov/Archives/edgar/daily-index/{day.year}/QTR{quarter}/master.{day:%Y%m%d}.idx"
            try:
                await asyncio.sleep(0.15)
                body, _ = await fetch(http, url)
                for row in index_filings(body, mapping, day, day):
                    rows[row["accession"]] = row
                index_days.append(day.isoformat())
            except (httpx.HTTPError, ValueError) as exc:
                failures.append(
                    {"stage": "daily_index", "date": day.isoformat(), "error": type(exc).__name__}
                )
        day += timedelta(days=1)
    feed_complete = False
    seen_pages = set()
    for offset in range(0, 100_000, 100):
        try:
            await asyncio.sleep(0.15)
            url = "https://www.sec.gov/cgi-bin/browse-edgar?" + urlencode(
                {"action": "getcurrent", "owner": "exclude", "count": 100, "start": offset, "output": "atom"}
            )
            body, _ = await fetch(http, url)
            page_hash = hashlib.sha256(body).hexdigest()
            if page_hash in seen_pages:
                raise ValueError("SEC_FEED_REPEATED_PAGE")
            seen_pages.add(page_hash)
            current_rows, earliest = atom_filings(body, mapping, cutoff)
            for row in current_rows:
                if instant(row["published_at"]) >= start:
                    rows[row["accession"]] = row
            # Yesterday is covered by complete daily indexes. Only page through today's feed.
            if earliest is None or earliest.astimezone(NY).date() < current:
                feed_complete = True
                break
        except (httpx.HTTPError, ValueError) as exc:
            failures.append({"stage": "current_feed", "error": type(exc).__name__})
            break
    # Preserve discovered filings before downloading originals, including across cancellation.
    for row in rows.values():
        path = archive / "discovered" / row["filing_date"] / (row["accession"] + ".json")
        try:
            previous = read_json(path)
            if previous.get("last_attempt_at"):
                row["last_attempt_at"] = previous["last_attempt_at"]
        except (OSError, ValueError, TypeError):
            pass
        write_private_json(path, row)
    for path in (archive / "discovered").glob("*/*.json"):
        if not start.astimezone(NY).date().isoformat() <= path.parent.name <= current.isoformat():
            continue
        try:
            row = read_json(path)
            if row["cik"] in mapping and row["accession"] not in rows:
                rows[row["accession"]] = {**row, "symbols": mapping[row["cik"]]}
        except (OSError, ValueError, TypeError, KeyError):
            failures.append({"stage": "discovery_cache", "file": path.name})
    write_private_json(
        archive / "pending-originals.json", {"status": "COLLECTING", "filings": list(rows.values())}
    )
    ordered = sorted(rows.values(), key=lambda r: (r["filing_date"], r["accession"]), reverse=True)
    ordered.sort(key=lambda r: r.get("last_attempt_at", ""))
    # Round-robin companies, so one prolific filer cannot consume the collection budget.
    by_company = defaultdict(list)
    for row in ordered:
        by_company[row["cik"]].append(row)
    balanced = []
    while any(by_company.values()):
        for group in by_company.values():
            if group:
                balanced.append(group.pop(0))
    articles, pending_originals = [], []
    attempts = 0
    for row in balanced:
        path = archive / row["filing_date"] / (row["accession"] + ".json")
        try:
            article = None
            if path.exists():
                try:
                    cached = read_json(path)
                    if (
                        cached.get("accession") == row["accession"]
                        and cached.get("cik") == row["cik"]
                        and hashlib.sha256(cached["text"].encode()).hexdigest() == cached.get("sha256")
                    ):
                        article = {**cached, "symbols": row["symbols"]}
                except (OSError, ValueError, TypeError, KeyError):
                    pass
            if article is None:
                if max_originals is not None and attempts >= max_originals:
                    pending_originals.append(row)
                    continue
                attempts += 1
                row["last_attempt_at"] = datetime.now(KST).isoformat()
                write_private_json(
                    archive / "discovered" / row["filing_date"] / (row["accession"] + ".json"), row
                )
                await asyncio.sleep(0.15)
                try:
                    body, _ = await fetch(http, row["url"], limit=12_000_000)
                    article = filing_original(body, row, cutoff)
                except ValueError as exc:
                    if str(exc) != "US_SOURCE_TOO_LARGE":
                        raise
                    article, body = await filing_document_bundle(http, row, cutoff)
                write_private_json(path, article)
                suffix = (
                    ".bundle.json.gz" if article.get("raw_format") == "DOCUMENT_BUNDLE_JSON" else ".txt.gz"
                )
                path.with_suffix(suffix).write_bytes(gzip.compress(body))
            if start <= instant(article["published_at"]) <= cutoff:
                articles.append(article)
        except (httpx.HTTPError, ValueError, OSError, TypeError, KeyError) as exc:
            pending_originals.append(row)
            failures.append(
                {
                    "stage": "original",
                    "accession": row["accession"],
                    "symbols": row["symbols"],
                    "error": type(exc).__name__,
                }
            )
    result = {
        "mapped_symbols": len({s for ss in mapping.values() for s in ss}),
        "index_days": index_days,
        "current_feed_complete": feed_complete,
        "filing_count": len(rows),
        "company_count": len({r["cik"] for r in rows.values()}),
        "original_count": len(articles),
        "omitted_originals": len(pending_originals),
        "pending_symbols": sorted({s for r in pending_originals for s in r["symbols"]}),
        "unmapped_symbols": sorted(set(universe) - {s for ss in mapping.values() for s in ss} - set(verified)),
        "verified_securities": verified,
        "non_sec_symbols": sorted(s for s, item in verified.items() if item["status"] == "BANK_REGULATOR"),
        "failures": failures,
        "collected_at": datetime.now(KST).isoformat(),
    }
    write_private_json(
        archive / "pending-originals.json",
        {"status": "PENDING" if pending_originals else "COMPLETE", "filings": pending_originals},
    )
    write_private_json(archive / "last-collection.json", result)
    return articles, mapping, result


TAGS = {
    "revenue": [
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
    ],
    "operating_profit": ["OperatingIncomeLoss"],
    "net_income": ["NetIncomeLoss", "ProfitLoss"],
    "operating_cashflow": ["NetCashProvidedByUsedInOperatingActivities"],
    "cash": ["CashAndCashEquivalentsAtCarryingValue"],
    "assets": ["Assets"],
    "liabilities": ["Liabilities"],
    "equity": [
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ],
}
DURATION = {"revenue", "operating_profit", "net_income", "operating_cashflow"}


def normalize_financials(payload, cutoff):
    """Compare exact-duration fiscal periods, with provenance, no quarterly/YTD mixing."""
    facts = payload.get("facts", {}).get("us-gaap", {})
    today = cutoff.astimezone(NY).date()
    metrics = {}
    for name, tags in TAGS.items():
        candidates = []
        for tag in tags:
            for fact in facts.get(tag, {}).get("units", {}).get("USD", []):
                try:
                    # Filed date has no publication time; same-day facts are withheld.
                    filed, end = date.fromisoformat(fact["filed"]), date.fromisoformat(fact["end"])
                    value = float(fact["val"])
                    if (
                        filed >= today
                        or end >= today
                        or (today - end).days > 550
                        or isinstance(fact["val"], bool)
                        or not math.isfinite(value)
                        or fact.get("form") not in ("10-Q", "10-K", "10-Q/A", "10-K/A")
                    ):
                        continue
                    row = {
                        "value": value,
                        "currency": "USD",
                        "end": end.isoformat(),
                        "filed": filed.isoformat(),
                        "accession": fact["accn"],
                        "tag": tag,
                    }
                    if name in DURATION:
                        begin = date.fromisoformat(fact["start"])
                        days = (end - begin).days + 1
                        if not 60 <= days <= 380:
                            continue
                        row.update(start=begin.isoformat(), days=days)
                    candidates.append(row)
                except (KeyError, TypeError, ValueError):
                    continue
        if not candidates:
            continue
        # Prefer the first supported tag at the latest end date and shortest available period.
        latest_end = max(r["end"] for r in candidates)
        current_rows = [r for r in candidates if r["end"] == latest_end]
        current = sorted(
            current_rows,
            key=lambda r: (
                r.get("days", 0),
                tags.index(r["tag"]),
                -date.fromisoformat(r["filed"]).toordinal(),
            ),
        )[0]
        metric = {"current": current}
        if name in DURATION:
            comparable = [
                r
                for r in candidates
                if r["tag"] == current["tag"]
                and 350 <= (date.fromisoformat(current["end"]) - date.fromisoformat(r["end"])).days <= 380
                and abs(r["days"] - current["days"]) <= 7
            ]
            if comparable:
                previous = max(comparable, key=lambda r: (r["end"], r["filed"]))
                metric["previous"] = previous
                if previous["value"] > 0:
                    metric["yoy_pct"] = round((current["value"] / previous["value"] - 1) * 100, 2)
        metrics[name] = metric
    # Freshness is a separate requirement; stale statements cannot receive finance points.
    fresh = {
        k: v for k, v in metrics.items() if (today - date.fromisoformat(v["current"]["end"])).days <= 200
    }
    return {
        "source": "SEC companyfacts · US-GAAP/USD",
        "cik": str(payload.get("cik", "")),
        "metrics": fresh,
        "missing": [k for k in TAGS if k not in fresh],
        "captured_at": datetime.now(KST).isoformat(),
        "limitations": "회사 공시 기본 계정이며 감사 의견·전체 주석·가치평가 검증은 별도. 당일 제출분은 공개 시각 미확인으로 제외.",
    }


async def collect_financials(root, symbols, mapping, cutoff):
    by_symbol = {s: cik for cik, ss in mapping.items() for s in ss}
    result = {}
    async with httpx.AsyncClient(
        timeout=25, follow_redirects=False, headers={"User-Agent": USER_AGENT}
    ) as http:
        for symbol in symbols:
            cik = by_symbol.get(symbol)
            if not cik:
                try:
                    bank = read_json(root / "data/briefings/us/banks" / symbol / "context.json", limit=20_000_000)
                    if not 0 <= (cutoff - instant(bank["checked_at"])).total_seconds() <= 86400:
                        raise ValueError("BANK_CONTEXT_STALE")
                    documents = sorted(bank["source_documents"], key=lambda a: a.get("publication_date") or "", reverse=True)
                    result[symbol] = {
                        **bank,
                        "source_documents": [{**a, "text": a["text"][:5000]} for a in documents[:4]],
                        "context_excerpt_only": True,
                        "archived_document_count": len(documents),
                    }
                except (OSError, ValueError, KeyError, TypeError):
                    result[symbol] = {"metrics": {}, "error": "FINANCIAL_SOURCE_UNAVAILABLE"}
                continue
            try:
                await asyncio.sleep(0.2)
                raw, _ = await fetch(
                    http,
                    f"https://data.sec.gov/api/xbrl/companyfacts/CIK{int(cik):010d}.json",
                    limit=15_000_000,
                )
                payload = json.loads(raw)
                if str(payload.get("cik")) != str(int(cik)):
                    raise ValueError("SEC_FINANCIAL_CIK_MISMATCH")
                facts = normalize_financials(payload, cutoff)
                archive = root / "data/briefings/us/financials" / cutoff.astimezone(NY).date().isoformat()
                write_private_json(archive / (symbol + ".json"), facts)
                (archive / (symbol + "-raw.json.gz")).write_bytes(gzip.compress(raw))
                result[symbol] = facts
            except (httpx.HTTPError, ValueError, OSError) as exc:
                result[symbol] = {"metrics": {}, "error": type(exc).__name__}
    return result


class FilingIndex(HTMLParser):
    """SEC filing document table; do not infer document URLs from model output."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text, self.rows, self.cells, self.cell, self.href = [], [], None, None, None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self.cells, self.href = [], None
        elif tag == "td" and self.cells is not None:
            self.cell = []
        elif tag == "a" and self.cell is not None and not self.href:
            self.href = attrs.get("href")

    def handle_data(self, data):
        if data.strip():
            self.text.append(data.strip())
            if self.cell is not None:
                self.cell.append(data.strip())

    def handle_endtag(self, tag):
        if tag == "td" and self.cell is not None:
            self.cells.append(" ".join(self.cell))
            self.cell = None
        if tag == "tr" and self.cells is not None:
            self.rows.append((self.cells, self.href))
            self.cells, self.cell, self.href = None, None, None


async def filing_document_bundle(http, filing, cutoff):
    """Large SGML packages often contain encoded graphics; fetch primary text and EX-99 separately."""
    from urllib.parse import parse_qs, urljoin, urlsplit

    folder = f"/Archives/edgar/data/{filing['cik']}/{filing['accession'].replace('-', '')}/"
    index_url = "https://www.sec.gov" + folder + filing["accession"] + "-index.html"
    index, _ = await fetch(http, index_url)
    parser = FilingIndex()
    parser.feed(index.decode("utf-8", errors="replace"))
    accepted = re.search(r"\bAccepted\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})", " ".join(parser.text))
    if not accepted:
        raise ValueError("SEC_ACCEPTANCE_TIME_REQUIRED")
    stamp = datetime.fromisoformat(accepted[1] + "T" + accepted[2]).replace(tzinfo=NY)
    if stamp > cutoff:
        raise ValueError("SEC_AFTER_CUTOFF")
    documents = []
    for cells, href in parser.rows:
        if len(cells) < 4 or not href or (cells[3] != filing["form"] and not cells[3].startswith("EX-99")):
            continue
        url = urlsplit(urljoin(index_url, href))
        doc_path = parse_qs(url.query).get("doc", [url.path])[0]
        if (
            url.scheme != "https"
            or url.netloc != "www.sec.gov"
            or not doc_path.startswith(folder)
            or ".." in doc_path
        ):
            raise ValueError("SEC_DOCUMENT_URL_INVALID")
        target = "https://www.sec.gov" + doc_path
        if any(d["url"] == target for d in documents):
            continue
        await asyncio.sleep(0.15)
        raw, _ = await fetch(http, target, limit=20_000_000)
        if raw.startswith(b"%PDF"):
            raise ValueError("SEC_DOCUMENT_FORMAT_UNSUPPORTED")
        documents.append(
            {
                "type": cells[3],
                "url": target,
                "text": raw.decode("utf-8", errors="replace"),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
    if not any(d["type"] == filing["form"] for d in documents):
        raise ValueError("SEC_PRIMARY_DOCUMENT_REQUIRED")
    # Reuse the same body/time parser; archive and identify the actual document bundle separately.
    wrapper = (
        "<ACCEPTANCE-DATETIME>"
        + stamp.strftime("%Y%m%d%H%M%S")
        + "\n"
        + "".join(f"<DOCUMENT><TYPE>{d['type']}\n<TEXT>{d['text']}</TEXT></DOCUMENT>" for d in documents)
    )
    article = filing_original(wrapper.encode(), filing, cutoff)
    bundle = json.dumps(
        {"index_url": index_url, "index_sha256": hashlib.sha256(index).hexdigest(), "documents": documents},
        ensure_ascii=False,
    ).encode()
    article.update(
        raw_sha256=hashlib.sha256(bundle).hexdigest(),
        raw_format="DOCUMENT_BUNDLE_JSON",
        document_urls=[d["url"] for d in documents],
    )
    return article, bundle
