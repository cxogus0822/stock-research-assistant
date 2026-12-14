"""Explicit read-only seed capture and separate daily PAPER input preparation.

Every returned candle capture is persisted before semantic validation or another
GET. HTTP/body decoding failures inside TossClient have no returned capture;
failed observation runs make that limitation explicit. No client ownership,
orders, runtime activation, or implicit latest-input selection occurs here.
"""
from __future__ import annotations

import asyncio
import os
from contextlib import contextmanager, suppress
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from backend.app import noise_actions_collection as public
from backend.app import noise_toss_history as history
from backend.app import paper_noise_inputs as inputs
from backend.app.domain import iso, utcnow
from backend.app.market import NY, calendar
from backend.app.noise_actions_archive import publish_actions
from backend.app.noise_toss_archive import load_toss_history, publish_toss_history
from backend.app.paper_broker_transport import validate_borrowed_paper_client
from backend.app.research_runs import ResearchRun

VERSION = "noise-input-collection-v1"
ROOT = Path(inputs.__file__).resolve().parents[2]
SOURCES = (
    "backend/app/noise_input_collection.py", "backend/app/noise_toss_history.py",
    "backend/app/noise_toss_parser.py", "backend/app/noise_toss_archive.py",
    "backend/app/noise_actions_collection.py", "backend/app/noise_actions_archive.py",
    "backend/app/noise_target_actions.py", "backend/app/paper_noise_inputs.py",
    "backend/app/paper_noise_context.py", "backend/app/noise_evidence_archive.py",
    "backend/app/research_runs.py", "backend/app/paper_broker_transport.py",
    "backend/app/toss.py", "backend/app/broker_http.py", "backend/app/broker_coordination.py",
    "backend/app/broker_runtime.py", "backend/app/market.py", "backend/app/domain.py",
    "requirements-lock.txt",
)


class NoiseInputCollectionError(ValueError):
    """Fixed preparation failures, excluding bodies, credentials and account data."""


def _fail(code):
    raise NoiseInputCollectionError("NOISE_INPUT_COLLECTION_" + code)


def _day(day):
    try:
        if type(day) is not str or date.fromisoformat(day).isoformat() != day or not calendar().is_session(day):
            raise ValueError
    except (TypeError, ValueError, KeyError, OverflowError):
        _fail("DAY_INVALID")
    return day


def seed_request_plan(day, *, as_of):
    """Public, pure calendar plan; the target's preceding session must be closed."""
    day, cutoff = _day(day), history._time(as_of)
    previous = str(calendar().previous_session(day).date())
    wanted = [str(value.date()) for value in calendar().sessions_window(previous, -14)]
    closing = calendar().session_close(previous).to_pydatetime()
    if closing > cutoff:
        _fail("PREVIOUS_SESSION_NOT_CLOSED")
    midnight = datetime.fromisoformat(previous).replace(tzinfo=NY).astimezone(timezone.utc)
    return dict(day=day, symbol="SOXL", previous_day=previous, sessions=wanted,
        intraday=dict(interval="1m", start=iso(calendar().session_open(wanted[0]).to_pydatetime() + timedelta(minutes=1)),
                      before=iso(closing)),
        daily=dict(interval="1d", start=iso(midnight), before=iso(midnight)))


@contextmanager
def _private_writes():
    # Synchronous writes only: never leave a process umask changed across await.
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


