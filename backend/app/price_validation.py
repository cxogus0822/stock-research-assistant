"""Fail-closed recovery of large same-session price jumps.

Toss REST candles and WebSocket prints are distinct request channels from the
same vendor, not independent vendors. A fresh book alone never confirms a jump.
References live only in memory: restart requires new observations.
"""

import math

from backend.app.domain import iso, timestamp
from backend.app.market import NY, regular_bar

JUMP_FRACTION = 0.08
PRICE_TOLERANCE = 0.005
REFERENCE_MAX_AGE_SECONDS = 90
RECEIPT_MAX_AGE_SECONDS = 20


class PriceValidation:
    def __init__(self, states, quote_age_seconds=2):
        self.states = states
        self.quote_age_seconds = quote_age_seconds
        self.references = {}
        self.events = []

    def quarantined(self, symbol):
        return self.states.get(symbol, {}).get("status") == "QUARANTINED"

    def _transition(self, symbol, status, now, **details):
        previous = {} if status == "QUARANTINED" else self.states.get(symbol, {})
        state = {**previous, **details, "status": status, "updated_at": iso(now)}
        self.states[symbol] = state
        self.events.append({"symbol": symbol, **state})

    def observe_rest(self, bars, received_at, now):
        """Called exclusively with receipt-stamped results from the engine's REST poll.

        A source label on an imported bar is insufficient. Future, stale, zero
        volume and malformed observations do not replace a good reference.
        """
        return self._observe_rest(bars, received_at, now, source="toss_rest")

    def observe_unadjusted_rest(self, bars, received_at, now):
        """Dedicated raw-verified Noise prefix, preserving its original receipt.

        The Noise consumer must verify the immutable archive before this call.
        This does not relabel unadjusted prices as legacy adjusted candles.
        """
        return self._observe_rest(bars, received_at, now, source="toss_rest_unadjusted")

    def _observe_rest(self, bars, received_at, now, *, source):
        if not 0 <= (now - received_at).total_seconds() <= RECEIPT_MAX_AGE_SECONDS:
            return
        newest = {}
        for bar in bars:
            try:
                bar.validate()
                end = timestamp(bar.time)
                if (
                    bar.source != source
                    or bar.volume <= 0
                    or end.second != 0
                    or end.microsecond != 0
                    or not 0 <= (received_at - end).total_seconds() <= REFERENCE_MAX_AGE_SECONDS
                    or not regular_bar(bar)
                ):
                    continue
            except (ValueError, TypeError, OverflowError):
                continue
            old = newest.get(bar.symbol)
            if old is None or end > timestamp(old.time):
                newest[bar.symbol] = bar
        for symbol, bar in newest.items():
            previous = self.references.get(symbol)
            if previous and (
                timestamp(bar.time) < timestamp(previous["bar"].time) or received_at < previous["received_at"]
            ):
                continue
            self.references[symbol] = {"bar": bar, "received_at": received_at}

    def _reference(self, symbol, price, observed_at, now, quote):
        state = self.states.get(symbol)
        ref = self.references.get(symbol)
        if not state or not ref:
            return None
        bar, received = ref["bar"], ref["received_at"]
        end = timestamp(bar.time)
        first_seen = timestamp(state["first_seen"])
        if (
            end <= first_seen
            or not 0 <= (now - observed_at).total_seconds() <= self.quote_age_seconds
            or end > observed_at
            or received < end
            or received > observed_at
            or not 0 <= (now - received).total_seconds() <= RECEIPT_MAX_AGE_SECONDS
            or not 0 <= (now - end).total_seconds() <= REFERENCE_MAX_AGE_SECONDS
            or end.astimezone(NY).date() != observed_at.astimezone(NY).date()
            or abs(price / bar.close - 1) > PRICE_TOLERANCE
        ):
            return None
        try:
            bid, ask = quote["bid"], quote["ask"]
            book_at = timestamp(quote["quote_time"])
            mid = (bid + ask) / 2
            if (
                not all(math.isfinite(v) and v > 0 for v in (bid, ask))
                or bid >= ask
                or not 0 <= (now - book_at).total_seconds() <= self.quote_age_seconds
                or not 0 <= (observed_at - book_at).total_seconds() <= self.quote_age_seconds
                or book_at < end
                or (ask - bid) / mid > PRICE_TOLERANCE
                or abs(price / mid - 1) > PRICE_TOLERANCE
            ):
                return None
        except (KeyError, ValueError, TypeError, OverflowError, ZeroDivisionError):
            return None
        return {
            "reference_end": iso(end),
            "reference_received_at": iso(received),
            "reference_close": bar.close,
            "book_time": iso(book_at),
            "confirmation": "TOSS_REST_AND_WS_SAME_VENDOR",
        }

    def allow(self, symbol, price, observed_at, baseline, baseline_at, now, quote, kind="trade"):
        """Return permission to advance a baseline; never alter the baseline itself."""
        state = self.states.get(symbol, {})
        if kind == "trade" and self.quarantined(symbol) and observed_at < timestamp(state["candidate_time"]):
            return False
        if self.quarantined(symbol):
            # A bar may detect a gap after many small accepted WS moves. Keep
            # the original suspect baseline until confirmation, rather than
            # clearing against the already-moved quote on the very next tick.
            baseline = state["baseline_price"]
            baseline_at = timestamp(state["baseline_time"])
        jumped = (
            baseline
            and baseline_at
            and observed_at.astimezone(NY).date() == baseline_at.astimezone(NY).date()
            and abs(price / baseline - 1) > JUMP_FRACTION
        )
        if not jumped:
            if kind == "trade" and self.quarantined(symbol):
                self._transition(symbol, "CLEARED", now, reason="RETURNED_TO_BASELINE_OR_NEW_DAY")
            return True
        if not self.quarantined(symbol) and not (kind == "bar" and state.get("status") == "RECOVERED"):
            self._transition(
                symbol,
                "QUARANTINED",
                now,
                first_seen=iso(now),
                candidate_time=iso(observed_at),
                candidate_price=price,
                baseline_price=baseline,
                baseline_time=iso(baseline_at),
                reason="SAME_DAY_PRICE_JUMP",
                origin=kind,
            )
        state = self.states[symbol]
        # An older anomalous trade cannot advance or recover a later candidate.
        if kind == "trade" and observed_at < timestamp(state["candidate_time"]):
            return False
        if kind == "trade":
            state.update(candidate_time=iso(observed_at), candidate_price=price)
        details = self._reference(symbol, price, observed_at if kind == "trade" else now, now, quote)
        if details is None:
            return False
        if kind == "bar":
            # A REST bar must not validate itself. WS must already have
            # recovered, with a fresh accepted trade after this REST receipt.
            try:
                return bool(
                    state.get("status") == "RECOVERED"
                    and details["reference_end"] == iso(observed_at)
                    and timestamp(quote["time"]) >= timestamp(state["recovered_at"])
                    and timestamp(quote["time"]) >= timestamp(details["reference_received_at"])
                    and 0 <= (now - timestamp(quote["time"])).total_seconds() <= self.quote_age_seconds
                    and math.isfinite(quote["price"])
                    and quote["price"] > 0
                    and abs(price / quote["price"] - 1) <= PRICE_TOLERANCE
                )
            except (KeyError, ValueError, TypeError, OverflowError, ZeroDivisionError):
                return False
        self._transition(
            symbol,
            "RECOVERED",
            now,
            recovered_at=iso(observed_at),
            accepted_price=price,
            reason="NEW_REST_BAR_AND_FRESH_BOOK",
            **details,
        )
        return True
