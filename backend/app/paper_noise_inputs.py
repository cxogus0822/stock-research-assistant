"""Compose one immutable PAPER context from verified raw evidence archives.

Toss nominal-price histories and bounded target-day action observations have
different provenance. Their archive IDs remain explicit; no Yahoo price data
is relabeled. Loading historical inputs never grants fresh entry permission.
"""
from __future__ import annotations

import fcntl
import os
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import uuid4

from backend.app import noise_evidence_archive as fs
from backend.app.market import calendar
from backend.app.noise_actions_archive import load_actions
from backend.app.noise_target_actions import POLICY
from backend.app.noise_toss_archive import load_toss_history
from backend.app.paper_noise_context import BASIS, NoiseAreaContext, data_hash

VERSION = "noise-paper-inputs-v2"
MAX_CONTEXT = 4 * 1024 * 1024
MAX_MANIFEST = 4096
_KEYS = {"schema_version", "version", "symbol", "day", "evaluated_at", "policy",
         "intraday_archive_id", "daily_archive_id", "actions_archive_id", "context_sha256"}


class NoiseInputsError(fs.NoiseEvidenceError):
    """Fixed input-composition failures, without credential or raw response text."""


def _fail(code):
    raise NoiseInputsError("NOISE_INPUTS_" + code)


def _derive(*, history_base, intraday_id, daily_id, actions_base, actions_id, day, as_of):
    cutoff = fs._time(as_of)
    try:
        valid_day = (type(day) is str and date.fromisoformat(day).isoformat() == day
                     and calendar().is_session(day))
    except (ValueError, KeyError, OverflowError):
        valid_day = False
    if not valid_day:
        _fail("DAY_INVALID")
    previous = str(calendar().previous_session(day).date())
    wanted = [str(value.date()) for value in calendar().sessions_window(previous, -14)]
    minute = load_toss_history(history_base, intraday_id, as_of=cutoff).report()
    daily = load_toss_history(history_base, daily_id, as_of=cutoff).report()
    for report, interval in ((minute, "1m"), (daily, "1d")):
        if (report["symbol"] != "SOXL" or report["interval"] != interval
                or report["price_basis"] != BASIS or report["complete"] is not True):
            _fail("HISTORY_INCOMPLETE_OR_WRONG_BASIS")
    available = {item["day"]: item for item in minute["sessions"]}
    if any(name not in available or available[name]["complete_session"] is not True for name in wanted):
        _fail("FOURTEEN_COMPLETE_SESSIONS_REQUIRED")
    prior = [item for item in daily["rows"] if item["date"] < day]
    if not prior or prior[-1]["date"] != previous:
        _fail("PREVIOUS_DAILY_REQUIRED")
    action_archive = load_actions(actions_base, actions_id, as_of=cutoff)
    actions = action_archive.evaluate(as_of=cutoff)
    if (actions["symbol"] != "SOXL" or actions["day"] != day or actions["policy"] != POLICY
            or actions["usable_for_paper_context"] is not True):
        _fail("CURRENT_ACTION_OBSERVATION_REQUIRED")

    def source(provider, dataset, raw_id, received, data):
        return dict(provider=provider, dataset=dataset, symbol="SOXL", price_basis=BASIS,
                    received_at=received, raw_sha256=raw_id, data_sha256=data_hash(data))

    sessions = []
    for name in wanted:
        bars = available[name]["bars"]
        # The archive ID binds the ordered original bodies and public receipts.
        # It is a bundle digest, not a claim to be a single provider-body hash.
        sessions.append(dict(day=name, interval=1, bars=bars,
            source=source("Toss", "toss-unadjusted-history-v1", intraday_id, minute["received_at"], bars)))
    dividends = {name: float(Decimal(amount)) for name, amount in actions["dividends"].items()}
    splits = {name: float(Decimal(ratio)) for name, ratio in actions["splits"].items()}
    action_receipt = max(fs._time(item["received_at"])
                         for value in actions["sources"].values() for item in value["receipts"]).isoformat()
    payload = dict(schema_version=2, symbol="SOXL", day=day, price_basis=BASIS,
        sessions=sessions, exclusions=[],
        daily=dict(rows=prior, source=source("Toss", "toss-unadjusted-history-v1", daily_id,
                                            daily["received_at"], prior)),
        dividends=dict(events=dividends, source=source("NYSE-Yahoo-Direxion", "provider-observed-target-day-v1",
                                                      actions_id, action_receipt, dividends)),
        splits=dict(events=splits, source=source("NYSE-Yahoo-Direxion", "provider-observed-target-day-v1",
                                                actions_id, action_receipt, splits)),
        action_evidence=dict(archive_id=actions_id, policy=POLICY, evidence_sha256=actions["evidence_sha256"],
            evaluated_at=actions["as_of"], valid_until=actions["valid_until"],
            cash_adjustment_usd=actions["cash"]["amount_usd"], split_ratio="1", scope="target_day",
            evidence_basis="provider_observed_target_day", all_actions_complete=False))
    context = NoiseAreaContext(payload, as_of=cutoff)
    raw = fs._json(context.as_dict())
    if len(raw) > MAX_CONTEXT:
        _fail("CONTEXT_SIZE")
    return raw


