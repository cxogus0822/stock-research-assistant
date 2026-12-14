"""Fresh action observations for one immutable PAPER context; no trading API.

Every observation is rederived from its private raw evidence archive. Expiry and
collection failure block new entries; known action changes require review for
the rest of this context's day. This gate never changes orders, positions, or
SELL behavior. It is only one input to the controller's entry_ready decision.

After a True mutation, callers MUST atomically save records(), checkpoint(),
and the associated portfolio state before processing another event. Restore
requires the separately persisted head/count to detect a truncated chain. Local
hashes detect inconsistent records; they are not provider signatures or a
defense against coordinated rewriting of every local artifact.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from backend.app.domain import timestamp
from backend.app.noise_actions_archive import load_actions
from backend.app.paper_noise_context import ACTION_POLICY, NoiseAreaContext, data_hash

VERSION = "noise-action-gate-v1"
MAX_RECORDS = 512
_HEX = re.compile(r"[a-f0-9]{64}")
_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_KEYS = {"schema_version", "version", "parent_id", "context_sha256", "kind", "evaluated_at",
         "archive_id", "report_sha256", "valid_until", "semantics", "current_received_at",
         "reason", "review_required", "id"}
_KNOWN_CHANGES = ("CURRENT_SPLIT_UNSUPPORTED", "NYSE_TARGET_ACTION_OBSERVED",
                  "UNSUPPORTED_TARGET_CASH_EVENT", "TARGET_CASH_EVENT_CONFLICT",
                  "ISSUER_ANCHOR_AMOUNT_CONFLICT", "LATEST_ISSUER_ANCHOR_UNRECONCILED")
_READY = "ACTION_OBSERVATION_READY"
_NY = ZoneInfo("America/New_York")


class NoiseActionGateError(ValueError):
    """Fixed gate failures without raw source or filesystem contents."""


def _fail(code):
    raise NoiseActionGateError("NOISE_ACTION_GATE_" + code)


def _time(value):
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


def _digest(value):
    if type(value) is not str or not _HEX.fullmatch(value):
        _fail("HASH_INVALID")
    return value


def _copy(value):
    # data_hash also rejects non-JSON Python values and non-string object keys.
    try:
        data_hash(value)
        return json.loads(json.dumps(value, allow_nan=False))
    except (ValueError, TypeError, OverflowError, RecursionError):
        _fail("RECORDS_INVALID")


def _semantics(report):
    if report["usable_for_paper_context"] is not True:
        return None
    return dict(policy=report["policy"], cash_adjustment_usd=report["cash"]["amount_usd"], split_ratio="1")


class NoiseActionGate:
    """Caller-persisted action freshness and sticky day-review state.

    refresh() requires an already published evidence archive. A load/validation
    error propagates without silently adopting evidence; the caller must stop
    event processing or explicitly record failed() before continuing. Neither
    status() nor restore performs network requests or refreshes old receipts.
    """

    def __init__(self, context, *, actions_base, records=None, as_of,
                 expected_head=None, expected_count=None):
        cutoff = _time(as_of)
        if (not isinstance(context, NoiseAreaContext) or context.schema_version != 2
                or context.symbol != "SOXL"):
            _fail("CONTEXT_INVALID")
        self._context = context
        self._context_sha = context.sha256
        self._baseline = context.action_evidence
        self._base = actions_base
        self._records = []
        self._review_reason = None
        self._last_failure = None
        baseline_at = _time(self._baseline["evaluated_at"])
        if baseline_at > cutoff:
            _fail("CONTEXT_NOT_YET_AVAILABLE")
        if records is None:
            if expected_head is not None or expected_count is not None:
                _fail("CHECKPOINT_INVALID")
        else:
            if (type(records) is not list or not 1 <= len(records) <= MAX_RECORDS
                    or type(expected_count) is not int or expected_count != len(records)):
                _fail("CHECKPOINT_INVALID")
            _digest(expected_head)
            saved = _copy(records)
            if type(saved[-1]) is not dict or saved[-1].get("id") != expected_head:
                _fail("CHECKPOINT_INVALID")
        original = load_actions(self._base, self._baseline["archive_id"], as_of=baseline_at)
        report = original.evaluate(as_of=baseline_at)
        if (report["symbol"] != context.symbol or report["day"] != context.day
                or report["policy"] != ACTION_POLICY or report["usable_for_paper_context"] is not True
                or report["evidence_sha256"] != self._baseline["evidence_sha256"]
                or report["as_of"] != self._baseline["evaluated_at"]
                or report["valid_until"] != self._baseline["valid_until"]
                or report["cash"]["amount_usd"] != self._baseline["cash_adjustment_usd"]):
            _fail("BASELINE_MISMATCH")
        if records is None:
            self._append(self._observation(self._baseline["archive_id"], cutoff))
            return
        for index, node in enumerate(saved):
            if (type(node) is not dict or set(node) != _KEYS
                    or type(node["schema_version"]) is not int or node["schema_version"] != 1
                    or node["version"] != VERSION or node["context_sha256"] != self._context_sha
                    or type(node["review_required"]) is not bool):
                _fail("RECORDS_INVALID")
            at = _time(node["evaluated_at"])
            if type(node["evaluated_at"]) is not str or node["evaluated_at"] != at.isoformat() or at > cutoff:
                _fail("RECORDS_INVALID")
            self._check_time(at)
            if index == 0 and (node["kind"] != "observation" or node["archive_id"] != self._baseline["archive_id"]):
                _fail("BASELINE_MISMATCH")
            if node["kind"] == "observation":
                derived = self._observation(node["archive_id"], at)
            elif node["kind"] == "failure":
                derived = self._failure(at, node["reason"])
            else:
                _fail("RECORDS_INVALID")
            if node != derived or not self._append(derived):
                _fail("RECORD_DERIVATION_MISMATCH")

    def _binding(self):
        if self._context.sha256 != self._context_sha or self._context.action_evidence != self._baseline:
            _fail("CONTEXT_CHANGED")

    def _check_time(self, cutoff):
        if (cutoff < _time(self._baseline["evaluated_at"])
                or self._records and cutoff < _time(self._records[-1]["evaluated_at"])):
            _fail("TIME_REGRESSION")

    def _node(self, *, kind, cutoff, archive_id=None, report_sha256=None, valid_until=None,
              semantics=None, current_received_at=None, reason, review=False):
        node = dict(schema_version=1, version=VERSION,
            parent_id=self._records[-1]["id"] if self._records else None,
            context_sha256=self._context_sha, kind=kind, evaluated_at=cutoff.isoformat(),
            archive_id=archive_id, report_sha256=report_sha256, valid_until=valid_until,
            semantics=semantics, current_received_at=current_received_at, reason=reason,
            review_required=bool(self._review_reason or review))
        node["id"] = data_hash(node)
        return node

    def _observation(self, archive_id, cutoff):
        _digest(archive_id)
        evidence = load_actions(self._base, archive_id, as_of=cutoff)
        report = evidence.evaluate(as_of=cutoff)
        if report["symbol"] != self._context.symbol or report["day"] != self._context.day:
            _fail("REPORT_BINDING")
        semantics = _semantics(report)
        current = max(_time(receipt["received_at"])
                      for name in ("nyse", "yahoo") for receipt in report["sources"][name]["receipts"])
        trigger = next((code for code in _KNOWN_CHANGES if code in report["reasons"]), None)
        if semantics is not None and (
                semantics["policy"] != self._baseline["policy"]
                or semantics["split_ratio"] != self._baseline["split_ratio"]
                or Decimal(semantics["cash_adjustment_usd"]) != Decimal(self._baseline["cash_adjustment_usd"])):
            trigger = "ACTION_CONTEXT_CHANGED"
        if trigger is not None:
            reason = trigger
        elif semantics is None:
            reason = report["reason"]
        elif self._last_failure is not None and current < self._last_failure:
            reason = "ACTION_OBSERVATION_BEFORE_FAILURE"
        else:
            reason = _READY
        return self._node(kind="observation", cutoff=cutoff, archive_id=archive_id,
            report_sha256=data_hash(report), valid_until=report["valid_until"], semantics=semantics,
            current_received_at=current.isoformat(), reason=reason, review=trigger is not None)

    def _failure(self, cutoff, code):
        if type(code) is not str or not _CODE.fullmatch(code):
            _fail("FAILURE_CODE_INVALID")
        return self._node(kind="failure", cutoff=cutoff, reason=code)

    def _append(self, node):
        if self._records:
            ignored = {"id", "parent_id"}
            if ({key: value for key, value in node.items() if key not in ignored}
                    == {key: value for key, value in self._records[-1].items() if key not in ignored}):
                return False
        if len(self._records) >= MAX_RECORDS:
            _fail("RECORD_LIMIT")
        if any(item["id"] == node["id"] for item in self._records):
            _fail("DUPLICATE_RECORD")
        if node["review_required"] and self._review_reason is None:
            self._review_reason = node["reason"]
        if node["kind"] == "failure":
            self._last_failure = _time(node["evaluated_at"])
        self._records.append(node)
        return True

    def refresh(self, archive_id, *, as_of):
        self._binding()
        cutoff = _time(as_of)
        self._check_time(cutoff)
        return self._append(self._observation(archive_id, cutoff))

    def failed(self, *, as_of, code="ACTION_REFRESH_FAILED"):
        self._binding()
        cutoff = _time(as_of)
        self._check_time(cutoff)
        return self._append(self._failure(cutoff, code))

    def status(self, *, as_of):
        self._binding()
        cutoff = _time(as_of)
        node = self._records[-1]
        valid = node["valid_until"]
        reason = self._review_reason or node["reason"]
        if self._review_reason is None:
            if cutoff < _time(node["evaluated_at"]):
                reason = "ACTION_CLOCK_BEFORE_RECORD"
            elif cutoff.astimezone(_NY).date().isoformat() != self._context.day:
                reason = "ACTION_CONTEXT_DAY_MISMATCH"
            elif not self._context.opening <= cutoff < self._context.closing:
                reason = "ACTION_OUTSIDE_SESSION"
            elif reason == _READY and (valid is None or cutoff > _time(valid)):
                reason = "ACTION_OBSERVATION_EXPIRED"
        return dict(entry_ready=reason == _READY and self._review_reason is None,
                    reason=reason, valid_until=valid, review_required=self._review_reason is not None)

    def records(self):
        self._binding()
        return _copy(self._records)

    def checkpoint(self):
        self._binding()
        return dict(context_sha256=self._context_sha, head=self._records[-1]["id"], count=len(self._records))
