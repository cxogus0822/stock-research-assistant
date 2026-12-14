"""Validated, copied NoiseArea context; no file, network, or broker access.

The caller must verify and preserve the referenced raw provider evidence before
constructing this object. Content hashes verify supplied normalized data only;
this component cannot independently authenticate provider identities, source
mapping, timestamps, or whether omitted corporate actions actually exist.

Schema 2 preserves bounded provider-observed action evidence. Its archive loader
must rederive that evidence from the original bodies and receipts. Expired
evidence remains readable for historical ledger validation; current entry
authorization requires a separate fresh observation guard.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from backend.app.domain import Bar, timestamp
from backend.app.market import calendar
from backend.app.runtime_noise_area import build_row, completed_bars, normalize_seed

VERSION = "noise-area-context-v2"
BASIS = "unadjusted_usd"
ACTION_POLICY = "soxl-current-day-provider-observed-v1"
_CONTEXT_KEYS = {"schema_version", "symbol", "day", "price_basis", "sessions", "exclusions",
                 "daily", "dividends", "splits"}
_ACTION_KEYS = {"archive_id", "policy", "evidence_sha256", "evaluated_at", "valid_until",
                "cash_adjustment_usd", "split_ratio", "scope", "evidence_basis", "all_actions_complete"}
_SOURCE_KEYS = {"provider", "dataset", "symbol", "price_basis", "received_at", "raw_sha256", "data_sha256"}
_BAR_KEYS = {"symbol", "time", "open", "high", "low", "close", "volume", "source"}
_HEX = re.compile(r"[a-f0-9]{64}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")


class NoiseAreaContextError(ValueError):
    """Stable errors without arbitrary provider or input contents."""


def _fail(code):
    raise NoiseAreaContextError("NOISE_CONTEXT_" + code)


def _strict_json(value):
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) is list:
        for item in value:
            _strict_json(item)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            _strict_json(item)
        return
    _fail("JSON_INVALID")


def _canonical(value):
    try:
        _strict_json(value)
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    except (ValueError, TypeError, OverflowError, RecursionError):
        _fail("JSON_INVALID")


def data_hash(value):
    """Hash canonical normalized bars/rows/events, not the provider's raw bytes."""
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _keys(value, keys, code):
    if type(value) is not dict or set(value) != keys:
        _fail(code)


