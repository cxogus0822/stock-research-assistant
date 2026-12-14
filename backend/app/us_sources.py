"""Bounded US issuer-release/policy originals, archived across weekends."""

import hashlib
import re
from collections import defaultdict
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_news import VOID, xml_root
from backend.app.korean_research import KST, instant

SOURCES = (
    ("companies", "기업 발표", "https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/GlobeNewswire"),
    ("earnings", "실적 발표", "https://www.globenewswire.com/RssFeed/subjectcode/25/feedTitle/GlobeNewswire"),
    (
        "mergers",
        "인수합병 발표",
        "https://www.globenewswire.com/RssFeed/subjectcode/27/feedTitle/GlobeNewswire",
    ),
    ("nasdaq", "Nasdaq 게재 시장 기사", "https://www.nasdaq.com/feed/rssoutbound?category=Markets"),
    ("prn", "PR Newswire 기업 발표", "https://www.prnewswire.com/rss/news-releases-list.rss"),
    *[
        (
            f"prn_{sector}",
            f"PR Newswire {label}",
            f"https://www.prnewswire.com/rss/{sector}-latest-news/{sector}-latest-news-list.rss",
        )
        for sector, label in [
            ("business-technology", "기술"),
            ("health", "의료"),
            ("energy", "에너지"),
            ("general-business", "기업"),
            ("heavy-industry-manufacturing", "산업"),
        ]
    ],
    ("fed", "미국 연방준비제도", "https://www.federalreserve.gov/feeds/press_all.xml"),
)
HOSTS = {
    "www.globenewswire.com",
    "www.federalreserve.gov",
    "www.sec.gov",
    "data.sec.gov",
    "www.prnewswire.com",
    "www.nasdaq.com",
    "www.bls.gov",
    "www.bea.gov",
    "bea.gov",
    "apps.bea.gov",
}
SYMBOL = re.compile(r"[A-Z][A-Z0-9.\-]{0,14}\Z")


def safe_url(url):
    value = urlsplit(url)
    if (
        value.scheme != "https"
        or value.hostname not in HOSTS
        or value.username
        or value.password
        or value.port not in (None, 443)
        or any(c.isspace() for c in url)
    ):
        raise ValueError("US_SOURCE_URL_NOT_ALLOWED")
    return url


async def fetch(http, url, limit=4_000_000):
    for _ in range(4):
        safe_url(url)
        async with http.stream("GET", url) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers.get("location", ""))
                continue
            response.raise_for_status()
            chunks, size = [], 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > limit:
                    raise ValueError("US_SOURCE_TOO_LARGE")
                chunks.append(chunk)
            return b"".join(chunks), url
    raise ValueError("US_SOURCE_REDIRECT_LIMIT")


