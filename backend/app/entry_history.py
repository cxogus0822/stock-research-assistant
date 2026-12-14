"""Runtime-only gate for the complete 1-minute inputs used by entry indicators.

Current operational strategies use session VWAP, up to 100 closes, and at least
21 recent minutes. A missing older minute or opening prefix remains meaningful
even after the short warmup window has recovered. This gate does not synthesize
bars, approve quarantined history, or change frozen research implementations.

Every required input gets the same whole-session check. This is deliberately
stricter than the minimum for rule-strategy context features that use only six
recent bars; it is a conservative input-quality policy, not indicator math.
The engine's 900 retained rows can hold a full 390-minute session. A midday cold
start fetching only 200 REST rows can lack the opening prefix and remain blocked
until explicitly validated complete history is available or a later complete
session is observed. Rewarming 21 minutes alone does not repair that prefix.
"""

from datetime import timedelta

from backend.app.domain import iso, timestamp
from backend.app.market import NY, session
from backend.app.strategies import DEFAULT_CONTEXT, STRATEGIES

VERSION = "complete-session-entry-v1"
MINIMUM_MINUTES = 21


def required_inputs(strategy, configured_symbols):
    if strategy == "directional":
        return tuple(dict.fromkeys(configured_symbols))
    implementation = STRATEGIES.get(strategy)
    if implementation is None:
        return ()
    return tuple(
        dict.fromkeys(
            (
                getattr(implementation, "target_symbol", "SOXL"),
                *getattr(implementation, "context_symbols", DEFAULT_CONTEXT),
            )
        )
    )


def evaluate_entry_history(history, *, symbols, now, stale_seconds):
    market = session(now)
    result = {
        "version": VERSION,
        "status": "BLOCKED",
        "block": "ENTRY_HISTORY_UNAVAILABLE",
        "checked_at": iso(now),
        "session_day": market["day"],
        "required_symbols": list(symbols),
        "minimum_minutes": MINIMUM_MINUTES,
        "expected_minutes": 0,
        "decision_time": None,
        "symbols": {},
    }
    if not symbols or not market.get("open") or not market.get("start"):
        return result
    start, end = timestamp(market["start"]), timestamp(market["end"])
    last = min(now.replace(second=0, microsecond=0), end)
    expected = int((last - start).total_seconds() // 60)
    result.update(expected_minutes=max(0, expected), decision_time=iso(last))
    if expected < MINIMUM_MINUTES:
        result["block"] = "ENTRY_HISTORY_WARMUP"
        return result
    if not 0 <= (now - last).total_seconds() <= stale_seconds:
        result["block"] = "ENTRY_HISTORY_STALE"
        return result
    target_times = [start + timedelta(minutes=i) for i in range(1, expected + 1)]
    for symbol in symbols:
        current = []
        try:
            for bar in history.get(symbol, []):
                at = timestamp(bar.time)
                if at > now:
                    raise ValueError("FUTURE_BAR")
                if at.astimezone(NY).date().isoformat() != market["day"]:
                    continue
                bar.validate()
                if bar.symbol != symbol or at.second or at.microsecond or not start < at <= end:
                    raise ValueError("NOT_REGULAR_ONE_MINUTE_BAR")
                current.append(at)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            result["symbols"][symbol] = {"complete": False, "reason": "INVALID_BAR"}
            result["block"] = "ENTRY_HISTORY_INVALID"
            return result
        if any(b <= a for a, b in zip(current, current[1:])):
            result["symbols"][symbol] = {"complete": False, "reason": "DUPLICATE_OR_UNORDERED"}
            result["block"] = "ENTRY_HISTORY_INVALID"
            return result
        complete = current == target_times
        result["symbols"][symbol] = {
            "complete": complete,
            "observed_minutes": len(current),
            "missing_minutes": len(set(target_times) - set(current)),
            "first": iso(current[0]) if current else None,
            "last": iso(current[-1]) if current else None,
        }
        if not complete:
            result["block"] = "ENTRY_HISTORY_INCOMPLETE"
            return result
    result.update(status="READY", block=None)
    return result


def entry_history_block(state, now, stale_seconds, required_symbols=()):
    if state.get("source") != "toss":
        return None
    quality = state.get("entry_history") or {}
    if quality.get("version") != VERSION or quality.get("status") != "READY":
        return quality.get("block") or "ENTRY_HISTORY_UNAVAILABLE"
    if not set(required_symbols).issubset(quality.get("required_symbols", [])):
        return "ENTRY_HISTORY_UNAVAILABLE"
    if any(
        state.get("price_validation", {}).get(symbol, {}).get("status") == "QUARANTINED"
        for symbol in quality.get("required_symbols", [])
    ):
        return "PRICE_JUMP_QUARANTINED"
    try:
        at = timestamp(quality["decision_time"])
        if state.get("history_repair_wait_after") and at <= timestamp(state["history_repair_wait_after"]):
            return "HISTORY_REPAIR_WAIT_NEW_BAR"
        if (
            quality["session_day"] != now.astimezone(NY).date().isoformat()
            or not 0 <= (now - at).total_seconds() <= stale_seconds
            or not session(now).get("open")
        ):
            return "ENTRY_HISTORY_STALE"
    except (KeyError, ValueError, TypeError):
        return "ENTRY_HISTORY_UNAVAILABLE"
    return None


class EntryRiskGuard:
    """Wrap only the runtime entry check; protective sells do not use this gate."""

    def __init__(self, delegate):
        self.delegate, self.c = delegate, delegate.c

    def quantity(self, *args, **kwargs):
        return self.delegate.quantity(*args, **kwargs)

    def check(self, state, price, now, last_tick, connected, quantity, pending=False):
        existing = self.delegate.check(state, price, now, last_tick, connected, quantity, pending)
        return existing or entry_history_block(state, now, self.c.stale_seconds)
