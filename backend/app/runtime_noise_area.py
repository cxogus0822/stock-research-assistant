"""Causal NoiseArea decisions for PAPER integration; no I/O, fills or broker.

The frozen study remains authoritative for its own OHLC replay. This module
only adapts completed prefixes to the same indicator/close decision rules.
Actual trade-price stops, sizing at the ask, partial fills, latency, calendar
freshness and lifecycle controls belong to the separate runtime integration.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta

from backend.app.domain import Bar, iso, timestamp
from backend.app.market import aggregate, calendar
from backend.app.sourced_strategies import entry, prepare

VERSION = "noise-area-prefix-v1"
SYMBOLS = {"SOXL", "TQQQ"}


class NoiseAreaError(ValueError):
    """Fixed validation codes; no credential or provider response contents."""


def _number(value, *, positive=False):
    try:
        return (type(value) in (float, int) and math.isfinite(value)
                and (value > 0 if positive else value >= 0))
    except OverflowError:
        return False


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise NoiseAreaError("NOISE_INVALID_DAY")
    try:
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError
        if not calendar().is_session(value):
            raise ValueError
        return value
    except (ValueError, KeyError):
        raise NoiseAreaError("NOISE_INVALID_DAY") from None


def _time(value):
    try:
        if isinstance(value, datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError
            return timestamp(value.isoformat())
        return timestamp(value)
    except (ValueError, TypeError, AttributeError, OverflowError):
        raise NoiseAreaError("NOISE_AWARE_TIME_REQUIRED") from None


def bounds(day, opening, closing):
    day = _day(day)
    start, end = _time(opening), _time(closing)
    expected = (calendar().session_open(day).to_pydatetime(),
                calendar().session_close(day).to_pydatetime())
    if (start, end) != expected:
        raise NoiseAreaError("NOISE_CALENDAR_MISMATCH")
    return start, end


def normalize_seed(seed, *, before_day):
    """Copy exactly 14 complete prior sessions; gaps between valid days are OK."""
    before_day = _day(before_day)
    if not isinstance(seed, (list, tuple)) or len(seed) != 14:
        raise NoiseAreaError("NOISE_SEED_REQUIRES_14_SESSIONS")
    result = []
    for item in seed:
        if not isinstance(item, dict) or set(item) != {"day", "moves"}:
            raise NoiseAreaError("NOISE_INVALID_SEED")
        day = _day(item["day"])
        if day >= before_day or result and day <= result[-1]["day"]:
            raise NoiseAreaError("NOISE_FUTURE_OR_UNORDERED_SEED")
        if not isinstance(item["moves"], dict):
            raise NoiseAreaError("NOISE_INVALID_SEED")
        moves = {}
        for key, value in item["moves"].items():
            if isinstance(key, str) and re.fullmatch(r"[1-9][0-9]*", key):
                minute = int(key)
            elif type(key) is int:
                minute = key
            else:
                raise NoiseAreaError("NOISE_INVALID_SEED")
            if minute in moves or not _number(value):
                raise NoiseAreaError("NOISE_INVALID_SEED")
            moves[minute] = value
        start = calendar().session_open(day).to_pydatetime()
        end = calendar().session_close(day).to_pydatetime()
        total = int((end - start).total_seconds() / 60)
        if set(moves) != set(range(5, total + 1, 5)):
            raise NoiseAreaError("NOISE_INCOMPLETE_SEED")
        result.append({"day": day, "moves": moves})
    return result


def completed_bars(day, prefix, *, as_of, opening, closing, symbol="SOXL", interval=1):
    """Validate a complete opening prefix, then aggregate only closed 5m bars.

    Zero-volume individual minutes are allowed; a completed 5m candle must have
    positive total volume, matching the frozen finalized-session quality rule.
    No missing minutes, future bars or artificial prices are silently filled.
    """
    if symbol not in SYMBOLS or type(interval) is not int or interval not in (1, 5):
        raise NoiseAreaError("NOISE_INPUT_FORMAT_INVALID")
    start, end = bounds(day, opening, closing)
    cutoff = min(_time(as_of), end)
    if cutoff < start or not isinstance(prefix, (list, tuple)):
        raise NoiseAreaError("NOISE_INVALID_PREFIX")
    previous = start
    for bar in prefix:
        if not isinstance(bar, Bar) or bar.symbol != symbol:
            raise NoiseAreaError("NOISE_INVALID_BAR")
        if (any(not _number(getattr(bar, key), positive=True) for key in ("open", "high", "low", "close"))
                or not _number(bar.volume)):
            raise NoiseAreaError("NOISE_INVALID_BAR")
        try:
            bar.validate()
        except (ValueError, TypeError, OverflowError):
            raise NoiseAreaError("NOISE_INVALID_BAR") from None
        at = _time(bar.time)
        if at != previous + timedelta(minutes=interval):
            raise NoiseAreaError("NOISE_INCOMPLETE_OR_UNORDERED_PREFIX")
        if at > cutoff:
            raise NoiseAreaError("NOISE_FUTURE_OR_OUTSIDE_SESSION_BAR")
        previous = at
    bars = aggregate(list(prefix), 5) if interval == 1 else list(prefix)
    for bar in bars:
        try:
            bar.validate()
        except (ValueError, TypeError, OverflowError):
            raise NoiseAreaError("NOISE_AGGREGATE_NONFINITE") from None
        if bar.volume <= 0:
            raise NoiseAreaError("NOISE_ZERO_VOLUME_FIVE_MINUTE_BAR")
    return bars


def _daily_context(daily, dividends, *, day, received_at, as_of):
    if not isinstance(daily, (list, tuple)) or not isinstance(dividends, dict):
        raise NoiseAreaError("NOISE_DAILY_CONTEXT_INVALID")
    prior, seen = [], set()
    for raw in daily:
        if not isinstance(raw, dict) or not isinstance(raw.get("date"), str):
            raise NoiseAreaError("NOISE_DAILY_CONTEXT_INVALID")
        # Future/current daily OHLC cannot influence a completed-prefix signal.
        if raw["date"] >= day:
            continue
        dated = _day(raw["date"])
        if dated in seen:
            raise NoiseAreaError("NOISE_DAILY_CONTEXT_INVALID")
        seen.add(dated)
        values = {key: raw.get(key) for key in ("open", "high", "low", "close")}
        if (any(not _number(v, positive=True) for v in values.values())
                or values["high"] < max(values.values())
                or values["low"] > min(values.values())):
            raise NoiseAreaError("NOISE_DAILY_CONTEXT_INVALID")
        prior.append({"date": dated, **values})
    prior.sort(key=lambda item: item["date"])
    previous_day = str(calendar().previous_session(day).date())
    if not prior or prior[-1]["date"] != previous_day:
        raise NoiseAreaError("NOISE_PREVIOUS_DAILY_CLOSE_MISSING")
    received = _time(received_at)
    if received > _time(as_of) or received < calendar().session_close(previous_day).to_pydatetime():
        raise NoiseAreaError("NOISE_DAILY_SNAPSHOT_NOT_FINALIZED_OR_FUTURE")
    known = {}
    for event_day, amount in dividends.items():
        if not isinstance(event_day, str):
            raise NoiseAreaError("NOISE_DIVIDEND_CONTEXT_INVALID")
        if event_day > day:
            continue
        _day(event_day)
        if not _number(amount):
            raise NoiseAreaError("NOISE_DIVIDEND_CONTEXT_INVALID")
        known[event_day] = amount
    return prior, known


def build_row(day, prefix, seed, daily, dividends, *, daily_received_at, as_of, opening, closing,
              symbol="SOXL", interval=1):
    """Return the latest completed 5m row without adding today's partial seed.

    Inputs must share a documented price-adjustment basis. This function never
    retroactively applies future splits. The caller freezes source provenance,
    deduplicates row.bar.time and checks the live feed's freshness separately.
    """
    start, end = bounds(day, opening, closing)
    archive = normalize_seed(seed, before_day=day)
    prior, known = _daily_context(daily, dividends, day=day, received_at=daily_received_at, as_of=as_of)
    bars = completed_bars(day, prefix, as_of=as_of, opening=start, closing=end,
                          symbol=symbol, interval=interval)
    if not bars:
        return None
    try:
        rows, _partial_archive = prepare([(day, bars)], prior, known, 5, seed=archive)
    except (ArithmeticError, ValueError):
        raise NoiseAreaError("NOISE_CALCULATION_INVALID") from None
    row = dict(rows[-1])
    at = timestamp(row["bar"].time)
    # prepare's list length describes an offline full session. At runtime the
    # exchange calendar, not the number of bars received so far, supplies these.
    row.update(has_next=at < end, next_open_is_last=at == end - timedelta(minutes=5))
    validate_row(row)
    return row


def append_completed_session(seed, day, prefix, *, as_of, opening, closing,
                             symbol="SOXL", interval=1):
    start, end = bounds(day, opening, closing)
    archive = normalize_seed(seed, before_day=day)
    if _time(as_of) < end:
        raise NoiseAreaError("NOISE_SESSION_NOT_COMPLETE")
    bars = completed_bars(day, prefix, as_of=as_of, opening=start, closing=end,
                          symbol=symbol, interval=interval)
    expected = int((end - start).total_seconds() / 300)
    if (len(bars) != expected or not prefix or timestamp(prefix[-1].time) != end):
        raise NoiseAreaError("NOISE_SESSION_NOT_COMPLETE")
    moves = {int((timestamp(bar.time) - start).total_seconds() / 60):
             abs(bar.close / bars[0].open - 1) for bar in bars}
    if any(not _number(value) for value in moves.values()):
        raise NoiseAreaError("NOISE_CALCULATION_INVALID")
    return (archive + [{"day": day, "moves": moves}])[-14:]


def validate_row(row):
    try:
        bar = row["bar"]
        if not isinstance(bar, Bar) or bar.symbol not in SYMBOLS:
            raise ValueError
        bar.validate()
        if (any(not _number(getattr(bar, key), positive=True)
                for key in ("open", "high", "low", "close", "volume"))
                or any(type(value) is float and not math.isfinite(value) for value in row.values())):
            raise ValueError
        day = _day(row["day"])
        start, end = calendar().session_open(day).to_pydatetime(), calendar().session_close(day).to_pydatetime()
        at = timestamp(bar.time)
        if (not start < at <= end or row["interval"] != 5 or type(row["interval"]) is not int
                or type(row["minute"]) is not int or row["minute"] % 5
                or row["minute"] != (at - start).total_seconds() / 60
                or type(row["total_minutes"]) is not int
                or row["total_minutes"] != (end - start).total_seconds() / 60
                or type(row["has_next"]) is not bool or row["has_next"] != (at < end)
                or type(row["next_open_is_last"]) is not bool
                or row["next_open_is_last"] != (at == end - timedelta(minutes=5))):
            raise ValueError
        for key in ("upper", "vwap"):
            if row[key] is not None and not _number(row[key], positive=True):
                raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise NoiseAreaError("NOISE_ROW_INVALID") from None


def decision(row, *, quantity, equity, day_start_equity, daily_halted,
             entries, last_flat_at=None, pending=False):
    """Close-observed intent only; planned quantity is not a fill guarantee.

    The fixed 0.3% minimum stop distance and two entries/day follow the frozen
    candidate. Runtime execution must further apply cash, spread, fees, actual
    initial-stop risk and partial-fill constraints. No OHLC-low stop is inferred.
    """
    if (type(quantity) is not int or quantity < 0 or type(entries) is not int or entries < 0
            or not _number(equity) or not _number(day_start_equity, positive=True)
            or type(daily_halted) is not bool or type(pending) is not bool):
        raise NoiseAreaError("NOISE_LEDGER_CONTROLS_INVALID")
    validate_row(row)
    bar = row["bar"]
    now = timestamp(bar.time)
    last_exit = _time(last_flat_at) if last_flat_at is not None else None
    if last_exit is not None and last_exit > now:
        raise NoiseAreaError("NOISE_FUTURE_EXIT")
    halted = daily_halted or equity < day_start_equity * .98
    default = dict(signal="WAIT", reason="hold", decision_at=iso(now),
                   daily_halted=halted, stop=None, planned_quantity=0)

    def result(reason, signal="WAIT", **extra):
        return {**default, "reason": reason, "signal": signal, **extra}

    if pending:
        return result("pending")
    if quantity:
        if halted:
            return result("daily_loss_guard", "SELL")
        if (row["minute"] % 30 == 0 and row["upper"] is not None and row["vwap"] is not None
                and bar.close <= max(row["upper"], row["vwap"])):
            return result("band_vwap_exit", "SELL")
        if row["next_open_is_last"]:
            return result("session_exit", "SELL")
        return default
    if halted:
        return result("daily_loss_guard")
    if entries >= 2:
        return result("entry_limit")
    if last_exit is not None and (now - last_exit).total_seconds() < 1800:
        return result("cooldown")
    reason, support = entry(row, "noise_area")
    if reason != "BUY":
        return result(reason)
    stop = min(support, bar.close * .997)
    distance = bar.close - stop
    if not _number(distance, positive=True):
        raise NoiseAreaError("NOISE_CALCULATION_INVALID")
    caps = (equity * .20 / bar.close, equity * .005 / distance)
    if any(not _number(value) for value in caps):
        raise NoiseAreaError("NOISE_CALCULATION_INVALID")
    planned = math.floor(min(caps))
    if planned <= 0:
        return result("insufficient_integer_risk_budget")
    return result("noise_area", "BUY", stop=stop, planned_quantity=planned)
