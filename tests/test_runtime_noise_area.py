"""Causal prefix parity and invalid-input checks; no client or broker objects."""
import json
from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path

import pytest

from backend.app.domain import Bar, iso, timestamp
from backend.app.forward_validation import hashes
from backend.app.market import aggregate, calendar
from backend.app.research_runs import digest, json_bytes, latest_run
from backend.app.runtime_noise_area import (
    NoiseAreaError,
    append_completed_session,
    build_row,
    decision,
    normalize_seed,
)
from backend.app.sourced_strategies import entry, prepare
from scripts.validate_noise_runtime import run_validation, validate_session


def fixture(day="2026-08-03", *, interval=5):
    cal = calendar()
    previous = cal.previous_session(day)
    history = cal.sessions_window(previous, -14)
    seed = []
    for session_day in history:
        name = str(session_day.date())
        minutes = int((cal.session_close(name) - cal.session_open(name)).total_seconds() / 60)
        seed.append({"day": name, "moves": {str(i): .01 for i in range(5, minutes + 1, 5)}})
    start, end = cal.session_open(day).to_pydatetime(), cal.session_close(day).to_pydatetime()
    count = int((end - start).total_seconds() / 60 / interval)
    bars = [Bar("SOXL", iso(start + timedelta(minutes=interval * (i + 1))),
                100. if i == 0 else 102., 103., 99., 102., 100000.)
            for i in range(count)]
    daily = [{"date": str(previous.date()), "open": 100., "high": 101., "low": 99., "close": 100.}]
    received = cal.session_close(previous).to_pydatetime() + timedelta(minutes=10)
    return bars, seed, daily, dict(day=day, opening=start, closing=end, daily_received_at=received)


def row_for(bars, seed, daily, args, count, *, interval=5, dividends=None, as_of=None):
    return build_row(args["day"], bars[:count], seed, daily, dividends or {},
                     opening=args["opening"], closing=args["closing"],
                     daily_received_at=args["daily_received_at"],
                     as_of=as_of or timestamp(bars[count - 1].time), interval=interval)


@pytest.mark.parametrize("day", ["2026-08-03", "2026-03-09", "2026-11-27"])
def test_every_five_minute_prefix_matches_frozen_full_session(day):
    bars, seed, daily, args = fixture(day)
    before = deepcopy((seed, daily, bars))
    normalized = normalize_seed(seed, before_day=day)
    reference, _ = prepare([(day, bars)], daily, {}, 5, seed=normalized)
    for count, expected in enumerate(reference, 1):
        actual = row_for(bars, seed, daily, args, count)
        assert actual == expected
        assert entry(actual, "noise_area") == entry(expected, "noise_area")
    assert (seed, daily, bars) == before


