"""Public publisher and ministry feeds, dated article originals, and a local archive.

No search snippets are promoted to evidence. Network access is restricted to the
configured publishers, with bounds on redirects, payloads and original documents.
"""

import asyncio
import fcntl
import hashlib
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict, deque
from datetime import date, datetime, time
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_research import KST, instant

SOURCES = (
    {"id": "fn", "name": "파이낸셜뉴스", "url": "https://www.fnnews.com/rss/r20/fn_realnews_all.xml", "kind": "news"},
    {"id": "et", "name": "전자신문", "url": "https://rss.etnews.com/Section901.xml", "kind": "news"},
    {"id": "msit", "name": "과기정통부 보도자료", "url": "https://www.msit.go.kr/user/rss/rss.do?bbsSeqNo=94", "kind": "policy"},
    {"id": "msit_explain", "name": "과기정통부 보도설명", "url": "https://www.msit.go.kr/user/rss/rss.do?bbsSeqNo=86", "kind": "policy"},
    {"id": "mss", "name": "중소벤처기업부", "url": "https://mss.go.kr/rss/smba/board/86.do", "kind": "policy"},
)
HOSTS = {"www.fnnews.com", "rss.etnews.com", "www.etnews.com", "www.msit.go.kr", "mss.go.kr", "www.mss.go.kr"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


def safe_url(url):
    value = urlsplit(url)
    if (value.scheme != "https" or value.hostname not in HOSTS or value.username or value.password
            or value.port not in (None, 443) or any(c.isspace() for c in url)):
        raise ValueError("NEWS_URL_NOT_ALLOWED")
    return url


async def fetch(http, url, *, limit=2_000_000):
    for _ in range(4):
        safe_url(url)
        async with http.stream("GET", url) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers.get("location", ""))
                continue
            response.raise_for_status()
            parts, size = [], 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > limit:
                    raise ValueError("NEWS_DOCUMENT_TOO_LARGE")
                parts.append(chunk)
            return b"".join(parts), url
    raise ValueError("NEWS_TOO_MANY_REDIRECTS")


def xml_root(raw):
    if len(raw) > 5_000_000 or b"\x00" in raw or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("UNSAFE_NEWS_XML")
    return ET.fromstring(raw)


def publication_time(value, observed):
    value = value.strip()
    if re.fullmatch(r"\d{14}", value):
        return datetime.strptime(value, "%Y%m%d%H%M%S").replace(tzinfo=KST), "SECOND"
    if re.fullmatch(r"\d{4}[.-]\d{2}[.-]\d{2}", value):
        day = datetime.strptime(value.replace(".", "-"), "%Y-%m-%d").date()
        end = datetime.combine(day, time.max, tzinfo=KST)
        # For same-day date-only items, observation establishes an upper bound.
        return min(end, observed) if day == observed.date() else end, "DATE_OR_FIRST_SEEN_UPPER_BOUND"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        parsed = parsedate_to_datetime(value)
    if parsed.tzinfo is None:
        raise ValueError("NEWS_TIMEZONE_REQUIRED")
    return parsed.astimezone(KST), "SECOND"


def parse_feed(raw, source, observed):
    result = []
    for item in xml_root(raw).findall("./channel/item"):
        try:
            url = safe_url(item.findtext("link", "").strip())
            published, precision = publication_time(item.findtext("pubDate", ""), observed)
            if published > observed:
                continue
            title = re.sub(r"\s+", " ", item.findtext("title", "")).strip()
            category = item.findtext("category", "")
            if not title or (source["id"] == "fn" and category and not any(
                    k in category for k in ("경제", "증권", "산업", "IT", "국제", "의학", "과학", "금융", "정치"))):
                continue
            result.append({"id": "news-" + hashlib.sha256(url.encode()).hexdigest()[:20],
                "url": url, "title": title[:350], "published_at": published.isoformat(), "precision": precision,
                "first_seen_at": observed.isoformat(), "publisher": source["name"], "source_id": source["id"],
                "kind": source["kind"], "status": "HEADLINE_ONLY"})
        except (ValueError, TypeError, OverflowError):
            continue
    return result


class ArticleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.parts, self.meta = [], [], {}
        self.target_depth = None
        self.blocked = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            self.meta[a.get("property", a.get("name", ""))] = a.get("content", "")
        tokens = set(a.get("class", "").split())
        target = a.get("id") == "articleBody" or bool(tokens & {"article-view__body", "view_contents", "view_cont"})
        hidden = tag in {"script", "style", "aside", "nav", "figure", "iframe"} or bool(tokens & {"article-view_copyright", "article-view__tags"})
        if tag not in VOID:
            self.stack.append((tag, hidden))
            if target and self.target_depth is None:
                self.target_depth = len(self.stack)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                if self.target_depth is not None and i < self.target_depth:
                    self.target_depth = None
                self.stack = self.stack[:i]
                break

    def handle_data(self, text):
        if self.target_depth and not any(hidden for _, hidden in self.stack) and text.strip():
            self.parts.append(text.strip())