def _aware(value):
    try:
        if isinstance(value, datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError
            value = value.isoformat()
        if type(value) is not str:
            raise ValueError
        return timestamp(value)
    except (ValueError, TypeError, AttributeError, OverflowError):
        _fail("TIME_INVALID")


def _day(value):
    try:
        if (type(value) is not str or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
                or date.fromisoformat(value).isoformat() != value or not calendar().is_session(value)):
            raise ValueError
        return value
    except (ValueError, TypeError, KeyError, OverflowError):
        _fail("DAY_INVALID")


def _number(value, *, positive=False):
    try:
        return type(value) in (int, float) and math.isfinite(value) and (value > 0 if positive else value >= 0)
    except OverflowError:
        return False


def _action_time(value):
    parsed = _aware(value)
    if type(value) is not str or value != parsed.isoformat():
        _fail("ACTION_TIME_INVALID")
    return parsed


def _action_evidence(value, *, cutoff):
    _keys(value, _ACTION_KEYS, "ACTION_EVIDENCE_INVALID")
    if (value["policy"] != ACTION_POLICY or value["scope"] != "target_day"
            or value["evidence_basis"] != "provider_observed_target_day"
            or value["all_actions_complete"] is not False or value["split_ratio"] != "1"
            or any(type(value[key]) is not str or not _HEX.fullmatch(value[key])
                   for key in ("archive_id", "evidence_sha256"))):
        _fail("ACTION_EVIDENCE_INVALID")
    evaluated, valid = _action_time(value["evaluated_at"]), _action_time(value["valid_until"])
    if evaluated > cutoff or valid < evaluated:
        _fail("ACTION_TIME_INVALID")
    cash = value["cash_adjustment_usd"]
    if (type(cash) is not str or len(cash) > 160
            or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", cash)):
        _fail("ACTION_CASH_INVALID")
    try:
        exact = Decimal(cash)
        number = float(exact)
    except (InvalidOperation, ValueError, OverflowError):
        _fail("ACTION_CASH_INVALID")
    if not math.isfinite(number) or cash != "0" and (exact <= 0 or number <= 0):
        _fail("ACTION_CASH_INVALID")
    return evaluated, number


class NoiseAreaContext:
    """Frozen supplied evidence for one calendar session and one price basis.

    Exactly fourteen complete raw sessions produce the seed. Every intervening
    omitted session requires explicit dated exclusion evidence. Prior daily
    OHLC and explicit dividend/split snapshots must have been received after
    the previous session closed. Current-session split handling is unsupported.
    """

    def __init__(self, payload, *, as_of):
        serialized = _canonical(payload)
        value = json.loads(serialized)
        if type(value) is not dict or type(value.get("schema_version")) is not int:
            _fail("SCHEMA_INVALID")
        schema = value["schema_version"]
        _keys(value, _CONTEXT_KEYS | ({"action_evidence"} if schema == 2 else set()), "SCHEMA_INVALID")
        if (schema not in (1, 2)
                or type(value["symbol"]) is not str or value["symbol"] not in {"SOXL", "TQQQ"}
                or value["price_basis"] != BASIS or schema == 2 and value["symbol"] != "SOXL"):
            _fail("SCHEMA_INVALID")
        self._day = _day(value["day"])
        self._symbol = value["symbol"]
        self._opening = calendar().session_open(self._day).to_pydatetime()
        self._closing = calendar().session_close(self._day).to_pydatetime()
        cutoff = _aware(as_of)
        previous_day = str(calendar().previous_session(self._day).date())
        previous_close = calendar().session_close(previous_day).to_pydatetime()
        receipts = []
        action = value.get("action_evidence")
        if schema == 2:
            evaluated, cash = _action_evidence(action, cutoff=cutoff)
            # The resulting interpretation cannot be used before its evaluation,
            # even when every underlying body arrived earlier.
            receipts.append(evaluated)

        def source(meta, data, *, finalized):
            _keys(meta, _SOURCE_KEYS, "SOURCE_INVALID")
            if (any(type(meta[key]) is not str or not _LABEL.fullmatch(meta[key]) for key in ("provider", "dataset"))
                    or meta["symbol"] != self.symbol or meta["price_basis"] != BASIS
                    or any(type(meta[key]) is not str or not _HEX.fullmatch(meta[key])
                           for key in ("raw_sha256", "data_sha256"))):
                _fail("SOURCE_INVALID")
            if meta["data_sha256"] != data_hash(data):
                _fail("DATA_HASH_MISMATCH")
            receipt = _aware(meta["received_at"])
            if receipt < finalized or receipt > cutoff:
                _fail("RECEIPT_INVALID")
            receipts.append(receipt)
            return receipt

        sessions = value["sessions"]
        if type(sessions) is not list or len(sessions) != 14:
            _fail("SESSIONS_REQUIRED")
        seed, seen_days = [], []
        for item in sessions:
            _keys(item, {"day", "interval", "bars", "source"}, "SESSION_INVALID")
            day = _day(item["day"])
            if day >= self.day or seen_days and day <= seen_days[-1]:
                _fail("SESSION_ORDER_INVALID")
            interval = item["interval"]
            if type(interval) is not int or interval not in (1, 5) or type(item["bars"]) is not list:
                _fail("SESSION_INVALID")
            start, end = calendar().session_open(day).to_pydatetime(), calendar().session_close(day).to_pydatetime()
            if len(item["bars"]) != int((end - start).total_seconds() / (60 * interval)):
                _fail("SESSION_INCOMPLETE")
            receipt = source(item["source"], item["bars"], finalized=end)
            bars = []
            for raw in item["bars"]:
                _keys(raw, _BAR_KEYS, "BAR_INVALID")
                if type(raw["source"]) is not str or not _LABEL.fullmatch(raw["source"]):
                    _fail("BAR_INVALID")
                bars.append(Bar(**raw))
            try:
                five = completed_bars(day, bars, as_of=receipt, opening=start, closing=end,
                                      symbol=self.symbol, interval=interval)
            except (ValueError, TypeError, AttributeError, OverflowError):
                _fail("SESSION_INVALID")
            moves = {int((timestamp(bar.time) - start).total_seconds() / 60):
                     abs(bar.close / five[0].open - 1) for bar in five}
            seed.append({"day": day, "moves": moves})
            seen_days.append(day)
        try:
            self._seed = normalize_seed(seed, before_day=self.day)
        except (ValueError, TypeError, OverflowError):
            _fail("SEED_INVALID")

        excluded = value["exclusions"]
        if type(excluded) is not list:
            _fail("EXCLUSIONS_INVALID")
        excluded_days = []
        for item in excluded:
            _keys(item, {"day", "reason", "received_at", "evidence_sha256"}, "EXCLUSIONS_INVALID")
            day = _day(item["day"])
            if (not seen_days[0] < day < self.day or day in seen_days
                    or excluded_days and day <= excluded_days[-1]
                    or type(item["reason"]) is not str or not _LABEL.fullmatch(item["reason"])
                    or type(item["evidence_sha256"]) is not str or not _HEX.fullmatch(item["evidence_sha256"])):
                _fail("EXCLUSIONS_INVALID")
            receipt = _aware(item["received_at"])
            if not calendar().session_close(day).to_pydatetime() <= receipt <= cutoff:
                _fail("RECEIPT_INVALID")
            receipts.append(receipt)
            excluded_days.append(day)
        expected = {str(day.date()) for day in calendar().sessions_in_range(seen_days[0], previous_day)}
        if set(seen_days) | set(excluded_days) != expected:
            _fail("UNEXPLAINED_SESSION_GAP")

        daily = value["daily"]
        _keys(daily, {"rows", "source"}, "DAILY_INVALID")
        if type(daily["rows"]) is not list or not daily["rows"]:
            _fail("DAILY_INVALID")
        daily_days = []
        for row in daily["rows"]:
            _keys(row, {"date", "open", "high", "low", "close"}, "DAILY_INVALID")
            day = _day(row["date"])
            prices = [row[key] for key in ("open", "high", "low", "close")]
            if (day >= self.day or daily_days and day <= daily_days[-1]
                    or any(not _number(price, positive=True) for price in prices)
                    or row["high"] < max(prices) or row["low"] > min(prices)):
                _fail("DAILY_INVALID")
            daily_days.append(day)
        if daily_days[-1] != previous_day:
            _fail("PREVIOUS_DAILY_MISSING")
        source(daily["source"], daily["rows"], finalized=previous_close)
        for name in ("dividends", "splits"):
            snapshot = value[name]
            _keys(snapshot, {"events", "source"}, "EVENTS_INVALID")
            if type(snapshot["events"]) is not dict:
                _fail("EVENTS_INVALID")
            for day, number in snapshot["events"].items():
                _day(day)
                if not _number(number, positive=name == "splits"):
                    _fail("EVENTS_INVALID")
            receipt = source(snapshot["source"], snapshot["events"], finalized=previous_close)
            if schema == 2:
                meta = snapshot["source"]
                if (meta["provider"] != "NYSE-Yahoo-Direxion"
                        or meta["dataset"] != "provider-observed-target-day-v1"
                        or meta["raw_sha256"] != action["archive_id"]
                        or _action_time(meta["received_at"]) != receipt
                        or not self.opening + timedelta(minutes=15) <= receipt <= evaluated):
                    _fail("ACTION_SOURCE_INVALID")
                expected = {} if cash == 0 else {self.day: cash}
                if name == "dividends" and snapshot["events"] != expected:
                    _fail("ACTION_EVENTS_INVALID")
                if name == "splits" and snapshot["events"] not in ({}, {self.day: 1}):
                    _fail("ACTION_EVENTS_INVALID")
        if value["splits"]["events"].get(self.day, 1) != 1:
            _fail("CURRENT_SPLIT_UNSUPPORTED")
        self._received_at = max(receipts)
        self._serialized = serialized
        self._payload = value
        self._sha256 = hashlib.sha256(serialized.encode()).hexdigest()

    @property
    def day(self):
        return self._day

    @property
    def symbol(self):
        return self._symbol

    @property
    def opening(self):
        return self._opening

    @property
    def closing(self):
        return self._closing

    @property
    def sha256(self):
        return self._sha256

    @property
    def schema_version(self):
        return self._payload["schema_version"]

    @property
    def action_evidence(self):
        value = self._payload.get("action_evidence")
        return dict(value) if value is not None else None

    def as_dict(self):
        return json.loads(self._serialized)

    def row(self, prefix, *, as_of, interval=1):
        cutoff = _aware(as_of)
        if cutoff < self._received_at:
            _fail("RECEIPT_AFTER_DECISION")
        return build_row(self.day, prefix, self._seed, self._payload["daily"]["rows"],
                         self._payload["dividends"]["events"],
                         daily_received_at=self._payload["daily"]["source"]["received_at"],
                         as_of=cutoff, opening=self.opening, closing=self.closing,
                         symbol=self.symbol, interval=interval)
