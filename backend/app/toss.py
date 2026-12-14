"""Official REST 1.2.17 / AsyncAPI 1.2.2. Read-only broker adapter.

No private WTS endpoints, credentials in URLs, or real order submission.
Legacy callers own token lifecycle; shared HTTP requires explicit migration.
"""

import asyncio
import hashlib
import json
import math
import random
import time
from contextlib import suppress
from datetime import datetime

import httpx
from websockets.asyncio.client import connect

from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp, utcnow

CANDLE_CAPTURE_ORIGIN = "https://openapi.tossinvest.com"
MAX_CANDLE_CAPTURE_BYTES = 20 * 1024 * 1024


class BrokerError(RuntimeError):
    pass


class TossClient:
    BASE = "https://openapi.tossinvest.com"

    def __init__(self, config: Settings, transport=None, *, coordination=None):
        self.c = config
        self._coordinated_http = None
        if coordination is None:
            self.http = httpx.AsyncClient(base_url=self.BASE, timeout=10, transport=transport)
        else:
            # Explicit migration only: no environment or service-level switch.
            from backend.app.broker_http import BrokerHTTP

            self._coordinated_http = BrokerHTTP(
                coordination, client_id=config.toss_client_id.get_secret_value(),
                client_secret=config.toss_client_secret.get_secret_value(), transport=transport)
            self.http = httpx.AsyncClient(
                base_url=self.BASE, timeout=10, transport=self._coordinated_http,
                trust_env=False, follow_redirects=False, auth=None)
        self._token = ""
        self._expires = 0.0
        self._auth_lock = asyncio.Lock()
        self._request_lock = asyncio.Lock()
        self._next = 0.0

    async def token(self) -> str:
        if self._coordinated_http is not None:
            from backend.app.broker_coordination import CoordinationError

            try:
                return (await self._coordinated_http.token()).value
            except CoordinationError as exc:
                raise BrokerError(str(exc)) from None
        async with self._auth_lock:
            if self._token and time.monotonic() < self._expires - 60:
                return self._token
            if (
                not self.c.toss_client_id.get_secret_value()
                or not self.c.toss_client_secret.get_secret_value()
            ):
                raise BrokerError("CREDENTIALS_MISSING")
            r = await self.http.post(
                "/oauth2/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.c.toss_client_id.get_secret_value(),
                    "client_secret": self.c.toss_client_secret.get_secret_value(),
                },
            )
            if r.status_code != 200:
                raise BrokerError(f"AUTH_HTTP_{r.status_code}")
            body = r.json()
            self._token = body["access_token"]
            self._expires = time.monotonic() + float(body["expires_in"])
            return self._token

    async def get(self, path: str, params=None, account=False):
        return await self._get_result(path, params, account)

    async def _get_result(self, path: str, params=None, account=False, *, with_receipt=False, with_raw=False):
        # Raw bytes are an explicit public-candles capability, never an account,
        # authentication or arbitrary-endpoint capture switch.
        if type(with_raw) is not bool:
            raise BrokerError("CANDLE_RAW_CAPTURE_NOT_ALLOWED")
        expected_capture_url = None
        if with_raw:
            if path != "candles" or account is not False or with_receipt is not True:
                raise BrokerError("CANDLE_RAW_CAPTURE_NOT_ALLOWED")
            try:
                expected_capture_url = httpx.Request(
                    "GET", CANDLE_CAPTURE_ORIGIN + "/api/v1/candles", params=params).url
                prepared = self.http.build_request("GET", "/api/v1/candles", params=params)
                if (prepared.method != "GET" or prepared.url != expected_capture_url
                        or self.http.follow_redirects):
                    raise ValueError
            except (TypeError, ValueError, AttributeError):
                raise BrokerError("CANDLE_CAPTURE_REQUEST_IDENTITY_INVALID") from None
        deadline = self._coordinated_http.deadline() if self._coordinated_http is not None else None
        for attempt in range(4):
            headers = ({} if self._coordinated_http is not None else
                       {"Authorization": "Bearer " + await self.token()})
            if account:
                if not self.c.toss_account_seq:
                    raise BrokerError("ACCOUNT_SEQ_MISSING")
                headers["X-Tossinvest-Account"] = self.c.toss_account_seq
            try:
                if self._coordinated_http is not None:
                    r = await self._shared_get(path, params, headers, deadline)
                    received_at = timestamp(r.extensions["broker_received_at"]) if with_receipt else None
                else:
                    async with self._request_lock:
                        await asyncio.sleep(max(0, self._next - time.monotonic()))
                        r = await self.http.get("/api/v1/" + path, params=params, headers=headers)
                        # Capture receipt before parsing or any later queue wait.
                        received_at = utcnow() if with_receipt else None
                        self._next = time.monotonic() + 0.4
                        if r.headers.get("X-RateLimit-Remaining") == "0":
                            self._next = max(
                                self._next, time.monotonic() + float(r.headers.get("X-RateLimit-Reset", "1"))
                            )
            except httpx.TransportError:
                if attempt == 3:
                    raise BrokerError("API_TIMEOUT_OR_NETWORK") from None
                await self._retry_wait(2**attempt + random.random() * 0.2, deadline)
                continue
            if with_raw:
                try:
                    actual = r.request
                    if (actual.method != "GET" or actual.url != expected_capture_url or r.history):
                        raise ValueError
                except (AttributeError, RuntimeError, ValueError):
                    raise BrokerError("CANDLE_CAPTURE_RESPONSE_IDENTITY_INVALID") from None
            if r.status_code == 401 and attempt == 0:
                if self._coordinated_http is None:
                    self._expires = 0
                continue
            if r.status_code == 429:
                if attempt == 3:
                    raise BrokerError("RATE_LIMIT_EXCEEDED")
                if deadline is None:
                    retry = float(r.headers.get("Retry-After", "1"))
                else:
                    try:
                        retry = float(r.headers.get("Retry-After", "1"))
                        if not math.isfinite(retry) or retry < 0:
                            retry = 1.0
                    except (TypeError, ValueError):
                        retry = 1.0
                await self._retry_wait(max(retry, 2**attempt) + random.random() * 0.2, deadline)
                continue
            if r.status_code >= 500 and attempt < 3:
                await self._retry_wait(2**attempt, deadline)
                continue
            if r.status_code != 200:
                raise BrokerError(f"API_HTTP_{r.status_code}")
            if with_raw:
                raw = r.content
                if len(raw) > MAX_CANDLE_CAPTURE_BYTES:
                    raise BrokerError("CANDLE_CAPTURE_RESPONSE_TOO_LARGE")
                result = self._raw_candle_result(raw, params)
            else:
                if "result" not in r.json():
                    raise BrokerError("INVALID_API_ENVELOPE")
                result = r.json()["result"]
            if with_receipt:
                receipt = {
                    "received_at": iso(received_at),
                    "payload_sha256": hashlib.sha256(r.content).hexdigest(),
                }
                return (result, receipt, raw) if with_raw else (result, receipt)
            return result
        raise BrokerError("API_RETRY_EXHAUSTED")

    async def _shared_get(self, path, params, headers, deadline):
        from backend.app.broker_coordination import CoordinationError, CoordinationTransportError

        try:
            return await self.http.get("/api/v1/" + path, params=params, headers=headers,
                                       extensions={"broker_deadline": deadline})
        except CoordinationTransportError:
            # Only an idempotent read's transport failure reaches bounded retry.
            raise httpx.TransportError("BROKER_TRANSPORT_FAILED") from None
        except CoordinationError as exc:
            # No uncoordinated fallback, and no retry of policy/auth/cache errors.
            raise BrokerError(str(exc)) from None

    @staticmethod
    async def _retry_wait(delay, deadline):
        if deadline is not None and time.monotonic() + delay >= deadline:
            raise BrokerError("COORDINATION_DEADLINE")
        await asyncio.sleep(delay)

    async def prices(self):
        return await self.get("prices", {"symbols": ",".join(self.c.symbols)})

    async def accounts(self):
        return await self.get("accounts")

    async def holdings(self):
        return await self.get("holdings", account=True)

    async def buying_power(self):
        return await self.get("buying-power", {"currency": "USD"}, account=True)

    async def commissions(self):
        return await self.get("commissions", account=True)

    async def calendar(self, date):
        return await self.get("market-calendar/US", {"date": date})

    async def order(self, order_id):
        return await self.get("orders/" + order_id, account=True)

    async def orders(self, status="OPEN"):
        result = []
        cursor = None
        while True:
            params = {"status": status, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = await self.get("orders", params, account=True)
            result.extend(page["orders"])
            nxt = page.get("nextCursor")
            if status == "OPEN" or not nxt:
                break
            if nxt == cursor:
                raise BrokerError("PAGINATION_STALLED")
            cursor = nxt
        return result

    @staticmethod
    def _merge_candle_page(found, result, symbol):
        """Normalize before comparing; never silently choose a revised duplicate."""
        try:
            rows = result["candles"]
            if not isinstance(rows, list) or len(rows) > 200:
                raise ValueError("CANDLE_RESPONSE_INVALID")
            normalized = []
            for row in rows:
                if row.get("symbol", symbol) != symbol:
                    raise ValueError("CANDLE_RESPONSE_INVALID")
                if any(isinstance(row[k], bool) for k in ("openPrice", "highPrice", "lowPrice", "closePrice", "volume")):
                    raise ValueError("CANDLE_RESPONSE_INVALID")
                bar = Bar(
                    symbol, iso(timestamp(row["timestamp"])),
                    *[float(row[k]) for k in ("openPrice", "highPrice", "lowPrice", "closePrice", "volume")],
                    "toss_rest",
                )
                bar.validate()
                old = found.get(bar.time)
                if old is not None and old != bar:
                    raise BrokerError("CANDLE_DUPLICATE_CONFLICT")
                found[bar.time] = bar
                normalized.append(bar)
            return normalized
        except BrokerError:
            raise
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            raise BrokerError("CANDLE_RESPONSE_INVALID") from None

    @staticmethod
    def _cursor_key(cursor):
        if not isinstance(cursor, str) or not cursor:
            raise BrokerError("CANDLE_RESPONSE_INVALID")
        try:
            return iso(timestamp(cursor))
        except (ValueError, TypeError):
            return cursor  # Opaque vendor cursors are followed but never exposed in receipts.

    @classmethod
    def _next_candle_cursor(cls, result, seen):
        try:
            next_cursor = result.get("nextBefore")
        except AttributeError:
            raise BrokerError("CANDLE_RESPONSE_INVALID") from None
        if next_cursor is None or next_cursor == "":
            return None
        key = cls._cursor_key(next_cursor)
        if key in seen:
            raise BrokerError("PAGINATION_STALLED")
        seen.add(key)
        return next_cursor

    @staticmethod
    def _raw_candle_result(raw, params):
        """Validate a captured envelope without changing ordinary read decoding."""
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError
                result[key] = value
            return result

        def finite(value):
            parsed = float(value)
            if not math.isfinite(parsed):
                raise ValueError
            return parsed

        def invalid_constant(_):
            raise ValueError

        try:
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_float=finite,
                               parse_constant=invalid_constant)
            limit = (params or {}).get("count", 200)
            if (type(limit) is not int or not 1 <= limit <= 200
                    or type(value) is not dict or value.get("error") is not None
                    or value.get("success") is False or type(value.get("result")) is not dict
                    or type(value["result"].get("candles")) is not list
                    or len(value["result"]["candles"]) > limit):
                raise ValueError
            return value["result"]
        except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
            raise BrokerError("CANDLE_CAPTURE_RESPONSE_INVALID") from None

    async def candle_capture(self, symbol: str, interval: str, before, count=200):
        """Return one explicit unadjusted public page and its original body bytes.

        No pagination, file writing, normalization, adjustment inference or
        realtime eligibility is supplied. The 20 MiB limit bounds parsing and
        returned evidence after the existing HTTP client buffers the response;
        it is not a streaming download-memory limit. ``raw`` is response.content
        (the HTTP library's decoded application body, not compressed wire data).
        The only request metadata is the fixed public URL/query, never headers.
        """
        started = utcnow()
        try:
            if (type(symbol) is not str or symbol not in {"SOXL", "TQQQ"}
                    or type(interval) is not str or interval not in {"1m", "1d"}
                    or type(count) is not int or not 1 <= count <= 200
                    or not isinstance(before, (str, datetime))):
                raise ValueError
            cutoff = timestamp(before if isinstance(before, str) else before.isoformat())
            if cutoff > started:
                raise ValueError
        except (ValueError, TypeError, AttributeError, OverflowError):
            raise BrokerError("CANDLE_CAPTURE_REQUEST_INVALID") from None
        params = {"symbol": symbol, "interval": interval, "count": count,
                  "adjusted": "false", "before": iso(cutoff)}
        _, receipt, raw = await self._get_result("candles", params, with_receipt=True, with_raw=True)
        if timestamp(receipt["received_at"]) < started:
            raise BrokerError("CANDLE_CAPTURE_RECEIPT_INVALID")
        return {
            "schema_version": 1,
            "request": {"method": "GET", "origin": CANDLE_CAPTURE_ORIGIN,
                        "path": "/api/v1/candles", "query": dict(httpx.QueryParams(params))},
            "response": {"status": 200, **receipt, "body_size": len(raw)},
            "raw": raw,
        }

    async def candles(self, symbol: str, pages=1, before=None) -> list[Bar]:
        found = {}
        seen = {self._cursor_key(before)} if before else set()
        for _ in range(pages):
            params = {"symbol": symbol, "interval": "1m", "count": 200, "adjusted": "true"}
            if before:
                params["before"] = before
            result = await self.get("candles", params)
            self._merge_candle_page(found, result, symbol)
            nxt = self._next_candle_cursor(result, seen)
            if not nxt:
                break
            before = nxt
        return sorted(found.values(), key=lambda b: b.time)

    async def candle_history(self, symbol: str, *, before, start, max_pages=3):
        """Bounded historical repair reads through this existing token owner.

        ``start`` is the earliest requested minute end; ``before`` is the fixed
        known completed end boundary. Returned actual timestamps establish
        coverage: no inclusive/exclusive assumption about the vendor cursor.
        Page receipts contain only market-data hashes, times and counts.
        """
        started = utcnow()
        try:
            cutoff, earliest = timestamp(before), timestamp(start)
            if (
                not isinstance(symbol, str) or symbol not in self.c.symbols
                or not isinstance(max_pages, int) or isinstance(max_pages, bool) or not 1 <= max_pages <= 3
                or earliest > cutoff or cutoff > started
                or cutoff.second or cutoff.microsecond or earliest.second or earliest.microsecond
            ):
                raise ValueError("CANDLE_REQUEST_INVALID")
        except (ValueError, TypeError, AttributeError):
            raise BrokerError("CANDLE_REQUEST_INVALID") from None
        original_before, original_start = iso(cutoff), iso(earliest)
        cursor = original_before
        seen = {self._cursor_key(cursor)}
        found, receipts = {}, []
        previous_receipt = started
        start_reached = False
        stop_reason = "PAGE_LIMIT"
        for number in range(1, max_pages + 1):
            params = {"symbol": symbol, "interval": "1m", "count": 200, "adjusted": "true", "before": cursor}
            result, receipt = await self._get_result("candles", params, with_receipt=True)
            received = timestamp(receipt["received_at"])
            if received < previous_receipt:
                raise BrokerError("CANDLE_RECEIPT_INVALID")
            previous_receipt = received
            page = self._merge_candle_page(found, result, symbol)
            for bar in page:
                at = timestamp(bar.time)
                if at > cutoff or at > received:
                    raise BrokerError("CANDLE_RANGE_INVALID")
                if at.second or at.microsecond or (at >= earliest and bar.volume <= 0):
                    raise BrokerError("CANDLE_RESPONSE_INVALID")
            next_cursor = self._next_candle_cursor(result, seen)
            actual_times = [timestamp(bar.time) for bar in page]
            try:
                safe_before = iso(timestamp(cursor))
            except ValueError:
                safe_before = None
            receipts.append({
                "page": number, **receipt,
                "requested_before": safe_before,
                "cursor_sha256": hashlib.sha256(cursor.encode("utf-8")).hexdigest(),
                "next_cursor_sha256": hashlib.sha256(next_cursor.encode("utf-8")).hexdigest()
                if next_cursor else None,
                "bar_count": len(page), "unique_bars_so_far": len(found),
                "first_time": iso(min(actual_times)) if actual_times else None,
                "last_time": iso(max(actual_times)) if actual_times else None,
            })
            if actual_times and min(actual_times) <= earliest:
                start_reached, stop_reason = True, "START_REACHED"
                break
            if not next_cursor:
                stop_reason = "NO_MORE_PAGES"
                break
            cursor = next_cursor
        completed = utcnow()
        if completed < previous_receipt:
            raise BrokerError("CANDLE_RECEIPT_INVALID")
        return {
            "symbol": symbol, "start": original_start, "before": original_before,
            "started_at": iso(started), "completed_at": iso(completed),
            "bars": [bar for at, bar in sorted(found.items()) if original_start <= at <= original_before],
            "pages": receipts, "start_reached": start_reached, "stop_reason": stop_reason,
        }

    async def submit(self, order):
        raise BrokerError("LIVE_DISABLED: no broker mutation endpoint is exposed")

    async def close(self):
        await self.http.aclose()


