"""Read-only feed health observations. These are sampled states, never paper fills."""

import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path

SYMBOLS = ("SOXL", "TQQQ")
SUMMARY_SCHEMA_VERSION = 2


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def utc(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    return None


def number(value):
    return float(value) if type(value) in (float, int) and math.isfinite(value) and value > 0 else None


def boolean(value):
    return value if type(value) is bool else None


def sample_state(state, received_at):
    """Strict projection: no credentials, account values, orders, logs or arbitrary text."""
    if received_at.tzinfo is None:
        raise ValueError("OBSERVATION_TIMEZONE_REQUIRED")
    if not isinstance(state, dict) or "engine_online" not in state:
        raise ValueError("INVALID_RUNTIME_STATE")
    now = received_at.astimezone(timezone.utc)
    worker = state.get("worker_status")
    connection = state.get("ws_status")
    live = state.get("live") if isinstance(state.get("live"), dict) else {}
    quotes = state.get("quotes") if isinstance(state.get("quotes"), dict) else {}
    result = {
        "received_at": now.isoformat(),
        "api_available": True,
        "engine_online": boolean(state.get("engine_online")),
        "worker_status": worker if worker in ("STARTING", "RUNNING", "STOPPED", "FAILED") else "UNKNOWN",
        "ws_status": connection if connection in ("CONNECTED", "DISCONNECTED", "RECONNECTING") else "UNKNOWN",
        "reconciled": boolean(state.get("reconciled")),
        "paper_running": boolean(state.get("running")),
        "paper_paused": boolean(state.get("paused")),
        "live_armed": boolean(live.get("armed")),
        "symbols": {},
    }
    for symbol in SYMBOLS:
        q = quotes.get(symbol)
        if not isinstance(q, dict):
            result["symbols"][symbol] = {"available": False}
            continue
        trade_at, quote_at = utc(q.get("time")), utc(q.get("quote_time"))
        price, bid, ask = number(q.get("price")), number(q.get("bid")), number(q.get("ask"))
        trade_age = (now - trade_at).total_seconds() if trade_at else None
        quote_age = (now - quote_at).total_seconds() if quote_at else None
        result["symbols"][symbol] = {
            "available": True,
            "price": price,
            "bid": bid,
            "ask": ask,
            "trade_at": trade_at.isoformat() if trade_at else None,
            "quote_at": quote_at.isoformat() if quote_at else None,
            "trade_age_seconds": trade_age,
            "quote_age_seconds": quote_age,
            "fresh_trade_15s": price is not None and trade_age is not None and 0 <= trade_age <= 15,
            "fresh_book_2s": bid is not None
            and ask is not None
            and bid < ask
            and quote_age is not None
            and 0 <= quote_age <= 2,
        }
    return result


def failed_sample(received_at, error_code):
    if received_at.tzinfo is None:
        raise ValueError("OBSERVATION_TIMEZONE_REQUIRED")
    allowed = {"API_UNAVAILABLE", "API_INVALID_RESPONSE", "API_HTTP_ERROR"}
    if error_code not in allowed:
        raise ValueError("INVALID_OBSERVATION_ERROR_CODE")
    return {
        "received_at": received_at.astimezone(timezone.utc).isoformat(),
        "api_available": False,
        "error_code": error_code,
    }


def envelope(sample, sequence, previous_hash):
    body = {"sequence": sequence, "previous_sha256": previous_hash, "sample": sample}
    return {**body, "sha256": hashlib.sha256(canonical(body).encode()).hexdigest()}


def final_seal(protocol_raw, count, last_hash, result_raw):
    """Local accidental-change/truncation detection, not tamper-proof attestation."""
    return {
        "schema_version": 1,
        "protocol_sha256": hashlib.sha256(protocol_raw).hexdigest(),
        "sample_count": count,
        "last_sample_sha256": last_hash,
        "result_sha256": hashlib.sha256(result_raw).hexdigest(),
    }


def verify_rows(rows, *, seal=None, protocol_raw=None, result_raw=None):
    """Without a terminal seal this verifies a prefix, never archive completeness."""
    previous = None
    samples = []
    try:
        for sequence, row in enumerate(rows, 1):
            if row != envelope(row["sample"], sequence, previous):
                raise ValueError("OBSERVATION_CHAIN_MISMATCH")
            previous = row["sha256"]
            samples.append(row["sample"])
    except (KeyError, TypeError) as exc:
        raise ValueError("INVALID_OBSERVATION_ROW") from exc
    if seal is not None:
        if not isinstance(protocol_raw, bytes) or not isinstance(result_raw, bytes):
            raise ValueError("OBSERVATION_SEAL_BYTES_REQUIRED")
        if seal != final_seal(protocol_raw, len(samples), previous, result_raw):
            raise ValueError("OBSERVATION_SEAL_MISMATCH")
    return samples


def verify_completed_run(path):
    """A missing seal or incomplete file cannot be reported as a verified run."""
    path = Path(path)
    protocol_raw = (path / "protocol.json").read_bytes()
    result_raw = (path / "result.json").read_bytes()
    seal = json.loads((path / "seal.json").read_bytes())
    raw = (path / "samples.jsonl").read_bytes()
    if raw and not raw.endswith(b"\n"):
        raise ValueError("OBSERVATION_FILE_TRUNCATED")
    rows = [json.loads(line) for line in raw.splitlines()]
    samples = verify_rows(rows, seal=seal, protocol_raw=protocol_raw, result_raw=result_raw)
    protocol, result = json.loads(protocol_raw), json.loads(result_raw)
    if result.get("status") not in {"STOPPED", "COMPLETED"}:
        raise ValueError("OBSERVATION_NOT_FINAL")
    if result.get("deadline") != protocol.get("deadline"):
        raise ValueError("OBSERVATION_DEADLINE_MISMATCH")
    for name, expected in protocol.get("code_sha256", {}).items():
        # Archives created on Windows retain backslashes in their sealed manifest.
        # Normalize only when resolving a path; never rewrite the original bytes.
        source = path / "code" / name.replace("\\", "/")
        if not source.resolve().is_relative_to((path / "code").resolve()):
            raise ValueError("INVALID_OBSERVATION_CODE_PATH")
        if hashlib.sha256(source.read_bytes()).hexdigest() != expected:
            raise ValueError("OBSERVATION_CODE_SNAPSHOT_CHANGED")
    summary_version = protocol.get("summary_schema_version", 1)
    for key, value in summarize(samples, protocol["interval_seconds"], schema_version=summary_version).items():
        if result.get(key) != value:
            raise ValueError("OBSERVATION_SUMMARY_MISMATCH")
    deadline = utc(protocol.get("deadline"))
    if deadline is None or any(
        utc(s.get("received_at")) is None or utc(s["received_at"]) >= deadline for s in samples
    ):
        raise ValueError("OBSERVATION_OUTSIDE_DEADLINE")
    return result


def summarize(samples, interval_seconds, *, schema_version=SUMMARY_SCHEMA_VERSION):
    """Do not infer exact outage durations or executions from intermittent polling."""
    if type(schema_version) is not int or schema_version not in (1, SUMMARY_SCHEMA_VERSION):
        raise ValueError("UNSUPPORTED_OBSERVATION_SUMMARY_SCHEMA")
    count = len(samples)
    times = [utc(s.get("received_at")) for s in samples]
    wall_gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:]) if a and b]
    elapsed = [s.get("elapsed_monotonic_seconds") for s in samples]
    has_monotonic = count > 0 and all(
        type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in elapsed
    )
    gaps = [b - a for a, b in zip(elapsed, elapsed[1:])] if has_monotonic else wall_gaps
    symbols = {}
    for symbol in SYMBOLS:
        observed = [s.get("symbols", {}).get(symbol, {}) for s in samples]
        symbols[symbol] = {
            "available_samples": sum(q.get("available") is True for q in observed),
            "fresh_trade_samples": sum(q.get("fresh_trade_15s") is True for q in observed),
            "fresh_book_samples": sum(q.get("fresh_book_2s") is True for q in observed),
        }
    result = {
        "label": "로컬 시세 상태의 간헐적 관찰 · 주문 체결 성과 아님",
        "sample_count": count,
        "first_received_at": samples[0]["received_at"] if count else None,
        "last_received_at": samples[-1]["received_at"] if count else None,
        "api_available_samples": sum(s.get("api_available") is True for s in samples),
        "connected_reconciled_samples": sum(
            s.get("engine_online") is True
            and s.get("ws_status") == "CONNECTED"
            and s.get("reconciled") is True
            for s in samples
        ),
        "live_armed_observed": any(s.get("live_armed") is True for s in samples),
        "poll_gap_clock": "monotonic" if has_monotonic else "wall_clock",
        "wall_clock_backwards_count": sum(g < 0 for g in wall_gaps),
        "monotonic_backwards_count": sum(g < 0 for g in gaps) if has_monotonic else 0,
        "long_poll_gaps": sum(g > interval_seconds * 2 for g in gaps),
        "max_poll_gap_seconds": max(gaps) if gaps else None,
        "symbols": symbols,
        "paper_execution_sessions_verified": 0,
    }
    if schema_version == SUMMARY_SCHEMA_VERSION:
        result.update(
            summary_schema_version=SUMMARY_SCHEMA_VERSION,
            paper_running_samples=sum(s.get("paper_running") is True for s in samples),
            paper_paused_samples=sum(s.get("paper_paused") is True for s in samples),
            paper_running_unknown_samples=sum(type(s.get("paper_running")) is not bool for s in samples),
            paper_paused_unknown_samples=sum(type(s.get("paper_paused")) is not bool for s in samples),
            live_armed_unknown_samples=sum(type(s.get("live_armed")) is not bool for s in samples),
            connected_active_paper_samples=sum(
                s.get("api_available") is True
                and s.get("engine_online") is True
                and s.get("worker_status") == "RUNNING"
                and s.get("ws_status") == "CONNECTED"
                and s.get("reconciled") is True
                and s.get("paper_running") is True
                and s.get("paper_paused") is False
                and s.get("live_armed") is False
                for s in samples
            ),
        )
    return result
