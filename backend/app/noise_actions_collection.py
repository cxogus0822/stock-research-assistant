"""Bounded public corporate-action observations; no broker credentials or orders.

The dedicated HTTP client has no ambient authentication, cookies, or proxy
configuration. Every URL is constructed locally from the reviewed endpoints.
Raw receipts can be persisted by an awaited sink before another request starts.
The returned evidence is provider-observed and never activates a strategy.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from copy import deepcopy
from datetime import datetime, timezone

import httpx

from backend.app import noise_target_actions as actions

VERSION = "noise-public-actions-collector-v1"
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_DURATION_SECONDS = 60
YAHOO_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/SOXL"
             "?range=2y&interval=1d&includePrePost=false&events=div%2Csplits")
ISSUER_URL = "https://flo.uri.sh/visualisation/30318166/embed"


class ActionsCollectionError(ValueError):
    """Fixed errors without raw response or credential contents."""


def _fail(code):
    raise ActionsCollectionError("NOISE_ACTIONS_COLLECTION_" + code)


def utcnow():
    return datetime.now(timezone.utc)


def _nyse_url(day, page):
    return ("https://www.nyse.com/api/nyseservice/v1/corpax/"
            f"?action_date__gte={day}&action_date__lte={day}&page={page}&page_size=20")


async def collect_target_actions(*, day, symbol="SOXL", on_capture=None, transport=None):
    """Preserve bounded source observations, then derive at the actual final cutoff.

    ``transport`` is an explicit offline test seam, never a broker client.
    Sink failure/cancellation stops collection. Errors do not return a partial
    success; captures already acknowledged by the sink remain its evidence.
    Multi-page NYSE lists recheck page one, but this is not a source transaction.
    """
    actions._day(day)
    if type(symbol) is not str or symbol != "SOXL":
        _fail("SYMBOL")
    if on_capture is not None and not callable(on_capture):
        _fail("SINK")
    started = utcnow()
    previous_receipt = started
    total = 0

    async with asyncio.timeout(MAX_DURATION_SECONDS), httpx.AsyncClient(
        transport=transport, trust_env=False, follow_redirects=False,
        timeout=httpx.Timeout(10),
        headers={"User-Agent": "soxl-paper-research/1.0", "Accept-Encoding": "identity"},
    ) as client:

        async def fetch(url, kind, page=None):
            nonlocal total, previous_receipt
            # A prior public response may set cookies. No cross-request cookies
            # are needed for the reviewed endpoints, even on the same host.
            client.cookies.clear()
            async with client.stream("GET", url) as response:
                if (response.status_code != 200 or str(response.request.url) != url
                        or str(response.url) != url or response.history):
                    _fail("HTTP")
                # httpx decodes before yielding aiter_bytes(). Reject compressed
                # responses before iteration so a small wire body cannot expand
                # beyond the application-size bound inside the decoder.
                if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
                    _fail("ENCODING")
                chunks, size = [], 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    total += len(chunk)
                    if size > actions.MAX_BYTES or total > MAX_TOTAL_BYTES:
                        _fail("SIZE")
                    chunks.append(chunk)
                raw = b"".join(chunks)
                received = utcnow()
                if received < previous_receipt:
                    _fail("CLOCK")
                previous_receipt = received
                receipt = dict(request_url=url, response_url=str(response.url),
                    request_sha256=hashlib.sha256(url.encode()).hexdigest(), status=response.status_code,
                    received_at=received.isoformat(), raw_sha256=hashlib.sha256(raw).hexdigest(),
                    body_size=len(raw), content_type=response.headers.get("content-type", ""),
                    date=response.headers.get("date"), age=response.headers.get("age"))
                actions._capture(raw, receipt, received)
            if on_capture is not None:
                pending = on_capture(deepcopy(dict(source=kind, page=page, raw=raw, receipt=receipt)))
                if not inspect.isawaitable(pending):
                    _fail("SINK_NOT_ASYNC")
                await pending
            return raw, receipt

        first = await fetch(_nyse_url(day, 1), "nyse", 1)
        value = actions._decoder().decode(first[0].decode("utf-8"))
        actions._keys(value, {"count", "next", "previous", "results"})
        count = value["count"]
        if type(count) is not int or not 0 <= count <= actions.MAX_PAGES * 20:
            _fail("PAGE_LIMIT")
        pages = [first]
        for page in range(2, max(1, (count + 19) // 20) + 1):
            pages.append(await fetch(_nyse_url(day, page), "nyse", page))
        actions.parse_nyse_target_day(pages, symbol=symbol, day=day, as_of=utcnow())
        recheck = None
        if len(pages) > 1:
            recheck = await fetch(_nyse_url(day, 1), "nyse_recheck", 1)
            repeated = actions._decoder().decode(recheck[0].decode("utf-8"))
            if (json.dumps(repeated, sort_keys=True, allow_nan=False)
                    != json.dumps(value, sort_keys=True, allow_nan=False)):
                _fail("NYSE_CHANGED_DURING_COLLECTION")
        yahoo = await fetch(YAHOO_URL, "yahoo")
        issuer = await fetch(ISSUER_URL, "issuer")
        completed = utcnow()
        if completed < started or (completed - started).total_seconds() > MAX_DURATION_SECONDS:
            _fail("CLOCK")
        report = actions.derive_target_actions(pages, yahoo, issuer, day=day, as_of=completed,
                                               nyse_recheck=recheck)
    return dict(version=VERSION, symbol=symbol, day=day, started_at=started.isoformat(),
                completed_at=completed.isoformat(), nyse_pages=pages, nyse_recheck=recheck,
                yahoo_capture=yahoo, issuer_capture=issuer, report=report,
                total_body_bytes=total, runtime_activated=False)