class TossStream:
    URL = "wss://openapi-ws.tossinvest.com/ws/v1"

    def __init__(self, client: TossClient, *, personal=True):
        self.client = client
        self.personal = personal

    def declaration(self):
        d = [
            {"type": "trade:us", "codes": list(self.client.c.symbols)},
            {"type": "orderbook:us", "codes": list(self.client.c.symbols)},
        ]
        if self.personal and self.client.c.toss_account_seq:
            d.append({"type": "personal:order", "codes": [self.client.c.toss_account_seq]})
        return d

    async def run(self, on_message, on_status, reconcile):
        if getattr(self.client, "_coordinated_http", None) is not None:
            from backend.app.broker_coordination import CoordinationError
            from backend.app.broker_stream import SharedStream

            try:
                return await SharedStream(self.client, self.declaration()).run(on_message, on_status, reconcile)
            except CoordinationError as exc:
                raise BrokerError(str(exc)) from None
        attempts = 0
        while True:
            try:
                await on_status("RECONNECTING")
                token = await self.client.token()
                async with connect(
                    self.URL,
                    additional_headers={"Authorization": "Bearer " + token},
                    max_queue=1024,
                    ping_interval=30,
                    ping_timeout=15,
                    open_timeout=15,
                ) as ws:
                    await ws.send(json.dumps(self.declaration()))
                    ack = json.loads(await asyncio.wait_for(ws.recv(), 15))
                    if ack.get("type") != "subscriptions" or ack.get("rejected"):
                        raise BrokerError("SUBSCRIPTION_REJECTED")
                    await reconcile()
                    await on_status("CONNECTED")
                    attempts = 0

                    async def keepalive():
                        while True:
                            await asyncio.sleep(60)
                            await ws.send("PING")

                    ping = asyncio.create_task(keepalive())
                    try:
                        async for raw in ws:
                            msg = json.loads(raw)
                            if msg.get("type") == "error":
                                raise BrokerError("WS_SERVER_ERROR")
                            if msg.get("type") == "message":
                                await on_message(msg)
                    finally:
                        ping.cancel()
                        with suppress(asyncio.CancelledError):
                            await ping
            except asyncio.CancelledError:
                raise
            except Exception:
                await on_status("DISCONNECTED")
                attempts += 1
                await asyncio.sleep(min(30, 2 ** min(attempts - 1, 5)) + random.random())