class _Observation:
    def __init__(self, output, stage, day, selection):
        sources = {name: ROOT / name for name in SOURCES}
        sources["backend/app/noise_input_collection.py"] = Path(__file__)
        sources["backend/app/noise_toss_history.py"] = Path(history.__file__)
        self.saved, self.archives = [], {}
        with _private_writes():
            self.run = ResearchRun(output, inputs={}, code_files=sources)
            self.run.write_json("protocol.json", dict(schema_version=1, version=VERSION, stage=stage,
                day=day, symbol="SOXL", actual_receipts=True, returned_capture_only=True,
                capture_limit="Only captures returned by adapters; HTTP/decoding failures may have no raw body.",
                runtime_activated=False, performance_evidence=False))
            self.run.write_json("selection-lock.json", {**deepcopy(selection), "promotion_allowed": False,
                "implicit_latest_selection": False})

    async def candle(self, item):
        interval = item["request"]["query"]["interval"]
        prefix = f"captures/{len(self.saved) + 1:04d}-toss-{interval}"
        receipt = {key: item[key] for key in ("schema_version", "request", "response")}
        self._save(prefix, item["raw"], receipt, dict(source="toss", interval=interval))

    async def action(self, item):
        prefix = f"captures/{len(self.saved) + 1:04d}-{item['source']}-{item['page'] or 0}"
        self._save(prefix, item["raw"], item["receipt"], dict(source=item["source"], page=item["page"]))

    def _save(self, prefix, raw, receipt, identity):
        with _private_writes():
            self.run.write_bytes(prefix + ".body", raw)
            self.run.write_json(prefix + ".receipt.json", receipt)
        self.saved.append({**identity, "body": prefix + ".body", "receipt": prefix + ".receipt.json"})

    def write(self, name, value):
        with _private_writes():
            self.run.write_json(name, value)

    def finish(self, result):
        value = {"schema_version": 1, "version": VERSION, **result, "capture_count": len(self.saved),
                 "captures": deepcopy(self.saved), "returned_capture_only": True, "runtime_activated": False}
        with _private_writes():
            self.run.write_json("result.json", value)
            self.run.commit()
        return self.run.path, value

    def failed(self):
        if not self.run.completed:
            # A second storage failure must not replace the original failure or cancellation.
            with suppress(Exception), _private_writes():
                self.run.write_json("failure.json", dict(status="FAILED", reason="COLLECTION_OR_PUBLICATION_FAILED",
                    capture_count=len(self.saved), captures=deepcopy(self.saved), archives=dict(self.archives),
                    returned_capture_only=True, runtime_activated=False))


class _BorrowedReads:
    def __init__(self, client):
        self.client = client

    async def candle_capture(self, *args, **kwargs):
        validate_borrowed_paper_client(self.client, self.client.c)
        return await self.client.candle_capture(*args, **kwargs)


def _seed_reports(plan, minute, daily):
    for report, interval in ((minute, "1m"), (daily, "1d")):
        if (report["symbol"] != "SOXL" or report["interval"] != interval
                or report["price_basis"] != "unadjusted_usd" or report["complete"] is not True):
            _fail("HISTORY_INCOMPLETE_OR_WRONG_BASIS")
    available = {item["day"]: item for item in minute["sessions"]}
    if any(day not in available or available[day]["complete_session"] is not True for day in plan["sessions"]):
        _fail("FOURTEEN_COMPLETE_SESSIONS_REQUIRED")
    prior = [row for row in daily["rows"] if row["date"] < plan["day"]]
    if not prior or prior[-1]["date"] != plan["previous_day"]:
        _fail("PREVIOUS_DAILY_REQUIRED")


