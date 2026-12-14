"""Official bank IR sources for FDIC/OCC reporters, without invented SEC identifiers."""

import asyncio
import gzip
import hashlib
import json
import re
from datetime import datetime, time
from html.parser import HTMLParser
from urllib.parse import quote, urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_research import instant
from backend.app.us_security_registry import verified_securities
from backend.app.us_sources import HOSTS, fetch

NY = ZoneInfo("America/New_York")
Q4 = {"ASBH": "ir.asbhawaii.com", "FRBA": "frba.q4ir.com", "TOWN": "investor.townebank.com"}
BANK_HOSTS = {
    *Q4.values(),
    "www.hinghamsavings.com",
    "investor.northeastbank.com",
    "investors.rivercitybank.com",
    "summitstatebank.com",
    "www.summitstatebank.com",
    "s201.q4cdn.com",
    "s206.q4cdn.com",
    "s25.q4cdn.com",
}
HOSTS.update(BANK_HOSTS)


def plain(value):
    from backend.app.us_sec import FilingText

    parser = FilingText()
    parser.feed(value)
    return re.sub(r"\s+", " ", " ".join(parser.parts)).strip()


class BankLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.row, self.anchor = [], None, None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self.row = {"text": [], "links": []}
            if attrs.get("data-href"):
                self.row["links"].append((attrs["data-href"], ""))
        if tag == "a" and attrs.get("href"):
            self.anchor = [attrs["href"], []]

    def handle_data(self, data):
        if self.row is not None:
            self.row["text"].append(data)
        if self.anchor is not None:
            self.anchor[1].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.anchor is not None:
            if self.row is not None:
                self.row["links"].append((self.anchor[0], " ".join(self.anchor[1])))
            self.anchor = None
        if tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def listed_documents(raw, page, year):
    parser = BankLinks()
    parser.feed(raw.decode("utf-8"))
    docs = {}
    for row in parser.rows:
        label = re.sub(r"\s+", " ", " ".join(row["text"])).strip()
        day = None
        for pattern, fmt in [
            (r"[A-Z][a-z]{2} \d{1,2}, \d{4}", "%b %d, %Y"),
            (r"[A-Z][a-z]+ \d{1,2}, \d{4}", "%B %d, %Y"),
        ]:
            match = re.search(pattern, label)
            if match:
                try:
                    day = datetime.strptime(match[0], fmt).date()
                    break
                except ValueError:
                    pass
        if day and day.year != year:
            continue
        if not day and str(year) not in label and not any(
            f"/assets/{year}/" in href for href, _ in row["links"]
        ):
            continue
        for href, title in row["links"]:
            # Tables include ownership/proxy/slides: only issuer reports and earnings originals.
            target = title + " " + href if "hinghamsavings" in page else label + " " + href
            if not re.search(
                r"10[- _]?[QK]|8[- _]?K|PRESS.RELEASE|\bER\b|quarterly|annual report|offering circular|registration statement",
                target,
                re.I,
            ):
                continue
            if "hinghamsavings" in page and f"/assets/{year}/" not in href:
                continue
            url = quote(urljoin(page, href), safe=":/?=&%")
            if urlsplit(url).hostname not in BANK_HOSTS:
                continue
            docs[url] = {
                "url": url,
                "title": title.strip() or label,
                "date": day.isoformat() if day else None,
            }
    return list(docs.values())


async def pdf_text(raw):
    process = await asyncio.create_subprocess_exec(
        "pdftotext",
        "-layout",
        "-",
        "-",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(raw), 20)
    except BaseException:
        process.kill()
        await process.wait()
        raise
    if process.returncode or len(out.strip()) < 200:
        raise ValueError("BANK_PDF_TEXT_UNAVAILABLE")
    return out.decode("utf-8", errors="replace")


def article(symbol, doc, text, cutoff):
    day = datetime.fromisoformat(doc["date"]).date() if doc.get("date") else None
    # Observation proves same-day availability, but a listing's date isn't an exact release time.
    stamp = min(datetime.combine(day, time.max, NY), cutoff) if day else None
    body = text[:100_000]
    return {
        "id": "bank-" + hashlib.sha256(doc["url"].encode()).hexdigest()[:24],
        "url": doc["url"],
        "title": doc["title"],
        "symbols": [symbol],
        "source": "공식 은행 공시·IR",
        "kind": "bank_filing",
        "text": body,
        "published_at": stamp.isoformat() if stamp else None,
        "publication_date": doc.get("date"),
        "date_precision": "DAY" if day else "UNKNOWN",
        "captured_at": cutoff.isoformat(),
        "sha256": hashlib.sha256(body.encode()).hexdigest(),
        "truncated": len(text) > len(body),
        "original_characters": len(text),
    }


