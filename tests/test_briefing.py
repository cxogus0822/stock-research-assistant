import hashlib
import json
import socket
from datetime import datetime, timezone

import pytest

from backend.app.briefing import (
    broker_inputs,
    normalize_holdings,
    normalize_prices,
    number,
    parse_news,
    render_page,
    save_briefing,
)
from backend.app.config import Settings
from backend.app.toss import BrokerError

NOW = datetime(2026, 9, 28, 3, tzinfo=timezone.utc)


def feed(*items):
    return ("<rss><channel>" + "".join(
        f"<item><title>{title}</title><link>{url}</link><pubDate>{date}</pubDate></item>"
        for title, url, date in items) + "</channel></rss>").encode()


def test_news_window_timezone_future_dedup():
    r = parse_news(feed(
        ("valid", "https://news.google.com/1", "Mon, 28 Sep 2026 08:00:00 +0900"),
        ("valid", "https://news.google.com/2", "Sun, 27 Sep 2026 23:00:00 +0000"),
        ("old", "https://news.google.com/3", "Sun, 27 Sep 2026 02:59:59 +0000"),
        ("future", "https://news.google.com/4", "Mon, 28 Sep 2026 04:00:00 +0000"),
        ("bad", "javascript:alert(1)", "Mon, 28 Sep 2026 02:00:00 +0000"),
        ("no date", "https://news.google.com/5", "oops"),
    ), NOW, "SOXL")
    assert len(r) == 1
    assert r[0]["published_kst"].startswith("2026-09-28T08:00")


def test_news_requires_timezone_and_safe_xml():
    assert parse_news(feed(("x", "https://news.google.com/1", "28 Sep 2026 02:00:00")), NOW, "SOXL") == []
    with pytest.raises(ValueError):
        parse_news(b'<!DOCTYPE x [<!ENTITY foo "secret">]><rss/>', NOW, "SOXL")


def test_news_sort_is_absolute_time_and_capped():
    r = parse_news(feed(*[(str(i), f"https://news.google.com/{i}", f"Mon, 28 Sep 2026 0{i}:00:00 +0000")
                         for i in range(4)]), NOW, "TQQQ")
    assert [a["title"] for a in r] == ["3", "2", "1"]


def test_no_unknown_or_stale_price_as_live():
    r = normalize_prices([
        {"symbol": "SOXL", "lastPrice": "10", "timestamp": "2026-09-28T02:59:00Z", "currency": "USD"},
        {"symbol": "TQQQ", "lastPrice": "NaN", "timestamp": "2026-09-25T02:59:00Z"},
        {"symbol": "QQQ", "lastPrice": "15"},
    ], NOW, ["SOXL", "TQQQ", "QQQ"])
    assert r[0]["status"] == "RECENT"
    assert r[1]["price"] is None and r[1]["status"] == "OLD_OR_UNKNOWN"
    assert r[2]["quote_at"] is None and r[2]["status"] == "OLD_OR_UNKNOWN"


@pytest.mark.parametrize("v", [True, "NaN", "inf", None, "bad"])
def test_bad_numbers_are_not_zero(v):
    assert number(v) is None


def test_account_secrets_not_serialized():
    r = normalize_holdings({"accountSeq": "SECRET", "items": [{"symbol": "SOXL", "quantity": "2",
                           "accountSeq": "SECRET", "token": "SECRET", "name": "SOXL"}]})
    assert "SECRET" not in json.dumps(r)
    assert r[0]["average_price"] is None


class FakeClient:
    calls = []

    def __init__(self, config):
        self.calls = []
        FakeClient.last = self

    async def holdings(self):
        self.calls.append("holdings")
        return {"items": []}

    async def get(self, path, params, account=False):
        assert path in ("prices", "buying-power")
        self.calls.append(path)
        return [] if path == "prices" else {"cashBuyingPower": "42"}

    async def close(self):
        self.closed = True


async def test_live_path_is_read_only_and_lock_released():
    c = Settings(_env_file=None, toss_account_seq="test")
    r = await broker_inputs(c, NOW, ["SOXL"], FakeClient)
    assert r["account_status"] == "FETCHED"
    assert FakeClient.last.calls == ["holdings", "prices", "buying-power", "buying-power"]
    assert FakeClient.last.closed
    with socket.socket() as lock:
        lock.bind(("127.0.0.1", 18764))


async def test_auth_failure_does_not_retry_other_endpoints():
    class Denied(FakeClient):
        async def holdings(self):
            raise BrokerError("AUTH_HTTP_403")
    r = await broker_inputs(Settings(_env_file=None, toss_account_seq="test"), NOW, ["SOXL"], Denied)
    assert r["errors"] == ["holdings:AUTH_HTTP_403"]
    assert r["holdings"] is None and r["prices"] == []
    assert FakeClient.last.calls == []


async def test_engine_owner_prevents_second_client(tmp_path):
    with socket.socket() as lock:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            lock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        lock.bind(("127.0.0.1", 18764))
        def forbidden(_):
            pytest.fail("another token client must not be created")
        r = await broker_inputs(Settings(_env_file=None, database_url=f"sqlite:///{tmp_path}/missing.db"),
                                NOW, ["SOXL"], forbidden)
    assert r["mode"] == "ENGINE_CACHE"
    assert r["account_status"] == "UNAVAILABLE"
    assert not (tmp_path / "missing.db").exists()


def test_html_escape_and_immutable_runs(tmp_path):
    data = {"generated_at": NOW.isoformat(), "symbols": ["SOXL"], "news": [],
            "broker": {"holdings": [{"symbol": "SOXL", "name": "<script>alert(1)</script>",
                                      "quantity": 1, "average_price": 1, "snapshot_price": 1, "currency": "USD"}],
                       "mode": "TOSS_READ_ONLY", "account_status": "FETCHED", "account_at": NOW.isoformat(), "prices": [],
                       "buying_power": [], "errors": []}}
    page = render_page(data)
    assert "<script>" not in page
    assert "&lt;script&gt;" in page
    first = save_briefing(tmp_path, data)
    original = (first / "inputs.json").read_bytes()
    assert json.loads((first / "manifest.json").read_text())["inputs_sha256"] == hashlib.sha256(original).hexdigest()
    second = save_briefing(tmp_path, data)
    assert first != second and (first / "inputs.json").read_bytes() == original
