"""UTC end-stamped bars. XNYS calendar handles holidays, DST and early closes."""

import math
import random
from datetime import timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from backend.app.domain import Bar, iso, timestamp

NY = ZoneInfo("America/New_York")


@lru_cache(maxsize=1)
def calendar():
    return xcals.get_calendar("XNYS")


def session(t) -> dict:
    day = t.astimezone(NY).date().isoformat()
    cal = calendar()
    try:
        if not cal.is_session(day):
            return {"open": False, "minutes_left": 0, "day": day}
        start, end = cal.session_open(day).to_pydatetime(), cal.session_close(day).to_pydatetime()
        return {
            "open": start <= t < end,
            "minutes_left": max(0, (end - t).total_seconds() / 60),
            "day": day,
            "start": iso(start),
            "end": iso(end),
        }
    except (ValueError, KeyError):
        return {"open": False, "minutes_left": 0, "day": day}


def regular_bar(b: Bar) -> bool:
    s = session(timestamp(b.time) - timedelta(microseconds=1))
    return s["open"]


def market_for_state(state: dict, now) -> dict:
    local = session(now)
    if state.get("source") != "toss":
        return local
    today = (state.get("broker_account") or {}).get("calendar", {}).get("today", {})
    if today.get("date") != now.astimezone(NY).date().isoformat():
        return {**local, "open": False, "minutes_left": 0, "error": "BROKER_CALENDAR_UNAVAILABLE"}
    regular = today.get("regularMarket")
    if not regular:
        return {**local, "open": False, "minutes_left": 0}
    start, end = timestamp(regular["startTime"]), timestamp(regular["endTime"])
    return {
        **local,
        "open": local["open"] and start <= now < end,
        "minutes_left": min(local["minutes_left"], max(0, (end - now).total_seconds() / 60)),
    }


class BarBuilder:
    def __init__(self, minutes=1):
        self.seconds = minutes * 60
        self.active: dict[str, Bar] = {}
        self.last: dict[str, object] = {}

    def tick(self, symbol: str, t, price: float, volume: float) -> Bar | None:
        if not math.isfinite(price) or price <= 0 or not math.isfinite(volume) or volume < 0:
            raise ValueError("INVALID_TICK")
        if symbol in self.last and t < self.last[symbol]:
            raise ValueError("OUT_OF_ORDER_TICK")
        self.last[symbol] = t
        end = t.fromtimestamp((int(t.timestamp()) // self.seconds + 1) * self.seconds, t.tzinfo)
        key = iso(end)
        old = self.active.get(symbol)
        if old and old.time == key:
            self.active[symbol] = Bar(
                symbol,
                key,
                old.open,
                max(price, old.high),
                min(price, old.low),
                price,
                old.volume + volume,
                "provisional_ticks",
            )
            return None
        self.active[symbol] = Bar(symbol, key, price, price, price, price, volume, "provisional_ticks")
        return old  # Never fill missing minutes with invented prices.


def aggregate(bars: list[Bar], minutes: int) -> list[Bar]:
    groups: dict[tuple, list[Bar]] = {}
    for b in bars:
        t = timestamp(b.time)
        end = math.ceil(t.timestamp() / (minutes * 60)) * minutes * 60
        groups.setdefault((b.symbol, end), []).append(b)
    out = []
    for (symbol, end), group in groups.items():
        group.sort(key=lambda b: b.time)
        if (
            len(group) != minutes
            or (timestamp(group[-1].time) - timestamp(group[0].time)).total_seconds() != (minutes - 1) * 60
        ):
            continue
        out.append(
            Bar(
                symbol,
                iso(timestamp(group[-1].time).fromtimestamp(end, NY)),
                group[0].open,
                max(b.high for b in group),
                min(b.low for b in group),
                group[-1].close,
                sum(b.volume for b in group),
                group[-1].source,
            )
        )
    return sorted(out, key=lambda b: b.time)


def synthetic_bars(days=8, seed=42, start="2026-08-03") -> list[Bar]:
    """Explicit synthetic test fixture. No market performance claims."""
    rng = random.Random(seed)
    prices = dict(zip(("SOXL", "QQQ", "SMH", "NVDA", "AMD", "AVGO"), (42, 610, 325, 175, 165, 320)))
    sessions = calendar().sessions_in_range(
        pd.Timestamp(start), pd.Timestamp(start) + pd.Timedelta(days=days * 2 + 5)
    )[:days]
    out = []
    for day in sessions:
        begin = calendar().session_open(day).to_pydatetime()
        count = int((calendar().session_close(day).to_pydatetime() - begin).total_seconds() / 60)
        for i in range(count):
            market = rng.gauss(0, 0.00065) + 0.00012 * math.sin(i / 36)
            for symbol, p in list(prices.items()):
                change = market * (2.4 if symbol == "SOXL" else 1) + rng.gauss(0, 0.00055)
                close = p * (1 + change)
                wiggle = p * abs(rng.gauss(0.0006, 0.00035))
                out.append(
                    Bar(
                        symbol,
                        iso(begin + timedelta(minutes=i + 1)),
                        p,
                        max(p, close) + wiggle,
                        min(p, close) - wiggle,
                        close,
                        float(rng.randint(12000, 150000)),
                        "synthetic",
                    )
                )
                prices[symbol] = close
    return out