def test_one_minute_aggregation_uses_five_minute_typical_price_vwap():
    minutes, seed, daily, args = fixture(interval=1)
    five = aggregate(minutes, 5)
    rows, _ = prepare([(args["day"], five)], daily, {}, 5,
                      seed=normalize_seed(seed, before_day=args["day"]))
    for count in range(1, len(minutes) + 1):
        row = row_for(minutes, seed, daily, args, count, interval=1)
        if count < 5:
            assert row is None
        else:
            assert row == rows[count // 5 - 1]
    assert row_for(minutes, seed, daily, args, 31, interval=1)["bar"].time == minutes[29].time


def test_future_daily_and_dividend_values_cannot_change_a_prefix():
    bars, seed, daily, args = fixture()
    original = row_for(bars, seed, daily, args, 6)
    future = daily + [{"date": "2026-08-03", "close": 99999}, {"date": "2026-08-04", "close": 0}]
    changed = row_for(bars, seed, future, args, 6,
                      dividends={"2026-08-04": 9999})
    assert changed == original
    mutated_tail = bars[:6] + [Bar(b.symbol, b.time, 999., 999., 999., 999., b.volume) for b in bars[6:]]
    assert row_for(mutated_tail, seed, daily, args, 6) == original


def test_current_ex_dividend_changes_anchor_but_future_dividend_does_not():
    bars, seed, daily, args = fixture()
    daily[0].update(open=102., high=103., low=101., close=102.)
    plain = row_for(bars, seed, daily, args, 6)
    ex_date = row_for(bars, seed, daily, args, 6, dividends={args["day"]: 1.})
    assert plain["upper"] == pytest.approx(102 * 1.01)
    assert ex_date["upper"] == pytest.approx(101 * 1.01)


def test_short_prior_session_does_not_borrow_the_fifteenth_session():
    bars, seed, daily, args = fixture("2026-12-01")
    assert any(len(item["moves"]) == 42 for item in seed)
    late = row_for(bars, seed, daily, args, 60)
    assert late["upper"] is None
    assert entry(late, "noise_area")[0] == "band_warmup"


@pytest.mark.parametrize("mutation", ["13", "future", "duplicate_day", "missing_move",
                                     "duplicate_move", "nan_move", "bool_move", "negative"])
def test_invalid_seed_is_not_silently_repaired(mutation):
    bars, seed, daily, args = fixture()
    if mutation == "13":
        seed.pop()
    elif mutation == "future":
        seed[-1]["day"] = args["day"]
    elif mutation == "duplicate_day":
        seed[-1]["day"] = seed[-2]["day"]
    elif mutation == "missing_move":
        seed[-1]["moves"].pop("5")
    elif mutation == "duplicate_move":
        seed[-1]["moves"][5] = .01
    else:
        seed[-1]["moves"]["5"] = {"nan_move": float("nan"), "bool_move": True, "negative": -.1}[mutation]
    with pytest.raises(NoiseAreaError):
        row_for(bars, seed, daily, args, 6)


@pytest.mark.parametrize("mutation", ["gap", "duplicate", "reverse", "future", "wrong_symbol", "bool_price"])
def test_invalid_minute_prefix_is_rejected(mutation):
    bars, seed, daily, args = fixture(interval=1)
    prefix = bars[:10]
    if mutation == "gap":
        prefix.pop(2)
    elif mutation == "duplicate":
        prefix[2] = prefix[1]
    elif mutation == "reverse":
        prefix.reverse()
    elif mutation == "wrong_symbol":
        b = prefix[0]
        prefix[0] = Bar("TQQQ", b.time, b.open, b.high, b.low, b.close, b.volume)
    elif mutation == "bool_price":
        b = prefix[0]
        prefix[0] = Bar("SOXL", b.time, True, b.high, b.low, b.close, b.volume)
    as_of = timestamp(bars[8].time) if mutation == "future" else timestamp(bars[9].time)
    with pytest.raises(NoiseAreaError):
        build_row(args["day"], prefix, seed, daily, {}, **{k: v for k, v in args.items() if k != "day"},
                  as_of=as_of)


def test_missing_daily_close_partial_snapshot_and_future_receipt_are_rejected():
    bars, seed, daily, args = fixture()
    with pytest.raises(NoiseAreaError, match="PREVIOUS_DAILY_CLOSE_MISSING"):
        row_for(bars, seed, [], args, 6)
    for bad_time in (args["daily_received_at"] - timedelta(hours=2),
                     timestamp(bars[6].time)):
        bad = {**args, "daily_received_at": bad_time}
        with pytest.raises(NoiseAreaError, match="DAILY_SNAPSHOT"):
            row_for(bars, seed, daily, bad, 6)


def test_complete_session_archive_only_and_inputs_remain_unchanged():
    bars, seed, daily, args = fixture()
    before = deepcopy(seed)
    call = dict(as_of=args["closing"], opening=args["opening"], closing=args["closing"], interval=5)
    with pytest.raises(NoiseAreaError, match="SESSION_NOT_COMPLETE"):
        append_completed_session(seed, args["day"], bars[:-1], **call)
    with pytest.raises(NoiseAreaError, match="SESSION_NOT_COMPLETE"):
        append_completed_session(seed, args["day"], bars, **{**call, "as_of": args["closing"] - timedelta(seconds=1)})
    actual = append_completed_session(seed, args["day"], bars, **call)
    _, reference = prepare([(args["day"], bars)], daily, {}, 5,
                            seed=normalize_seed(seed, before_day=args["day"]))
    assert actual == reference[-14:] and seed == before
    with pytest.raises(NoiseAreaError, match="FUTURE_OR_UNORDERED_SEED"):
        append_completed_session(actual, args["day"], bars, **call)


def test_zero_volume_minutes_are_allowed_but_zero_five_minute_groups_are_not():
    bars, seed, daily, args = fixture(interval=1)
    for i in range(4):
        b = bars[i]
        bars[i] = Bar(b.symbol, b.time, b.open, b.high, b.low, b.close, 0)
    assert row_for(bars, seed, daily, args, 5, interval=1)["bar"].volume > 0
    b = bars[4]
    bars[4] = Bar(b.symbol, b.time, b.open, b.high, b.low, b.close, 0)
    with pytest.raises(NoiseAreaError, match="ZERO_VOLUME"):
        row_for(bars, seed, daily, args, 5, interval=1)


def controls(**changes):
    return dict(quantity=0, equity=739.12, day_start_equity=739.12,
                daily_halted=False, entries=0, **changes)


def archived_session(symbol="SOXL"):
    bars, seed, daily, args = fixture()
    record = dict(day=args["day"], symbol=symbol,
                  bars=[{**asdict(bar), "symbol": symbol} for bar in bars],
                  daily=daily, dividends={}, recorded_at=iso(args["closing"]),
                  provenance={"1d": {"received_at": iso(args["daily_received_at"])}})
    return record, seed


@pytest.mark.parametrize("bad_receipt", ["partial_daily", "future_receipt", "unfinished_session"])
def test_parity_diagnostic_uses_actual_archive_receipts(bad_receipt):
    record, seed = archived_session()
    if bad_receipt == "unfinished_session":
        record["recorded_at"] = iso(timestamp(record["bars"][-1]["time"]) - timedelta(seconds=1))
        error = "PARITY_SESSION_NOT_FINALIZED"
    else:
        receipt = record["provenance"]["1d"]
        receipt["received_at"] = iso(
            timestamp(receipt["received_at"]) - timedelta(hours=1)
            if bad_receipt == "partial_daily"
            else timestamp(record["recorded_at"]) + timedelta(seconds=1))
        error = "DAILY_SNAPSHOT"
    with pytest.raises(ValueError, match=error):
        validate_session(record, seed)


def test_parity_run_preserves_inputs_and_failed_rerun_cannot_replace_completed(tmp_path):
    project = Path(__file__).resolve().parents[1]
    cohort, output = tmp_path / "cohort", tmp_path / "diagnostic"
    (cohort / "sessions").mkdir(parents=True)
    record, seed = archived_session()
    protocol = dict(code_hashes=hashes(project), first_eligible_session=record["day"],
                    warmup={symbol: {"seed": seed} for symbol in ("SOXL", "TQQQ")})
    raw = json_bytes(protocol)
    (cohort / "protocol.json").write_bytes(raw)
    (cohort / "seal.json").write_bytes(json_bytes({"protocol_sha256": digest(raw)}))
    for symbol in ("SOXL", "TQQQ"):
        session, _ = archived_session(symbol)
        raw = json_bytes(session)
        path = cohort / "sessions" / f"{symbol}-{session['day']}.session.json"
        path.write_bytes(raw)
        path.with_suffix(".seal.json").write_bytes(json_bytes({"sha256": digest(raw)}))
    original = {path: path.read_bytes() for path in cohort.rglob("*.json")}
    result = run_validation(project, cohort, output)
    assert result["prefixes"] == 156 and result["distinct_sessions"] == 1
    assert result["symbol_sessions"] == 2 and result["live_ready"] is False
    run, manifest = latest_run(output)
    report = json.loads((run / "result.json").read_bytes())
    assert report["counts_as_realtime_sessions"] == 0
    assert report["counts_as_new_profitability_evidence"] is False
    assert manifest["status"] == "COMPLETE"
    assert all(path.read_bytes() == raw for path, raw in original.items())
    saved_pointer = (output / "latest.json").read_bytes()
    corrupted = cohort / "sessions" / f"SOXL-{record['day']}.session.json"
    corrupted.write_bytes(corrupted.read_bytes() + b" ")
    with pytest.raises(ValueError, match="PARITY_SESSION_CHANGED"):
        run_validation(project, cohort, output)
    assert (output / "latest.json").read_bytes() == saved_pointer
    assert latest_run(output)[0] == run


@pytest.mark.parametrize("source", ["seed", "ledger"])
def test_oversized_integer_is_rejected_with_defined_validation_error(source):
    bars, seed, daily, args = fixture()
    if source == "seed":
        seed[-1]["moves"]["5"] = 10**400
        with pytest.raises(NoiseAreaError, match="INVALID_SEED"):
            normalize_seed(seed, before_day=args["day"])
    else:
        row = row_for(bars, seed, daily, args, 6)
        with pytest.raises(NoiseAreaError, match="LEDGER_CONTROLS_INVALID"):
            decision(row, **{**controls(), "equity": 10**400})


def test_decision_boundaries_stop_distance_integer_size_and_reentry():
    bars, seed, daily, args = fixture()
    row = row_for(bars, seed, daily, args, 6)
    result = decision(row, **controls())
    assert result["signal"] == "BUY" and result["planned_quantity"] == 1
    assert result["stop"] == min(max(row["upper"], row["vwap"]), row["bar"].close * .997)
    assert decision(row_for(bars, seed, daily, args, 5), **controls())["reason"] == "band_time"
    assert decision(row, **{**controls(), "entries": 2})["reason"] == "entry_limit"
    at = timestamp(row["bar"].time)
    for seconds, expected in [(1799, "cooldown"), (1800, "noise_area")]:
        out = decision(row, **controls(last_flat_at=iso(at - timedelta(seconds=seconds))))
        assert out["reason"] == expected
    narrow = {**row, "upper": row["bar"].close - .01}
    assert decision(narrow, **controls())["stop"] == row["bar"].close * .997
    assert decision(row, **{**controls(), "equity": 1})["reason"] == "daily_loss_guard"


def test_daily_halt_is_latched_even_with_pending_and_intrabar_low_is_not_a_fill():
    bars, seed, daily, args = fixture()
    row = row_for(bars, seed, daily, args, 6)
    out = decision(row, **{**controls(), "equity": 700, "pending": True})
    assert out["daily_halted"] is True and out["signal"] == "WAIT"
    exact = decision(row, **{**controls(), "equity": 739.12 * .98})
    assert exact["daily_halted"] is False  # Frozen < comparison, not <=.
    b = row["bar"]
    changed = {**row, "bar": Bar(b.symbol, b.time, b.open, b.high, 1., b.close, b.volume)}
    assert decision(changed, **{**controls(), "quantity": 1}) == decision(row, **{**controls(), "quantity": 1})


def test_short_session_exit_uses_calendar_and_final_row_cannot_enter():
    bars, seed, daily, args = fixture("2026-11-27")
    penultimate = row_for(bars, seed, daily, args, len(bars) - 1)
    assert decision(penultimate, **{**controls(), "quantity": 1})["reason"] == "session_exit"
    last = row_for(bars, seed, daily, args, len(bars))
    assert decision(last, **controls())["reason"] == "no_next_bar"


@pytest.mark.parametrize("interval", [1, 5])
def test_finite_volumes_cannot_overflow_into_a_buy_signal(interval):
    bars, seed, daily, args = fixture(interval=interval)
    for i in range(30 // interval):
        b = bars[i]
        bars[i] = Bar(b.symbol, b.time, b.open, b.high, b.low, b.close, 1e308)
    with pytest.raises(NoiseAreaError, match="NONFINITE|ROW_INVALID"):
        row_for(bars, seed, daily, args, 30 // interval, interval=interval)


@pytest.mark.parametrize("field,value", [
    ("vwap", float("nan")), ("upper", float("inf")), ("minute", True),
    ("has_next", 1), ("interval", 60), ("next_open_is_last", True),
])
def test_decision_rejects_invalid_indicator_or_clock_rows(field, value):
    bars, seed, daily, args = fixture()
    row = row_for(bars, seed, daily, args, 6)
    row[field] = value
    with pytest.raises(NoiseAreaError, match="ROW_INVALID"):
        decision(row, **controls())
