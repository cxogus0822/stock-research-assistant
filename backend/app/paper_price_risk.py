"""Version 1: protective PAPER intent from observed prices, never broker orders.

Call the trade observer only after the feed's validity, ordering, duplicate and
price-quarantine checks, before pending paper execution. It observes a trade,
not an OHLC low/high, and never fabricates a fill. Existing engine sweeps submit
the durable intent; only a later eligible trade with a preceding fresh quote can
fill it. The historical 5-minute intrabar replay remains an OHLC approximation
and is deliberately unchanged.
"""

import math

from backend.app.domain import iso, timestamp
from backend.app.market import NY, market_for_state
from backend.app.orders import transition
from backend.app.portfolio import log

VERSION = "observed-paper-price-v1"
_CANCELLABLE = {"SUBMITTED", "OPEN", "PARTIALLY_FILLED"}


def _number(value, *, positive=True):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and (value > 0 if positive else value >= 0)
    )


def _eligible(portfolio, event_time, received_at, price):
    if portfolio.c.data_source != "toss" or not _number(price):
        return False
    age = (received_at - event_time).total_seconds()
    if not 0 <= age <= portfolio.c.stale_seconds:
        return False
    # After-hours observations do not masquerade as regular-session risk fills.
    return market_for_state(portfolio.s, event_time)["open"]


def _daily_guard(portfolio, price, event_time):
    """Never invent the start-of-day balance from this current trade."""
    s = portfolio.s
    if s.get("day") != event_time.astimezone(NY).date().isoformat():
        return False
    baseline = s.get("day_start_equity")
    cash = s.get("cash")
    if (
        not _number(baseline)
        or not isinstance(cash, (int, float))
        or isinstance(cash, bool)
        or not math.isfinite(cash)
    ):
        return False
    if portfolio.equity(price) <= baseline * (1 - portfolio.c.max_daily_loss):
        changed = not s.get("daily_halted")
        s["daily_halted"] = True
        return changed
    return False


def _reason(portfolio, price, peak, suffix):
    s, c = portfolio.s, portfolio.c
    p = s["position"]
    average = p.get("average_price")
    if not _number(average):
        return None
    if s.get("daily_halted"):
        return "MAX_DAILY_LOSS_EXIT"
    if price <= average * (1 - c.stop_loss_pct):
        return "STOP_LOSS_ON_" + suffix
    if (
        c.paper_exit_policy == "trailing"
        and _number(peak)
        and peak >= average * (1 + c.paper_trailing_activation_pct)
        and price <= peak * (1 - c.paper_trailing_pct)
    ):
        return "TRAILING_STOP_ON_" + suffix
    if c.paper_exit_policy == "fixed" and price >= average * (1 + c.take_profit_pct):
        return "TAKE_PROFIT_ON_" + suffix
    return None


def _latch(portfolio, reason, price, event_time, received_at, source):
    s = portfolio.s
    changed = False
    if reason and not s.get("paper_exit_intent"):
        s["paper_exit_intent"] = {
            "reason": reason, "created": iso(received_at),
            "trigger_time": iso(event_time), "trigger_price": price,
            "source": source, "risk_version": VERSION,
        }
        log(s, "RISK", "PAPER PRICE EXIT REQUIRED · " + reason, iso(received_at))
        changed = True
    if not s.get("paper_exit_intent"):
        return changed
    # A partly filled entry or a resting limit exit cannot block a protective
    # market exit. All state changes are local PAPER cancellations. Unknown
    # states are left blocked for explicit reconciliation, not guessed final.
    for order in s["orders"]:
        if order.get("mode") != "PAPER" or order["status"] not in _CANCELLABLE:
            continue
        if order["side"] == "BUY" or order.get("execution_mode") != "MARKET":
            transition(order, "CANCEL_PENDING")
            transition(order, "CANCELLED")
            log(s, "ORDER", "PAPER PRICE RISK CANCEL · protective exit pending", iso(received_at))
            changed = True
    return changed


def observe_paper_trade(portfolio, *, price, volume, event_time, received_at):
    """Observe a print; return whether an immediate durable save is required.

    No quote is required to recognize a protective threshold. Missing depth
    prevents execution in the engine, but cannot erase the observed stop. A
    future, stale, zero-volume or older-timestamp print cannot raise a peak or
    exit. Distinct accepted frames may share a coarse exchange timestamp: the
    caller has already suppressed exact duplicates, and arrival order supplies
    the causal observation order, not an invented exchange sequence number.
    New peaks/entry scope, exits, cancellations and halts require an immediate
    save. A timestamp-only update stays in memory until Store.touch's lightweight
    heartbeat projection, avoiding a full ledger snapshot for each flat print.
    """
    if not _number(volume) or not _eligible(portfolio, event_time, received_at, price):
        return False
    s, p = portfolio.s, portfolio.s["position"]
    prior = s.get("paper_price_risk") or {}
    if prior.get("last_trade_time") and event_time < timestamp(prior["last_trade_time"]):
        return False
    entry_time = p.get("entry_time")
    if p["quantity"] and (not entry_time or event_time < timestamp(entry_time)):
        return False
    changed = _daily_guard(portfolio, price, event_time)
    if not p["quantity"]:
        if s.pop("paper_price_risk", None) is not None:
            changed = True
        return changed
    # Peaks are scoped to this actual entry. Completed-bar highs and later
    # candles are never seeded into the observed-trade peak.
    peak = max(price, p["average_price"])
    if prior.get("entry_time") == entry_time and _number(prior.get("peak_trade")):
        peak = max(peak, prior["peak_trade"])
    changed = (
        prior.get("version") != VERSION
        or prior.get("entry_time") != entry_time
        or prior.get("peak_trade") != peak
        or changed
    )
    s["paper_price_risk"] = {
        "version": VERSION, "entry_time": entry_time,
        "last_trade_time": iso(event_time), "peak_trade": peak,
    }
    reason = _reason(portfolio, price, peak, "TRADE")
    return _latch(portfolio, reason, price, event_time, received_at, "accepted_trade") or changed


def observe_paper_closed_bar(portfolio, bar, *, received_at):
    """Retain a fresh close-based protective intent even during disconnect.

    Integrate after PaperPortfolio.on_bar, which maintains its existing daily
    basis and peak_close. Only the close is observed here: the low/high cannot
    identify which side of an entry, quote, or recovery a touch happened on.
    """
    if bar.symbol != portfolio.symbol:
        return False
    event_time = timestamp(bar.time)
    if not _eligible(portfolio, event_time, received_at, bar.close):
        return False
    p = portfolio.s["position"]
    if not p["quantity"] or not p.get("entry_time") or event_time <= timestamp(p["entry_time"]):
        return False
    changed = _daily_guard(portfolio, bar.close, event_time)
    reason = _reason(portfolio, bar.close, p.get("peak_close"), "CLOSE")
    return _latch(portfolio, reason, bar.close, event_time, received_at, "completed_close") or changed
