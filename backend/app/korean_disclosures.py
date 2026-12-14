"""Read-only Open DART intake. Titles are leads, never verified positive catalysts."""

import asyncio
import hashlib
import io
import re
import zipfile
from datetime import datetime, timedelta
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

import httpx

KST = ZoneInfo("Asia/Seoul")


class DocumentText(HTMLParser):
    """Read document text without executing markup or resolving external entities."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.parts.append(data.strip())


def unpack_document(content):
    if len(content) > 4_000_000 or not zipfile.is_zipfile(io.BytesIO(content)):
        raise ValueError("DART_DOCUMENT_UNAVAILABLE")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            members = archive.infolist()
            if len(members) > 50 or sum(m.file_size for m in members) > 10_000_000:
                raise ValueError("DART_DOCUMENT_TOO_LARGE")
            documents = []
            for member in members:
                if member.is_dir() or not member.filename.lower().endswith((".xml", ".html", ".htm")):
                    continue
                if member.file_size > 2_000_000:
                    raise ValueError("DART_DOCUMENT_TOO_LARGE")
                raw = archive.read(member)  # Never extract archive paths to disk.
                markup = raw.decode("utf-8-sig")
                parser = DocumentText()
                parser.feed(markup)
                documents.append({"name": member.filename, "sha256": hashlib.sha256(raw).hexdigest(),
                                  "markup": markup, "text": "\n".join(parser.parts)})
            if not documents or not any(d["text"] for d in documents):
                raise ValueError("DART_DOCUMENT_EMPTY")
            return documents
    except (zipfile.BadZipFile, UnicodeError, RuntimeError):
        raise ValueError("DART_DOCUMENT_INVALID") from None


class DartClient:
    def __init__(self, key, *, transport=None):
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", key):
            raise ValueError("DART_KEY_INVALID")
        self.key = key
        self.http = httpx.AsyncClient(base_url="https://opendart.fss.or.kr/api/", timeout=20,
                                      follow_redirects=False, transport=transport)

    async def close(self):
        await self.http.aclose()

    async def document(self, receipt):
        if not isinstance(receipt, str) or not re.fullmatch(r"[0-9]{14}", receipt):
            raise ValueError("INVALID_RECEIPT")
        try:
            response = await self.http.get("document.xml", params={"crtfc_key": self.key, "rcept_no": receipt})
            if response.status_code != 200:
                raise ValueError("DART_DOCUMENT_HTTP_FAILED")
            documents = unpack_document(response.content)
        except httpx.HTTPError:
            raise ValueError("DART_DOCUMENT_REQUEST_FAILED") from None
        return {"rcept_no": receipt, "captured_at": datetime.now(KST).isoformat(),
                "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=" + receipt,
                "archive_sha256": hashlib.sha256(response.content).hexdigest(), "documents": documents,
                "status": "ORIGINAL_FETCHED_ANALYSIS_REQUIRED"}

    async def read(self, endpoint, parameters):
        if endpoint not in ("list.json", "fnlttSinglAcntAll.json") or "crtfc_key" in parameters:
            raise ValueError("DART_ENDPOINT_NOT_ALLOWED")
        try:
            response = await self.http.get(endpoint, params={**parameters, "crtfc_key": self.key})
            if response.status_code != 200:
                raise ValueError("DART_HTTP_FAILED")
            data = response.json()
        except (httpx.HTTPError, ValueError):
            raise ValueError("DART_REQUEST_FAILED") from None
        status = data.get("status")
        if status == "013":
            return {"status": status, "list": [], "total_page": 0}
        if status != "000":
            raise ValueError("DART_AUTH_LIMIT_OR_SERVICE_ERROR")
        if not isinstance(data.get("list"), list):
            raise ValueError("DART_RESPONSE_INVALID")
        return data

    async def disclosures(self, *, decision_at, days=14):
        if decision_at.tzinfo is None or not 1 <= days <= 90:
            raise ValueError("INVALID_DISCLOSURE_WINDOW")
        # list.json gives a date, not a publication time. Exclude the whole decision day.
        end = decision_at.astimezone(KST).date() - timedelta(days=1)
        start = end - timedelta(days=days - 1)
        found = {}
        for market in ("Y", "K"):
            expected_pages = None
            for page in range(1, 201):
                data = await self.read("list.json", {
                    "bgn_de": start.strftime("%Y%m%d"), "end_de": end.strftime("%Y%m%d"),
                    "corp_cls": market, "last_reprt_at": "N", "sort": "date", "sort_mth": "desc",
                    "page_no": page, "page_count": 100})
                pages = int(data.get("total_page", 0))
                if pages > 200 or (expected_pages is not None and pages != expected_pages):
                    raise ValueError("DART_PAGINATION_CHANGED_OR_TOO_LARGE")
                expected_pages = pages
                for row in data["list"]:
                    receipt, day = row.get("rcept_no", ""), row.get("rcept_dt", "")
                    if (not re.fullmatch(r"[0-9]{14}", receipt) or not re.fullmatch(r"[0-9]{8}", day)
                            or not start.strftime("%Y%m%d") <= day <= end.strftime("%Y%m%d")
                            or row.get("corp_cls") != market):
                        raise ValueError("DART_DISCLOSURE_INVALID")
                    if receipt in found and found[receipt] != row:
                        raise ValueError("DART_DUPLICATE_CONFLICT")
                    found[receipt] = row
                if page >= pages:
                    break
                await asyncio.sleep(.2)
        return {"captured_at": datetime.now(KST).isoformat(), "decision_at": decision_at.isoformat(),
                "through_date": end.isoformat(), "same_day_excluded": True,
                "source": "https://opendart.fss.or.kr/guide/detail.do?apiGrpCd=DS001&apiId=2019001",
                "disclosures": list(found.values()), "status": "LEADS_ONLY_ORIGINAL_REVIEW_REQUIRED"}

    async def financial_statements(self, corp_code, year, report_code, *, consolidated=True):
        if (not re.fullmatch(r"[0-9]{8}", corp_code) or not 2015 <= year <= 2100
                or report_code not in ("11011", "11012", "11013", "11014")):
            raise ValueError("DART_FINANCIAL_REQUEST_INVALID")
        data = await self.read("fnlttSinglAcntAll.json", {
            "corp_code": corp_code, "bsns_year": year, "reprt_code": report_code,
            "fs_div": "CFS" if consolidated else "OFS"})
        # Preserve period fields and receipt IDs; don't confuse quarterly amounts with YTD.
        return {"captured_at": datetime.now(KST).isoformat(), "accounts": data["list"],
                "status": "RAW_FINANCIALS_PERIOD_AND_REVISION_REVIEW_REQUIRED"}


def join_universe(intake, universe):
    known = {row["code"]: row for row in universe["stocks"]}
    leads = []
    for row in intake["disclosures"]:
        code = row.get("stock_code")
        if code not in known:
            continue
        title = row["report_nm"]
        # All positive/negative/correction titles remain in intake. This flag is only triage.
        priority = any(word in title for word in (
            "공급계약", "영업실적", "잠정", "주식소각", "취득결정", "시설투자", "증자", "전환사채", "감사보고서"))
        leads.append({**known[code], "corp_code": row["corp_code"], "title": title,
                      "rcept_no": row["rcept_no"], "published_date": row["rcept_dt"],
                      "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=" + row["rcept_no"],
                      "priority_review": priority, "reviewed": False, "tone": "unclassified"})
    return {**intake, "universe_size": len(known), "leads": leads,
            "covered_codes": sorted({row["code"] for row in leads})}