def hwpx_text(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = archive.infolist()
        if len(members) > 200 or sum(m.file_size for m in members) > 15_000_000:
            raise ValueError("POLICY_ARCHIVE_TOO_LARGE")
        parts = []
        for member in members:
            if re.fullmatch(r"Contents/section\d+\.xml", member.filename):
                if member.file_size > 3_000_000:
                    raise ValueError("POLICY_SECTION_TOO_LARGE")
                root = xml_root(archive.read(member))
                parts.extend("".join(node.itertext()) for node in root.iter() if node.tag.endswith("}t"))
        return "\n".join(parts)


def policy_release_time(content):
    """Honor an explicit press-release embargo later than the feed's date."""
    header = re.sub(r"\s+", " ", content[:600])
    match = re.search(r"보도\s*시점.{0,50}?(20\d{2})\s*\.\s*(\d{1,2})\s*\.\s*(\d{1,2})\s*\."
                      r"\s*(?:\([^)]{1,5}\))?\s*(\d{1,2}):(\d{2})", header)
    if match:
        return datetime(*(int(v) for v in match.groups()), tzinfo=KST)
    return None


async def read_original(http, item):
    raw, final = await fetch(http, item["url"])
    markup = raw.decode("utf-8-sig")
    if re.search(r'"isAccessibleForFree"\s*:\s*(?:false|"false")', markup, re.I):
        raise ValueError("PAYWALLED_ARTICLE")
    parser = ArticleText()
    parser.feed(markup)
    content = "\n".join(parser.parts)
    if item["source_id"].startswith("msit"):
        match = re.search(r"fn_download\('([0-9]+)',\s*'([0-9]+)',\s*'hwpx'\)", markup)
        if match:
            attachment = ("https://www.msit.go.kr/ssm/file/fileDown.do?atchFileNo=" + match[1]
                          + "&fileOrd=" + match[2] + "&fileBtn=A")
            document, _ = await fetch(http, attachment, limit=5_000_000)
            content = hwpx_text(document)
    if not 200 <= len(content) <= 40_000:
        raise ValueError("ORIGINAL_BODY_MISSING_OR_TOO_LARGE")
    published = item["published_at"]
    if item["kind"] == "policy":
        release = policy_release_time(content)
        if release:
            published = max(instant(published), release).isoformat()
    modified = None
    for field in ("article:published_time", "article:modified_time"):
        if parser.meta.get(field):
            value = instant(parser.meta[field]).isoformat()
            if field.endswith("published_time"):
                # A feed timestamp is never allowed to predate the page publication.
                published = max(instant(published), instant(value)).isoformat()
            else:
                modified = value
    return {**item, "url": final, "published_at": published, "modified_at": modified,
            "captured_at": datetime.now(KST).isoformat(), "text": content,
            "content_sha256": hashlib.sha256(content.encode()).hexdigest(), "status": "ORIGINAL_FETCHED"}


def choose_versions(articles, window):
    start = datetime.fromisoformat(window["start_date"]).replace(tzinfo=KST)
    cutoff = instant(window["information_cutoff"])
    chosen = {}
    for row in articles:
        if row.get("status") != "ORIGINAL_FETCHED":
            continue
        published = instant(row["published_at"])
        release = policy_release_time(row["text"]) if row.get("kind") == "policy" else None
        if release:
            published = max(published, release)
            row = {**row, "published_at": published.isoformat()}
        if not start <= published <= cutoff or (row.get("modified_at") and instant(row["modified_at"]) > cutoff):
            continue
        if instant(row["captured_at"]) < published:
            continue
        prior = chosen.get(row["id"])
        if prior is None or instant(row["captured_at"]) > instant(prior["captured_at"]):
            chosen[row["id"]] = row
    # Identical syndicated copies cannot inflate the number of independent facts.
    seen, result = set(), []
    for row in sorted(chosen.values(), key=lambda r: r["published_at"], reverse=True):
        digest = row["content_sha256"]
        if digest not in seen:
            seen.add(digest)
            result.append(row)
    return result


def company_mentions(article, universe):
    text = article["title"] + "\n" + article["text"]
    return [s["code"] for s in universe["stocks"] if
            (len(s["name"]) >= 3 and s["name"] in text)
            or (len(s["name"]) < 3 and re.search(
                r"(?<![가-힣A-Za-z0-9])" + re.escape(s["name"]) + r"(?![가-힣A-Za-z0-9])", text))
            or re.search(r"(?<![A-Z0-9])" + re.escape(s["code"]) + r"(?![A-Z0-9])", text)]


def balanced_articles(articles, limit=180):
    """Keep every available day/source represented before taking a second item."""
    groups = defaultdict(deque)
    for article in sorted(articles, key=lambda a: a["published_at"], reverse=True):
        groups[(article["published_at"][:10], article["source_id"])].append(article)
    result = []
    while groups and len(result) < limit:
        for key in list(groups):
            result.append(groups[key].popleft())
            if not groups[key]:
                del groups[key]
            if len(result) == limit:
                break
    return result


async def collect_news(root, window, *, sources=SOURCES, timeout=150):
    archive = root / "data/briefings/news"
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (archive / "retention.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("NEWS_ARCHIVE_BUSY") from None
        marker = archive / "retention.json"
        effective = dict(window)
        if marker.exists():
            retained_from = date.fromisoformat(read_json(marker)["retained_from"]).isoformat()
            effective["start_date"] = max(window["start_date"], retained_from)
        result = await _collect_news(root, effective, sources=sources, timeout=timeout)
        result["requested_start_date"] = window["start_date"]
        if effective["start_date"] != window["start_date"]:
            result["limitations"] += " 주간 삭제 정책으로 보관 시작일 이전 뉴스는 제외됨."
        return result


async def _collect_news(root, window, *, sources=SOURCES, timeout=150):
    archive = root / "data/briefings/news"
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    observed = datetime.now(KST)
    statuses, omissions = [], 0
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as http:
        async def collect_source(source):
            status = {"source_id": source["id"], "publisher": source["name"], "status": "FAILED", "originals": 0}
            statuses.append(status)
            try:
                raw, _ = await fetch(http, source["url"])
                items = parse_feed(raw, source, observed)
                status.update(status="FETCHED", feed_count=len(items),
                              oldest_item=min((i["published_at"] for i in items), default=None))
                start = datetime.fromisoformat(window["start_date"]).replace(tzinfo=KST)
                eligible = [i for i in items if instant(i["published_at"]) >= start]
                cap = 100 if source["id"] == "fn" else 50
                nonlocal omissions
                omissions += max(0, len(eligible) - cap)
                semaphore = asyncio.Semaphore(3)
                async def original(item):
                    async with semaphore:
                        try:
                            result = await read_original(http, item)
                            path = archive / result["published_at"][:10] / (result["id"] + "-" + result["content_sha256"][:12] + ".json")
                            prior = read_json(path, 300_000) if path.exists() else None
                            if prior is None or (instant(prior["captured_at"]) < instant(result["published_at"])
                                                 <= instant(result["captured_at"])):
                                write_private_json(path, result)
                            status["originals"] += 1
                        except Exception:
                            status["original_failures"] = status.get("original_failures", 0) + 1
                await asyncio.gather(*(original(item) for item in balanced_articles(eligible, cap)))
            except asyncio.CancelledError:
                status["status"] = "TIMED_OUT"
                raise
            except Exception:
                status["status"] = "FAILED"
        try:
            await asyncio.wait_for(asyncio.gather(*(collect_source(s) for s in sources)), timeout=timeout)
        except TimeoutError:
            pass  # Already archived originals remain usable with explicit source timeout status.
    rows = []
    for day_dir in archive.iterdir():
        if day_dir.is_dir() and window["start_date"] <= day_dir.name <= window["information_cutoff"][:10]:
            for path in day_dir.glob("*.json"):
                try:
                    rows.append(read_json(path, 300_000))
                except (ValueError, OSError):
                    continue
    articles = choose_versions(rows, window)
    result = {"information_cutoff": window["information_cutoff"], "start_date": window["start_date"],
              "captured_at": observed.isoformat(), "sources": statuses, "articles": articles,
              "omitted_due_to_limit": omissions, "coverage": "PARTIAL_PUBLIC_FEEDS_AND_LOCAL_ARCHIVE",
              "limitations": "공개 피드·저장 원문 범위. 최초 수집 이전·전원 꺼짐·피드 보존기간 밖 기사 및 접근 실패는 누락 가능. 전체 뉴스 완전 수집 아님."}
    write_private_json(archive / "last-collection.json", {k: v for k, v in result.items() if k != "articles"})
    return result