async def collect_seed_history(client, *, day, output, history_base, max_pages=128):
    """Capture a reusable seed through an already owned PAPER-only shared client.

    The caller owns the client and its runtime for the entire call. Partial
    reports are archived, then rejected; exceptions never return partial success.
    Captures acknowledged before a later failure or cancellation remain on disk.
    """
    plan = seed_request_plan(day, as_of=utcnow())
    if type(max_pages) is not int or not 1 <= max_pages <= history.MAX_PAGES:
        _fail("PAGE_LIMIT_INVALID")
    validate_borrowed_paper_client(client, getattr(client, "c", None))
    observed = _Observation(output, "SEED_HISTORY", day, dict(plan=plan, max_pages=max_pages))
    reports = {}
    try:
        for kind in ("intraday", "daily"):
            request = plan[kind]
            collected = await history.collect_history(_BorrowedReads(client), symbol="SOXL", **request,
                                                       max_pages=max_pages, on_capture=observed.candle)
            report = collected["report"]
            # Preserve the collector's actual final receipt/cutoff; publishing
            # must not silently re-date a history that has already been captured.
            archive = publish_toss_history(history_base, collected["captures"], symbol="SOXL", **request,
                                           as_of=report["as_of"], max_pages=max_pages)
            observed.archives[kind + "_id"] = archive.archive_id
            reports[kind] = archive.report()
            observed.write(kind + "-history.json", dict(archive_id=archive.archive_id, report=reports[kind]))
            if report["complete"] is not True:
                _fail("SEED_HISTORY_INCOMPLETE")
        _seed_reports(plan, reports["intraday"], reports["daily"])
        return observed.finish(dict(stage="SEED_HISTORY", day=day, **observed.archives,
            previous_day=plan["previous_day"], sessions=plan["sessions"], complete=True,
            collected_at={kind: report["as_of"] for kind, report in reports.items()}))
    except (Exception, asyncio.CancelledError):
        observed.failed()
        raise


async def prepare_daily_inputs(*, intraday_id, daily_id, day, output, history_base,
                               actions_base, inputs_base, transport=None):
    """Revalidate explicitly selected seed IDs before any public source request.

    This step downloads no broker history. Public action evidence remains
    bounded provider observation; unusable evidence is archived but cannot
    produce an input bundle. Returned IDs must be selected explicitly later.
    """
    started = utcnow()
    plan = seed_request_plan(day, as_of=started)
    opening, closing = (calendar().session_open(day).to_pydatetime(), calendar().session_close(day).to_pydatetime())
    if started.astimezone(NY).date().isoformat() != day or not opening + timedelta(minutes=15) <= started < closing:
        _fail("DAILY_OBSERVATION_WINDOW_REQUIRED")
    observed = _Observation(output, "DAILY_INPUTS", day, dict(intraday_id=intraday_id, daily_id=daily_id))
    try:
        minute = load_toss_history(history_base, intraday_id, as_of=started).report()
        daily = load_toss_history(history_base, daily_id, as_of=started).report()
        _seed_reports(plan, minute, daily)
        observed.archives.update(intraday_id=intraday_id, daily_id=daily_id)
        collected = await public.collect_target_actions(day=day, on_capture=observed.action, transport=transport)
        cutoff = utcnow()
        if cutoff < started or cutoff < history._time(collected["completed_at"]):
            _fail("CLOCK_REGRESSION")
        archive = publish_actions(actions_base, day=day, as_of=cutoff,
            **{key: collected[key] for key in ("nyse_pages", "nyse_recheck", "yahoo_capture", "issuer_capture")})
        observed.archives["actions_id"] = archive.archive_id
        report = archive.report()
        observed.write("actions-report.json", dict(archive_id=archive.archive_id, report=report))
        if cutoff >= closing or report["usable_for_paper_context"] is not True:
            _fail("CURRENT_ACTION_OBSERVATION_REQUIRED")
        # Re-read every raw history and action body again in the publisher.
        bundle = inputs.publish_inputs(inputs_base, history_base=history_base, intraday_id=intraday_id,
            daily_id=daily_id, actions_base=actions_base, actions_id=archive.archive_id, day=day, as_of=cutoff)
        observed.archives["inputs_id"] = bundle.archive_id
        return observed.finish(dict(stage="DAILY_INPUTS", day=day, **observed.archives,
            context_sha256=bundle.context().sha256, evaluated_at=iso(cutoff), valid_until=report["valid_until"],
            policy=report["policy"], evidence_basis=report["evidence_basis"], all_actions_complete=False))
    except (Exception, asyncio.CancelledError):
        observed.failed()
        raise