async def collect_bank_sources(root, universe, start, cutoff, *, http=None):
    banks = {
        s: v for s, v in verified_securities(universe, cutoff).items() if v["status"] == "BANK_REGULATOR"
    }
    if not banks:
        return [], {"banks": {}, "failures": [], "pending_symbols": []}
    if http is None:
        async with httpx.AsyncClient(
            timeout=20, headers={"User-Agent": "StockAssistantResearch/1.0 (personal equity research)"}
        ) as client:
            return await collect_bank_sources(root, universe, start, cutoff, http=client)
    base = root / "data/briefings/us/banks"
    result = {"banks": {}, "failures": [], "pending_symbols": [], "checked_at": cutoff.isoformat()}
    recent = []
    for symbol, identity in banks.items():
        docs, originals, failed = [], [], []
        try:
            if symbol in Q4:
                host = "https://" + Q4[symbol]
                url = (
                    host
                    + "/feed/PressRelease.svc/GetPressReleaseList?"
                    + urlencode(
                        {
                            "LanguageId": 1,
                            "year": cutoff.year,
                            "bodyType": 2,
                            "pressReleaseDateFilter": 1,
                            "categoryId": "00000000-0000-0000-0000-000000000000",
                            "pageSize": -1,
                            "pageNumber": 0,
                            "tagList": "",
                            "includeTags": "true",
                        }
                    )
                )
                raw, _ = await fetch(http, url, limit=15_000_000)
                releases = json.loads(raw)["GetPressReleaseListResult"]
                if not releases:
                    raise ValueError("BANK_EMPTY_RELEASE_INDEX")
                for row in releases:
                    day = datetime.strptime(row["PressReleaseDate"], "%m/%d/%Y %H:%M:%S").date()
                    if day > cutoff.astimezone(NY).date():
                        continue
                    doc = {
                        "url": urljoin(host, row["LinkToDetailPage"]),
                        "title": row["Headline"],
                        "date": day.isoformat(),
                    }
                    body = plain(row["Body"])
                    if len(body) < 200:
                        raise ValueError("BANK_RELEASE_BODY_REQUIRED")
                    originals.append(article(symbol, doc, body, cutoff))
            else:
                raw, _ = await fetch(http, identity["filings_url"])
                docs = listed_documents(raw, identity["filings_url"], cutoff.year)
                if not docs:
                    raise ValueError("BANK_EMPTY_DOCUMENT_INDEX")
                for doc in docs:
                    if doc["date"] and doc["date"] > cutoff.astimezone(NY).date().isoformat():
                        continue
                    key = hashlib.sha256(doc["url"].encode()).hexdigest()[:24]
                    cache = base / symbol / (key + ".json")
                    try:
                        saved = read_json(cache)
                        if saved["url"] != doc["url"] or not saved.get("text"):
                            raise ValueError("BANK_CACHE_INVALID")
                    except (OSError, ValueError, KeyError, TypeError):
                        try:
                            body, _ = await fetch(http, doc["url"], limit=20_000_000)
                            text = (
                                await pdf_text(body)
                                if body.startswith(b"%PDF")
                                else plain(body.decode("utf-8"))
                            )
                            if len(text) < 200:
                                raise ValueError("BANK_BODY_REQUIRED")
                            saved = article(symbol, doc, text, cutoff)
                            write_private_json(cache, saved)
                            cache.with_suffix(".raw.gz").write_bytes(gzip.compress(body))
                        except (httpx.HTTPError, ValueError, OSError) as exc:
                            failed.append({"url": doc["url"], "error": type(exc).__name__})
                            continue
                    originals.append(saved)
            # Archive the actual index, including its retrieval time. No page read is a financial audit.
            write_private_json(
                base / symbol / "index.json",
                {
                    "checked_at": cutoff.isoformat(),
                    "source": identity["filings_url"],
                    "documents": docs,
                },
            )
            (base / symbol / "index.raw.gz").write_bytes(gzip.compress(raw))
        except (httpx.HTTPError, ValueError, OSError, KeyError, TypeError) as exc:
            failed.append({"stage": "index", "error": type(exc).__name__})
        for item in originals:
            write_private_json(base / symbol / (item["id"].removeprefix("bank-") + ".json"), item)
            if item["published_at"] and start <= instant(item["published_at"]) <= cutoff:
                recent.append(item)
        result["banks"][symbol] = {
            "regulator": identity["regulator"],
            "source": identity["filings_url"],
            "status": "SOURCE_PENDING" if failed else "CHECKED",
            "documents": len(originals),
            "undated_documents": sum(not a.get("published_at") for a in originals),
            "checked_at": cutoff.isoformat(),
        }
        if failed:
            result["pending_symbols"].append(symbol)
            result["failures"].extend({"symbol": symbol, **f} for f in failed)
        # These are background financial documents, never relabeled as today's catalysts.
        write_private_json(
            base / symbol / "context.json",
            {
                "metrics": {},
                "regulator": identity["regulator"],
                "checked_at": cutoff.isoformat(),
                "source_documents": originals,
                "limitations": "은행 원문 자료. SEC XBRL 계정으로 추정 변환하지 않음.",
            },
        )
        write_private_json(base / "last-collection.json", result)
    return recent, result
