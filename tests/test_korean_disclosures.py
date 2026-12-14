import io
import zipfile
from datetime import datetime

import httpx
import pytest

from backend.app.korean_disclosures import KST, DartClient, join_universe, unpack_document

KEY = "a" * 40


def document_archive(text):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("../../original.xml", text)
    return stream.getvalue()


async def test_original_document_is_get_only_and_preserves_evidence_without_extraction():
    payload = document_archive('<style>hidden</style><table><tr><td>계약금액</td><td>100</td></tr></table>')

    def response(request):
        assert request.method == "GET" and request.url.path == "/api/document.xml"
        assert request.url.params["rcept_no"] == "20260928000001"
        return httpx.Response(200, content=payload)

    client = DartClient(KEY, transport=httpx.MockTransport(response))
    try:
        result = await client.document("20260928000001")
    finally:
        await client.close()
    assert result["documents"][0]["text"] == "계약금액\n100"
    assert len(result["archive_sha256"]) == 64 and KEY not in str(result)
    assert result["status"] == "ORIGINAL_FETCHED_ANALYSIS_REQUIRED"


def test_api_error_xml_cannot_masquerade_as_a_disclosure():
    with pytest.raises(ValueError, match="DART_DOCUMENT_UNAVAILABLE"):
        unpack_document(b'<result><status>014</status><message>No file</message></result>')


async def test_original_document_network_error_does_not_leak_key():
    def response(request):
        raise httpx.ConnectError(str(request.url), request=request)

    client = DartClient(KEY, transport=httpx.MockTransport(response))
    try:
        with pytest.raises(ValueError) as error:
            await client.document("20260928000001")
        assert KEY not in str(error.value) and "crtfc_key" not in str(error.value)
    finally:
        await client.close()


async def test_market_wide_pages_keep_adverse_corrections_and_exclude_same_day():
    calls = []

    def response(request):
        assert request.method == "GET" and request.url.host == "opendart.fss.or.kr"
        params = request.url.params
        assert params["crtfc_key"] == KEY and params["end_de"] == "20260928"
        assert params["last_reprt_at"] == "N"
        calls.append((params["corp_cls"], params["page_no"]))
        receipt = "2026092800000" + ("1" if params["corp_cls"] == "Y" else "2")
        row = {"rcept_no": receipt, "rcept_dt": "20260928", "corp_cls": params["corp_cls"],
               "stock_code": "005930", "corp_code": "00126380", "report_nm": "[기재정정]유상증자결정"}
        return httpx.Response(200, json={"status": "000", "total_page": 1, "list": [row]})

    client = DartClient(KEY, transport=httpx.MockTransport(response))
    try:
        result = await client.disclosures(decision_at=datetime(2026, 9, 29, 8, 30, tzinfo=KST))
    finally:
        await client.close()
    assert calls == [("Y", "1"), ("K", "1")]
    assert result["same_day_excluded"] is True and len(result["disclosures"]) == 2
    joined = join_universe(result, {"stocks": [{"code": "005930", "market": "KOSPI", "name": "테스트"}]})
    assert joined["leads"][0]["tone"] == "unclassified"
    assert joined["leads"][0]["reviewed"] is False
    assert KEY not in str(joined)


async def test_pagination_retrieves_more_than_first_page():
    calls = []

    def response(request):
        p = request.url.params
        calls.append((p["corp_cls"], p["page_no"]))
        if p["corp_cls"] == "K":
            return httpx.Response(200, json={"status": "013"})
        return httpx.Response(200, json={"status": "000", "total_page": 2, "list": []})

    client = DartClient(KEY, transport=httpx.MockTransport(response))
    try:
        await client.disclosures(decision_at=datetime(2026, 9, 29, 8, 30, tzinfo=KST))
    finally:
        await client.close()
    assert calls == [("Y", "1"), ("Y", "2"), ("K", "1")]


async def test_error_never_exposes_key_or_request_url():
    def response(request):
        raise httpx.ConnectError(str(request.url), request=request)

    client = DartClient(KEY, transport=httpx.MockTransport(response))
    try:
        with pytest.raises(ValueError) as error:
            await client.read("list.json", {})
        assert KEY not in str(error.value) and "crtfc_key" not in str(error.value)
    finally:
        await client.close()
