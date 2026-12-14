"""Short isolated connection probe. No trading, continuous ledger or performance claim."""

import argparse
import asyncio
import hashlib
import json
import math
import signal
import socket
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values

from backend.app.config import Settings
from backend.app.domain import timestamp
from backend.app.engine import TradingEngine
from backend.app.runtime_observation import sample_state, summarize
from backend.app.storage import Store

ROOT = Path(__file__).resolve().parents[1]
PROBES = ROOT / "data/paper-probes"
CREDENTIALS = {"toss_client_id": "TOSS_CLIENT_ID", "toss_client_secret": "TOSS_CLIENT_SECRET",
               "toss_account_seq": "TOSS_ACCOUNT_SEQ"}


class ProbeError(Exception):
    """Only reviewed error codes, never provider or credential text."""


def now():
    return datetime.now(timezone.utc)


def write_new(path, value):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, allow_nan=False, sort_keys=True)
        handle.write("\n")


def reference_capital(raw_fx):
    try:
        fx = Decimal(raw_fx)
        if not fx.is_finite() or fx <= 0:
            raise ProbeError("INVALID_REFERENCE_FX")
        usd = (Decimal("1000000") / fx).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
        if usd <= 0 or not math.isfinite(float(usd)):
            raise ProbeError("INVALID_REFERENCE_CAPITAL")
        return fx, usd
    except (InvalidOperation, ValueError, OverflowError):
        raise ProbeError("INVALID_REFERENCE_FX") from None


def build_settings(database, usd):
    # Explicit constructor values for every field prevent ambient risk overrides.
    values = {name: field.get_default(call_default_factory=True) for name, field in Settings.model_fields.items()}
    env = dotenv_values(ROOT / ".env", interpolate=False)
    for field, key in CREDENTIALS.items():
        values[field] = env.get(key) or ""
    if not values["toss_client_id"] or not values["toss_client_secret"]:
        raise ProbeError("CREDENTIALS_MISSING")
    values.update(dry_run=True, data_source="toss", initial_capital=float(usd),
                  database_url="sqlite:///" + str(database), allow_kill_liquidation=False)
    return Settings(_env_file=None, **values)


def preserve_code(directory):
    files = [ROOT / "scripts/paper_session.py", ROOT / "requirements-lock.txt"]
    files.extend(sorted((ROOT / "backend/app").glob("*.py")))
    hashes = {}
    for path in files:
        name = path.relative_to(ROOT).as_posix()
        raw = path.read_bytes()
        target = directory / "code" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as handle:
            handle.write(raw)
        hashes[name] = hashlib.sha256(raw).hexdigest()
    return hashes


def observation(worker):
    state, received = worker.s, now()
    age = (received - timestamp(state["heartbeat"])).total_seconds()
    projected = {key: state.get(key) for key in ("worker_status", "ws_status", "reconciled", "running", "paused", "quotes")}
    projected.update(engine_online=0 <= age < 5 and state.get("worker_status") not in {"FAILED", "STOPPED"},
                     live={"armed": worker.live.s.get("armed")})
    sample = sample_state(projected, received)
    sample.update(api_available=False, observation_source="IN_PROCESS", state_available=True)
    return sample