class OriginalText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.parts, self.depth = [], [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        target = (
            a.get("itemprop") == "articleBody"
            or a.get("id") in {"article", "news-release", "bodytext"}
            or "col-xs-12 col-sm-8 col-md-8" in a.get("class", "")
            or bool(set(a.get("class", "").split()) & {"release-body", "field-body"})
        )
        if tag not in VOID:
            self.stack.append((tag, tag in {"script", "style", "nav", "aside", "footer"}))
            if target and self.depth is None:
                self.depth = len(self.stack)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                if self.depth is not None and i < self.depth:
                    self.depth = None
                self.stack = self.stack[:i]
                break

    def handle_data(self, data):
        if self.depth and not any(hidden for _, hidden in self.stack) and data.strip():
            self.parts.append(data.strip())


def feed_items(raw, source, cutoff):
    found = []
    for item in xml_root(raw).findall("./channel/item"):
        try:
            url = safe_url(item.findtext("link", "").strip())
            published = parsedate_to_datetime(item.findtext("pubDate", ""))
            if published.tzinfo is None or published > cutoff:
                continue
            modified = next((e.text for e in item if e.tag.endswith("}modified")), None)
            if modified and parsedate_to_datetime(modified) > cutoff:
                continue
            symbols = sorted(
                {
                    m.group(1).upper()
                    for cat in item.findall("category")
                    for m in re.finditer(
                        r"(?:NASDAQ|NYSE|AMEX)(?:\s+[A-Za-z]+)?\s*:\s*([A-Za-z][A-Za-z0-9.\-]*)",
                        cat.text or "",
                        re.I,
                    )
                    if SYMBOL.fullmatch(m.group(1).upper())
                }
            )
            for elem in item:
                if elem.tag.endswith("}tickers"):
                    symbols = sorted(
                        set(symbols)
                        | {v.strip() for v in (elem.text or "").split(",") if SYMBOL.fullmatch(v.strip())}
                    )
            language = next((e.text for e in item if e.tag.endswith("}language")), "en")
            if language and not language.lower().startswith("en"):
                continue
            title = item.findtext("title", "").strip()
            if not title:
                continue
            found.append(
                {
                    "id": "us-" + hashlib.sha256(url.encode()).hexdigest()[:20],
                    "url": url,
                    "title": title[:350],
                    "published_at": published.isoformat(),
                    "modified_at": parsedate_to_datetime(modified).isoformat() if modified else None,
                    "source": source[1],
                    "kind": "policy"
                    if source[0] == "fed"
                    else "news"
                    if source[0] == "nasdaq"
                    else "issuer_release",
                    "symbols": symbols,
                }
            )
        except (ValueError, TypeError, OverflowError):
            continue
    return found


async def collect_us_news(root, *, now=None, http=None):
    now = now or datetime.now(KST)
    if http is None:
        async with httpx.AsyncClient(
            timeout=15,
            follow_redirects=False,
            headers={"User-Agent": "StockAssistantResearch/1.0 (personal equity research)"},
        ) as client:
            return await collect_us_news(root, now=now, http=client)
    archive = root / "data/briefings/us/news"
    found, failures, feed_count = {}, [], 0
    for source in SOURCES:
        try:
            raw, _ = await fetch(http, source[2])
            for item in feed_items(raw, source, now):
                if now - timedelta(days=14) <= instant(item["published_at"]):
                    found[item["id"]] = item
            feed_count += 1
        except (httpx.HTTPError, ValueError):
            failures.append({"source": source[0], "stage": "feed"})
    # Save every discovered item before the bounded original download pass.
    discovered = root / "data/briefings/us/news-discovered"
    for item in found.values():
        path = discovered / (item["id"] + ".json")
        try:
            old = read_json(path)
        except (OSError, ValueError, TypeError):
            old = {}
        write_private_json(path, {**old, **item})
    for path in discovered.glob("*.json"):
        try:
            item = read_json(path)
            if now - timedelta(days=14) <= instant(item["published_at"]) <= now:
                found[item["id"]] = item
        except (OSError, ValueError, TypeError, KeyError):
            failures.append({"stage": "discovery_cache", "id": path.stem})
    groups = defaultdict(list)
    for item in sorted(found.values(), key=lambda r: (r.get("last_attempt_at", ""), r["published_at"])):
        groups[item["source"]].append(item)
    balanced = []
    while any(groups.values()):
        for group in groups.values():
            if group:
                balanced.append(group.pop(0))
    articles, pending = [], []
    attempts = 0
    for item in balanced:
        path = archive / instant(item["published_at"]).date().isoformat() / (item["id"] + ".json")
        try:
            if path.exists():
                try:
                    old = read_json(path)
                    if old.get("modified_at") == item["modified_at"] and hashlib.sha256(
                        old["text"].encode()
                    ).hexdigest() == old.get("sha256"):
                        articles.append(old)
                        continue
                except (OSError, ValueError, TypeError, KeyError):
                    pass
            if attempts >= 200:
                pending.append(item["id"])
                continue
            attempts += 1
            item["last_attempt_at"] = datetime.now(KST).isoformat()
            write_private_json(discovered / (item["id"] + ".json"), item)
            raw, final = await fetch(http, item["url"])
            parser = OriginalText()
            parser.feed(raw.decode("utf-8-sig", errors="replace"))
            content = "\n".join(parser.parts)
            if not 200 <= len(content) <= 100_000:
                raise ValueError("US_ORIGINAL_BODY_UNAVAILABLE")
            symbols = set(item["symbols"])
            symbols.update(
                m.group(1).upper()
                for m in re.finditer(
                    r"(?:NASDAQ|NYSE|AMEX)(?:\s+[A-Za-z]+)?\s*:\s*([A-Za-z][A-Za-z0-9.\-]*)", content, re.I
                )
                if SYMBOL.fullmatch(m.group(1).upper())
            )
            article = {
                **item,
                "symbols": sorted(symbols),
                "url": final,
                "text": content,
                "captured_at": datetime.now(KST).isoformat(),
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
            }
            write_private_json(path, article)
            articles.append(article)
        except (httpx.HTTPError, ValueError, OSError, KeyError, TypeError):
            pending.append(item["id"])
            failures.append({"id": item["id"], "stage": "original"})
    result = {
        "collected_at": datetime.now(KST).isoformat(),
        "feed_count": feed_count,
        "original_count": len(articles),
        "failures": failures,
        "omitted": len(pending),
        "pending_ids": pending,
        "discovered_count": len(found),
    }
    write_private_json(archive / "last-collection.json", result)
    return result


def archived_articles(root, start, cutoff, *, failures=None):
    articles = []
    for path in sorted((root / "data/briefings/us/news").glob("*/*.json")):
        if not start.date().isoformat() <= path.parent.name <= cutoff.date().isoformat():
            continue
        try:
            row = read_json(path)
            if hashlib.sha256(row["text"].encode()).hexdigest() != row["sha256"]:
                raise ValueError("ARCHIVE_HASH_MISMATCH")
            if (
                start <= instant(row["published_at"]) <= cutoff
                and instant(row["captured_at"]) <= cutoff
                and (not row.get("modified_at") or instant(row["modified_at"]) <= cutoff)
            ):
                articles.append(row)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            if failures is not None:
                failures.append({"stage": "archive", "id": path.stem})
    return sorted(articles, key=lambda r: instant(r["published_at"]), reverse=True)
