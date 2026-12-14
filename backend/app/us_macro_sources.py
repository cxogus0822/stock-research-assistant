"""Official macro releases have their own collection budget and dated evidence archive."""

import asyncio
import hashlib
import re
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from xml.etree.ElementTree import ParseError
from zoneinfo import ZoneInfo

import httpx

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_news import xml_root
from backend.app.korean_research import KST, instant
from backend.app.us_sec import FilingText
from backend.app.us_sources import OriginalText, fetch, safe_url

LOOKBACK_DAYS = 60
SOURCE_TIMEOUT = 65
SOURCES = (
    ("fed_monetary", "연준 통화정책", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
    ("fed_speeches", "연준 연설·증언", "https://www.federalreserve.gov/feeds/speeches_and_testimony.xml"),
    ("bls_cpi", "BLS 소비자물가", "https://www.bls.gov/feed/cpi.rss"),
    ("bls_jobs", "BLS 고용", "https://www.bls.gov/feed/empsit.rss"),
    ("bls_ppi", "BLS 생산자물가", "https://www.bls.gov/feed/ppi.rss"),
    ("bls_jolts", "BLS 구인·이직", "https://www.bls.gov/feed/jolts.rss"),
    ("bea", "BEA 경제지표", "https://apps.bea.gov/rss/rss.xml"),
)


def plain(value):
    parser = FilingText()
    parser.feed(value)
    return re.sub(r"\s+", " ", " ".join(parser.parts)).strip()


def feed_time(value):
    try:
        stamp = instant(value)
    except ValueError:
        stamp = parsedate_to_datetime(value)
    if stamp.tzinfo is None:
        raise ValueError("US_MACRO_TIMEZONE_REQUIRED")
    return stamp


class BeaLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = set()

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href", "")
        if tag == "a" and re.match(r"/news/\d{4}/(?:gdp-|personal-income-and-outlays-|us-international-trade-goods-and-services-)", href):
            self.links.add(safe_url(urljoin("https://www.bea.gov", href)))


def bea_release(raw, url, source, cutoff):
    html = raw.decode("utf-8-sig", errors="replace")
    title = next((plain(t) for t in re.findall(r"<h1\b[^>]*>(.*?)</h1>", html, re.S | re.I)
                  if re.search(r"Personal Income and Outlays|\bGDP\b|Gross Domestic Product|U.S. International Trade", plain(t))), "")
    embargo = re.search(
        r"EMBARGOED UNTIL RELEASE AT (\d{1,2}):(\d{2}) ([ap])\.m\. (E[DS]T), \w+, (\w+ \d{1,2}, \d{4})",
        plain(html), re.I,
    )
    if not title or not embargo:
        raise ValueError("US_MACRO_BEA_RELEASE_METADATA_INVALID")
    hour = int(embargo[1]) % 12 + (12 if embargo[3].lower() == "p" else 0)
    published = datetime.strptime(embargo[5], "%B %d, %Y").replace(
        hour=hour, minute=int(embargo[2]), tzinfo=ZoneInfo("America/New_York")
    )
    if published.tzname() != embargo[4].upper():
        raise ValueError("US_MACRO_BEA_TIMEZONE_INVALID")
    if not cutoff - timedelta(days=LOOKBACK_DAYS) <= published <= cutoff:
        return None
    topic = "bea_pce" if "Personal Income and Outlays" in title else "bea_gdp" if (
        "GDP" in title or "Gross Domestic Product" in title
    ) else "bea_trade"
    return {"id": "macro-" + hashlib.sha256(url.encode()).hexdigest()[:24],
            "url": url, "title": title[:350], "published_at": published.isoformat(),
            "modified_at": published.isoformat(), "source": source[1], "source_key": source[0],
            "kind": "policy", "topic": topic, "symbols": [], "feed_summary": "",
            "discovery_url": "https://www.bea.gov/news/glance"}


def official_items(raw, source, cutoff):
    """BLS publishes Atom even though its feed URL ends in .rss."""
    try:
        root = xml_root(raw)
    except ParseError as exc:
        raise ValueError("US_MACRO_FEED_XML_INVALID") from exc
    atom = "{http://www.w3.org/2005/Atom}"
    if root.tag == atom + "feed":
        entries, ns = root.findall(atom + "entry"), atom
    elif root.tag == "rss" and root.find("channel") is not None:
        entries, ns = root.findall("./channel/item"), ""
    else:
        raise ValueError("US_MACRO_FEED_SCHEMA_INVALID")
    if not entries:
        raise ValueError("US_MACRO_FEED_EMPTY")
    found, invalid = [], 0
    for entry in entries:
        try:
            published = feed_time(entry.findtext(ns + "published" if ns else "pubDate", ""))
            modified = feed_time(entry.findtext(ns + "updated", published.isoformat())) if ns else published
            if max(published, modified) > cutoff or published < cutoff - timedelta(days=LOOKBACK_DAYS):
                continue
            if ns:
                link = next(e for e in entry.findall(ns + "link") if e.get("rel", "alternate") == "alternate")
                url = safe_url(link.get("href", ""))
            else:
                url = safe_url(entry.findtext("link", "").strip())
            expected = {"www.bea.gov", "bea.gov", "apps.bea.gov"} if source[0] == "bea" else {urlsplit(source[2]).hostname}
            if urlsplit(url).hostname not in expected:
                raise ValueError("US_MACRO_SOURCE_HOST_INVALID")
            title = plain(entry.findtext(ns + "title", ""))
            if not title:
                raise ValueError("US_MACRO_TITLE_MISSING")
            summary = plain(entry.findtext(ns + "content" if ns else "description", ""))
            topic = source[0]
            if topic == "bea":
                topic += "_pce" if "Personal Income and Outlays" in title else "_gdp" if (
                    "GDP" in title or "Gross Domestic Product" in title
                ) else "_trade" if "International Trade in Goods" in title else "_other"
            if topic == "fed_monetary" and "FOMC statement" in title:
                topic = "fed_rate_decision"
            found.append({
                "id": "macro-" + hashlib.sha256(url.encode()).hexdigest()[:24],
                "url": url, "title": title[:350], "published_at": published.isoformat(),
                "modified_at": modified.isoformat(), "source": source[1], "source_key": source[0],
                "kind": "policy", "topic": topic, "symbols": [], "feed_summary": summary,
            })
        except (ValueError, TypeError, OverflowError, StopIteration):
            invalid += 1
    return found, invalid


def error_code(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP_{exc.response.status_code}"
    if isinstance(exc, ValueError) and str(exc).startswith("US_"):
        return str(exc)[:100]
    return type(exc).__name__


async def fetch_retry(http, url):
    for attempt in range(3):
        try:
            return await fetch(http, url)
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code not in (408, 429, 500, 502, 503, 504):
                raise
            if attempt == 2:
                raise
            delay = 0.5 * 2**attempt
            if isinstance(exc, httpx.HTTPStatusError):
                retry_after = exc.response.headers.get("retry-after", "")
                if retry_after.isdigit():
                    delay = max(delay, int(retry_after))
                    if delay > 5:
                        raise  # Leave this for the next collection, rather than ignore the server's limit.
            await asyncio.sleep(delay)


def valid_original(row, cutoff):
    return (
        row.get("kind") == "policy"
        and 120 <= len(row["text"]) <= 500_000
        and hashlib.sha256(row["text"].encode()).hexdigest() == row["sha256"]
        and cutoff - timedelta(days=LOOKBACK_DAYS) <= instant(row["published_at"]) <= cutoff
        and instant(row["captured_at"]) <= cutoff
        and instant(row["modified_at"]) <= cutoff
    )


async def collect_macro_sources(root, *, now=None, http=None):
    now = now or datetime.now(KST)
    if http is None:
        async with httpx.AsyncClient(timeout=8, follow_redirects=False, headers={
            "User-Agent": "StockAssistantResearch/1.0 (personal equity research)",
        }) as client:
            return await collect_macro_sources(root, now=now, http=client)
    base = root / "data/briefings/us/macro"
    statuses = {s[0]: {"source": s[1], "status": "PENDING", "failures": [], "original_count": 0,
                         "summary_count": 0, "pending_ids": []} for s in SOURCES}

    async def collect_one(source):
        status = statuses[source[0]]
        found, preloaded = {}, {}
        try:
            raw, _ = await fetch_retry(http, source[2])
            items, invalid = official_items(raw, source, now)
            found = {a["id"]: a for a in items}
            status.update(feed_checked_at=now.isoformat(), discovered_count=len(found))
            if invalid:
                status["failures"].append({"stage": "feed_parse", "count": invalid})
            if not found:
                status["failures"].append({"stage": "feed", "reason": "NO_RELEASE_WITHIN_60_DAYS"})
            for item in found.values():
                write_private_json(base / "discovered" / (item["id"] + ".json"), item)
        except (httpx.HTTPError, ValueError) as exc:
            status["failures"].append({"stage": "feed", "reason": error_code(exc)})
        if source[0] == "bea":
            # The official RSS has omitted newer PCE releases in production. Always cross-check
            # the agency's current release page; never assume RSS completeness from HTTP 200.
            try:
                raw, _ = await fetch_retry(http, "https://www.bea.gov/news/glance")
                links = BeaLinks()
                links.feed(raw.decode("utf-8-sig", errors="replace"))
                if not links.links:
                    raise ValueError("US_MACRO_BEA_LISTING_EMPTY")
                for url in sorted(links.links):
                    try:
                        raw, final = await fetch_retry(http, url)
                        item = bea_release(raw, url, source, now)
                        if item:
                            item["feed_summary"] = found.get(item["id"], {}).get("feed_summary", "")
                            found[item["id"]] = {**found.get(item["id"], {}), **item}
                            preloaded[item["id"]] = (raw, final)
                            write_private_json(base / "discovered" / (item["id"] + ".json"), found[item["id"]])
                    except (httpx.HTTPError, ValueError) as exc:
                        status["failures"].append({"stage": "listing_original", "url": url, "reason": error_code(exc)})
                status["listing_checked_at"] = now.isoformat()
            except (httpx.HTTPError, ValueError) as exc:
                status["failures"].append({"stage": "listing", "reason": error_code(exc)})
            missing = {"bea_gdp", "bea_pce", "bea_trade"} - {a["topic"] for a in found.values()}
            if missing:
                status["failures"].append({"stage": "topic_coverage", "missing": sorted(missing)})
        # Preserve discoveries after feeds roll over or temporarily fail.
        for path in (base / "discovered").glob("*.json"):
            try:
                item = read_json(path)
                if item["source_key"] == source[0] and now - timedelta(days=LOOKBACK_DAYS) <= instant(item["published_at"]) <= now:
                    found.setdefault(item["id"], item)
            except (OSError, ValueError, KeyError, TypeError):
                status["failures"].append({"stage": "discovery_cache", "id": path.stem})
        status["pending_ids"] = list(found)
        for item in sorted(found.values(), key=lambda a: instant(a["published_at"]), reverse=True):
            path = base / "originals" / (item["id"] + ".json")
            old = None
            try:
                old = read_json(path)
                if not valid_original(old, now) or old["modified_at"] != item["modified_at"]:
                    old = None
                if (old and item["id"] not in preloaded and old.get("content_scope") == "FULL_TEXT"
                        and now - instant(old.get("last_verified_at", old["captured_at"])) < timedelta(hours=12)):
                    status["original_count"] += 1
                    status["pending_ids"].remove(item["id"])
                    continue
            except (OSError, ValueError, KeyError, TypeError):
                old = None
            try:
                raw, final = preloaded[item["id"]] if item["id"] in preloaded else await fetch_retry(http, item["url"])
                parser = OriginalText()
                parser.feed(raw.decode("utf-8-sig", errors="replace"))
                body = "\n".join(parser.parts)
                if not 200 <= len(body) <= 500_000:
                    raise ValueError("US_MACRO_BODY_UNAVAILABLE")
                scope = "FULL_TEXT"
                status["original_count"] += 1
            except (httpx.HTTPError, ValueError) as exc:
                status["failures"].append({"stage": "original", "id": item["id"], "reason": error_code(exc)})
                if old and old.get("content_scope") == "FULL_TEXT":
                    status["original_count"] += 1
                    status["pending_ids"].remove(item["id"])
                    continue
                # Agency-written feed summaries are primary sources, but are never called full text.
                body, final, scope = item.get("feed_summary", ""), item["url"], "OFFICIAL_FEED_SUMMARY"
                if not 120 <= len(body) <= 100_000:
                    continue
                status["summary_count"] += 1
            row = {**item, "url": final, "text": body, "content_scope": scope,
                   "captured_at": now.isoformat(), "last_verified_at": now.isoformat(),
                   "sha256": hashlib.sha256(body.encode()).hexdigest()}
            if old and old["sha256"] == row["sha256"] and old["content_scope"] == scope:
                row["captured_at"] = old["captured_at"]
            if path.exists():
                try:
                    prior = read_json(path)
                    if valid_original(prior, now) and any(prior.get(k) != row.get(k) for k in (
                        "sha256", "content_scope", "modified_at",
                    )):
                        version = hashlib.sha256((prior["sha256"] + prior["captured_at"] + prior["content_scope"]).encode()).hexdigest()[:24]
                        write_private_json(base / "history" / (prior["id"] + "-" + version + ".json"), prior)
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            write_private_json(path, row)
            status["pending_ids"].remove(item["id"])
        status["status"] = "PARTIAL" if status["failures"] or status["pending_ids"] else "READY"

    async def bounded(source):
        try:
            await asyncio.wait_for(collect_one(source), timeout=SOURCE_TIMEOUT)
        except (TimeoutError, OSError, ValueError, TypeError, KeyError) as exc:
            statuses[source[0]]["status"] = "PARTIAL"
            statuses[source[0]]["failures"].append({"stage": "collection", "reason": error_code(exc)})
        write_private_json(base / (source[0] + "-status.json"), statuses[source[0]])

    # Each feed has a separate time budget; corporate news cannot starve these requests.
    await asyncio.gather(*(bounded(source) for source in SOURCES))
    result = {"collected_at": now.isoformat(), "sources": statuses,
              "incomplete": any(s["status"] != "READY" for s in statuses.values()),
              "original_count": sum(s["original_count"] for s in statuses.values()),
              "summary_count": sum(s["summary_count"] for s in statuses.values())}
    write_private_json(base / "last-collection.json", result)
    return result


def market_originals(root, start, cutoff):
    """Latest evidence per topic, with old releases explicitly marked as background."""
    latest = {}
    base = root / "data/briefings/us/macro"
    for path in [*(base / "history").glob("*.json"), *(base / "originals").glob("*.json")]:
        try:
            row = read_json(path)
            safe_url(row["url"])
            if not valid_original(row, cutoff):
                continue
            topic = row["topic"]
            if topic == "bea_other":
                continue
            if topic not in latest or (instant(row["published_at"]), instant(row["captured_at"])) > (
                instant(latest[topic]["published_at"]), instant(latest[topic]["captured_at"])
            ):
                latest[topic] = {**row, "evidence_period": "NEW" if instant(row["published_at"]) >= start else "BACKGROUND"}
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(latest.values(), key=lambda a: instant(a["published_at"]), reverse=True)
