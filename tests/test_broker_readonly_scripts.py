"""Small script preflight/lifecycle regressions: fake broker, no real credentials."""
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import scripts.fetch_research_sessions as history
import scripts.research as research


def forbid_broker_setup(monkeypatch, target):
    def forbidden(*_args, **_kwargs):
        pytest.fail("Invalid input reached credentials or broker creation")
    monkeypatch.setattr(target, "Settings", forbidden)
    monkeypatch.setattr(target, "broker_session", forbidden)


@pytest.mark.asyncio
async def test_all_historical_dates_are_checked_before_first_broker_setup(tmp_path, monkeypatch):
    forbid_broker_setup(monkeypatch, history)
    cutoff = datetime(2026, 10, 27, 1, tzinfo=timezone.utc)
    closes = [datetime(2026, 10, 26, 20, tzinfo=timezone.utc),
              datetime(2026, 10, 27, 20, tzinfo=timezone.utc)]
    checked = []

    class FakeCalendar:
        def sessions_in_range(self, start, end):
            assert (start, end) == ("2026-10-26", "2026-10-27")
            return [0, 1]

        def session_open(self, day):
            value = closes[day].replace(hour=13, minute=30)
            return SimpleNamespace(to_pydatetime=lambda: value)

        def session_close(self, day):
            checked.append(day)
            return SimpleNamespace(to_pydatetime=lambda: closes[day])

    monkeypatch.setattr(history, "calendar", FakeCalendar)
    monkeypatch.setattr(history, "utcnow", lambda: cutoff)
    output = tmp_path / "never-created" / "bars.csv"
    with pytest.raises(ValueError, match="COMPLETED_SESSIONS_ONLY"):
        await history.fetch("2026-10-26", "2026-10-27", output, runtime=object())
    assert checked == [0, 1]  # Even the earlier completed date was never downloaded.
    assert not output.parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("start,end", [("2026-10-28", "2026-10-26"), ("not-a-date", "2026-10-26")])
async def test_bad_historical_range_is_rejected_before_setup(tmp_path, monkeypatch, start, end):
    forbid_broker_setup(monkeypatch, history)
    output = tmp_path / "never-created" / "bars.csv"
    with pytest.raises(ValueError):
        await history.fetch(start, end, output, runtime=object())
    assert not output.parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("pages", [0, -1, True, 1.5])
async def test_invalid_download_pages_do_not_open_a_broker_session(monkeypatch, pages):
    forbid_broker_setup(monkeypatch, research)
    with pytest.raises(ValueError, match="INVALID_RESEARCH_PAGES"):
        await research.download(None, pages, runtime=object())


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_second", [False, True])
async def test_download_uses_one_background_scope_and_closes_on_failure(monkeypatch, fail_second):
    config = SimpleNamespace(symbols=["SOXL", "TQQQ"])
    runtime = object()
    events = []

    class FakeClient:
        async def candles(self, symbol, *, pages):
            events.append((symbol, pages))
            if fail_second and symbol == "TQQQ":
                raise RuntimeError("FAKE_CANDLE_FAILURE")
            return [symbol + "-bar"]

    @asynccontextmanager
    async def session(received, **options):
        assert received is config
        assert options == {"runtime": runtime, "client_factory": research.TossClient, "priority": "background"}
        events.append("open")
        try:
            yield FakeClient()
        finally:
            events.append("close")

    monkeypatch.setattr(research, "broker_session", session)
    if fail_second:
        with pytest.raises(RuntimeError, match="FAKE_CANDLE_FAILURE"):
            await research.download(config, 3, runtime=runtime)
    else:
        assert await research.download(config, 3, runtime=runtime) == ["SOXL-bar", "TQQQ-bar"]
    assert events == ["open", ("SOXL", 3), ("TQQQ", 3), "close"]