async def run_probe(config, directory, deadline, monotonic_deadline, stopped):
    store = worker = task = None
    samples, failure = [], None
    started = time.monotonic()
    try:
        store = Store(config.database_url)
        if store.load() is not None:
            raise ProbeError("PROBE_DATABASE_NOT_EMPTY")
        worker = TradingEngine(config, store, paper_only=True)
        task = asyncio.create_task(worker.run(), name="paper_connection_probe")
        with (directory / "observations.jsonl").open("x", encoding="utf-8") as out:
            while stopped["reason"] is None and now() < deadline and time.monotonic() < monotonic_deadline:
                if task.done():
                    await task
                    raise ProbeError("WORKER_STOPPED")
                if worker.live.s.get("armed") is not False:
                    raise ProbeError("LIVE_BOUNDARY_BROKEN")
                if worker.s.get("running") is not False or worker.s.get("paused") is not True:
                    raise ProbeError("PAPER_PROBE_MUST_REMAIN_PAUSED")
                sample = observation(worker)
                sample["elapsed_monotonic_seconds"] = time.monotonic() - started
                if now() >= deadline or time.monotonic() >= monotonic_deadline:
                    break
                out.write(json.dumps(sample, allow_nan=False, sort_keys=True) + "\n")
                out.flush()
                samples.append(sample)
                remaining = min((deadline - now()).total_seconds(), monotonic_deadline - time.monotonic())
                await asyncio.sleep(max(0, min(1, remaining)))
    except ProbeError as error:
        failure = str(error)
    except asyncio.CancelledError:
        failure = "PROBE_CANCELLED"
    except Exception:
        failure = "PROBE_FAILED"
    finally:
        if worker is not None:
            worker.stopping = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=20)
            except asyncio.TimeoutError:
                failure = failure or "SHUTDOWN_TIMEOUT"
            except (asyncio.CancelledError, Exception):
                failure = failure or "WORKER_FAILED"
        try:
            if worker is not None and worker.client is not None and not worker.client.http.is_closed:
                await worker.client.close()
        except Exception:
            failure = failure or "CLIENT_CLOSE_FAILED"
        if store is not None:
            try:
                store.engine.dispose()
            except Exception:
                failure = failure or "DATABASE_CLOSE_FAILED"
    result = {**summarize(samples, 1), "schema_version": 1,
              "status": "FAILED" if failure else "STOPPED" if stopped["reason"] else "COMPLETED",
              "reason": failure or stopped["reason"] or "PROBE_DEADLINE", "finished_at": now().isoformat(),
              "probe_only": True, "capital_reinitialized": True, "performance_claim": False,
              "market_sessions_verified": 0, "paper_execution_sessions_verified": 0,
              "label": "별도 장부의 일시적 연결 확인 · 모의 주문·연속 운용·수익 검증 아님"}
    write_new(directory / "result.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference-fx", required=True)
    parser.add_argument("--fx-as-of", required=True)
    parser.add_argument("--fx-source", required=True)
    parser.add_argument("--minutes", type=float, default=2)
    args = parser.parse_args()
    lock, handlers, stopped = socket.socket(), {}, {"reason": None}

    def stop(signum, _frame):
        if stopped["reason"] is None:
            stopped["reason"] = "SIGNAL_" + signal.Signals(signum).name

    try:
        if not math.isfinite(args.minutes) or not 0 < args.minutes <= 10:
            raise ProbeError("PROBE_LIMIT_MUST_BE_WITHIN_TEN_MINUTES")
        fx, usd = reference_capital(args.reference_fx)
        fx_at = timestamp(args.fx_as_of)
        if not args.fx_source.strip():
            raise ProbeError("REFERENCE_METADATA_REQUIRED")
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            lock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            lock.bind(("127.0.0.1", 18764))
        except OSError:
            raise ProbeError("TOKEN_OWNER_BUSY") from None
        for signum in (signal.SIGINT, signal.SIGTERM):
            handlers[signum] = signal.signal(signum, stop)
        directory = PROBES / uuid4().hex
        config = build_settings(directory / "paper.db", usd)
        started = now()
        deadline = started + timedelta(minutes=args.minutes)
        monotonic_deadline = time.monotonic() + args.minutes * 60
        directory.mkdir(parents=True, mode=0o700, exist_ok=False)
        write_new(directory / "profile.json", {
            "schema_version": 1, "probe_only": True, "continuity_or_performance_evidence": False,
            "started_at": started.isoformat(), "deadline": deadline.isoformat(), "reference_krw": "1000000",
            "reference_fx_krw_per_usd": str(fx), "reference_fx_as_of": fx_at.isoformat(),
            "reference_fx_source": args.fx_source, "fx_is_current_quote": False, "initial_usd": str(usd),
            "conversion_rounding": "USD_CENT_FLOOR", "settings": config.public(),
            "code_sha256": preserve_code(directory), "source_provenance": "SOURCE_FILES_ONLY"})
        result = asyncio.run(run_probe(config, directory, deadline, monotonic_deadline, stopped))
        hashes = {name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
                  for name in ("profile.json", "observations.jsonl", "result.json") if (directory / name).exists()}
        write_new(directory / "seal.json", {"sha256": hashes})
        print(json.dumps({"status": result["status"], "reason": result["reason"], "run": directory.name,
                          "sample_count": result["sample_count"], "market_sessions_verified": 0,
                          "connected_samples": result["connected_reconciled_samples"]}))
        return 1 if result["status"] == "FAILED" else 0
    except ProbeError as error:
        print(json.dumps({"status": "REJECTED", "reason": str(error)}))
        return 2
    except Exception:
        print(json.dumps({"status": "FAILED", "reason": "PROBE_SETUP_FAILED"}))
        return 1
    finally:
        try:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
        finally:
            lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
