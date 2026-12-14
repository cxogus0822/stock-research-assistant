"""Real read adapter -> paged validation -> immutable archive, with fake HTTP only."""
import time
from datetime import timedelta

import httpx
import pytest

import backend.app.noise_toss_history as history
import backend.app.toss as toss_module
from backend.app.config import Settings
from backend.app.noise_toss_archive import load_toss_history, publish_toss_history
from backend.app.toss import BrokerError, TossClient
from tests.test_noise_toss_history_contract import full_session


def client_fixture(monkeypatch, *, second_status=200):
    captures, options = full_session()
    requests, clock = [], [options["before"] + timedelta(minutes=9)]
    monkeypatch.setattr(toss_module, "utcnow", lambda: clock[0])
    monkeypatch.setattr(history, "utcnow", lambda: clock[0])

    async def no_wait(_):
        pass

    monkeypatch.setattr(toss_module.asyncio, "sleep", no_wait)

    def handler(request):
        index = len(requests)
        assert request.method == "GET" and request.url.path == "/api/v1/candles"
        assert request.url.host == "openapi.tossinvest.com"
        assert "x-tossinvest-account" not in request.headers
        assert dict(request.url.params) == captures[index]["request"]["query"]
        requests.append(request)
        clock[0] += timedelta(minutes=1)
        return httpx.Response(second_status if index == 1 else 200, content=captures[index]["raw"])

    client = TossClient(Settings(_env_file=None, dry_run=True, data_source="toss"),
                        transport=httpx.MockTransport(handler))
    client._token, client._expires = "synthetic-cached-token", time.monotonic() + 3600
    return client, captures, options, requests, clock


async def test_actual_read_client_pages_and_preserved_bytes_reopen_as_same_complete_session(tmp_path, monkeypatch):
    client, expected, options, requests, clock = client_fixture(monkeypatch)
    saved = []

    async def sink(capture):
        path = tmp_path / f"received-{len(saved)}.json"
        path.write_bytes(capture["raw"])
        saved.append(path)
        assert len(requests) == len(saved)

    try:
        collected = await history.collect_history(client, on_capture=sink,
            **{key: value for key, value in options.items() if key != "as_of"})
        assert not client.http.is_closed  # The collector borrows the existing owner.
    finally:
        await client.close()
    assert len(requests) == len(saved) == 2
    assert [path.read_bytes() for path in saved] == [capture["raw"] for capture in expected]
    assert collected["report"]["complete"] is True
    assert len(collected["report"]["rows"]) == 390
    assert collected["report"]["duplicate_rows"] == 1
    archived = publish_toss_history(tmp_path / "archive", collected["captures"],
        **{**options, "as_of": clock[0]})
    reloaded = load_toss_history(tmp_path / "archive", archived.archive_id, as_of=clock[0])
    assert reloaded.captures() == collected["captures"]
    assert reloaded.report() == collected["report"]
    assert reloaded.report()["runtime_eligible"] is False


async def test_failed_later_get_keeps_awaited_prior_capture_and_returns_no_fabricated_history(tmp_path, monkeypatch):
    client, expected, options, requests, _ = client_fixture(monkeypatch, second_status=400)
    path = tmp_path / "received-first.json"

    async def sink(capture):
        assert not path.exists()
        path.write_bytes(capture["raw"])

    try:
        with pytest.raises(BrokerError, match="^API_HTTP_400$"):
            await history.collect_history(client, on_capture=sink,
                **{key: value for key, value in options.items() if key != "as_of"})
        assert not client.http.is_closed
    finally:
        await client.close()
    assert len(requests) == 2
    assert path.read_bytes() == expected[0]["raw"]


async def test_page_limit_returns_actual_partial_coverage_without_fetching_an_extra_page(monkeypatch):
    client, _, options, requests, _ = client_fixture(monkeypatch)
    try:
        collected = await history.collect_history(client,
            **{key: value for key, value in options.items() if key not in {"as_of", "max_pages"}}, max_pages=1)
    finally:
        await client.close()
    assert len(requests) == len(collected["captures"]) == 1
    assert collected["report"]["stop_reason"] == "PAGE_LIMIT"
    assert collected["report"]["complete"] is False
    assert len(collected["report"]["rows"]) == 200
    assert len(collected["report"]["missing_times"]) == 190


@pytest.mark.parametrize("change", [
    {"symbol": "AAPL"}, {"interval": "5m"}, {"max_pages": True}, {"max_pages": 129},
    {"max_pages": 0}, {"start": "2026-08-03T13:30:00+00:00"},
    {"before": "2026-08-03T20:01:00+00:00"}, {"before": "2026-08-03T20:00:00"},
    {"start": "2026-08-02T13:31:00+00:00"}, {"start": "2026-01-02T14:31:00+00:00"},
    {"interval": "1d"}, {"on_capture": False},
])
async def test_invalid_collection_window_or_budget_is_rejected_before_any_auth_or_read(monkeypatch, change):
    client, _, options, requests, _ = client_fixture(monkeypatch)

    async def forbidden_token():
        pytest.fail("Invalid history request tried to authenticate")

    monkeypatch.setattr(client, "token", forbidden_token)
    try:
        with pytest.raises(history.TossHistoryError):
            await history.collect_history(client,
                **{**{key: value for key, value in options.items() if key != "as_of"}, **change})
    finally:
        await client.close()
    assert requests == []