@dataclass(frozen=True)
class NoiseInputs:
    archive_id: str
    _manifest_raw: bytes
    _context_raw: bytes

    def descriptor(self):
        return fs._decode(self._manifest_raw, MAX_MANIFEST)

    def context(self):
        manifest = self.descriptor()
        return NoiseAreaContext(fs._decode(self._context_raw, MAX_CONTEXT), as_of=manifest["evaluated_at"])


def _load(parent, name, archive_id, *, history_base, actions_base, as_of):
    with fs._subdirectory(parent, name) as directory:
        if set(os.listdir(directory)) != {"manifest.json", "context.json"}:
            _fail("FILES_INVALID")
        manifest_raw = fs._read(directory, "manifest.json", MAX_MANIFEST)
        if fs._hash(manifest_raw) != archive_id:
            _fail("MANIFEST_HASH")
        value = fs._decode(manifest_raw, MAX_MANIFEST)
        if (type(value) is not dict or set(value) != _KEYS or type(value["schema_version"]) is not int
                or value["schema_version"] != 1 or value["version"] != VERSION
                or value["symbol"] != "SOXL" or value["policy"] != POLICY
                or manifest_raw != fs._json(value)):
            _fail("MANIFEST_INVALID")
        evaluated = fs._time(value["evaluated_at"])
        if evaluated.isoformat() != value["evaluated_at"] or evaluated > fs._time(as_of):
            _fail("NOT_YET_AVAILABLE")
        for key in ("intraday_archive_id", "daily_archive_id", "actions_archive_id", "context_sha256"):
            fs._digest(value[key])
        derived = _derive(history_base=history_base, intraday_id=value["intraday_archive_id"],
            daily_id=value["daily_archive_id"], actions_base=actions_base, actions_id=value["actions_archive_id"],
            day=value["day"], as_of=evaluated)
        stored = fs._read(directory, "context.json", MAX_CONTEXT)
        if stored != derived or fs._hash(stored) != value["context_sha256"]:
            _fail("CONTEXT_DERIVATION_MISMATCH")
        return NoiseInputs(archive_id, manifest_raw, stored)


def load_inputs(base, archive_id, *, history_base, actions_base, as_of):
    """Read every referenced original again, using the original decision cutoff."""
    fs._digest(archive_id)
    cutoff = fs._time(as_of)
    with fs._directory(base) as parent:
        return _load(parent, archive_id, archive_id, history_base=history_base,
                     actions_base=actions_base, as_of=cutoff)


def publish_inputs(base, *, history_base, intraday_id, daily_id, actions_base, actions_id, day, as_of):
    """Bind exact source IDs and derived context once; never funds or activates PAPER."""
    cutoff = fs._time(as_of)
    raw = _derive(history_base=history_base, intraday_id=intraday_id, daily_id=daily_id,
                  actions_base=actions_base, actions_id=actions_id, day=day, as_of=cutoff)
    manifest = dict(schema_version=1, version=VERSION, symbol="SOXL", day=day, evaluated_at=cutoff.isoformat(),
                    policy=POLICY, intraday_archive_id=intraday_id, daily_archive_id=daily_id,
                    actions_archive_id=actions_id, context_sha256=fs._hash(raw))
    manifest_raw = fs._json(manifest)
    archive_id = fs._hash(manifest_raw)
    with fs._directory(base, create=True) as parent:
        try:
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _fail("WRITER_BUSY")
        if archive_id in os.listdir(parent):
            _fail("ALREADY_EXISTS")
        stage = ".stage-inputs-" + uuid4().hex
        os.mkdir(stage, 0o700, dir_fd=parent)
        with fs._subdirectory(parent, stage) as directory:
            fs._write(directory, "context.json", raw)
            fs._write(directory, "manifest.json", manifest_raw)
            os.fsync(directory)
        loaded = _load(parent, stage, archive_id, history_base=history_base,
                       actions_base=actions_base, as_of=cutoff)
        fs._rename_new(parent, stage, archive_id)
        os.fsync(parent)
        return loaded
