"""Supplied-evidence validation only; synthetic data, no filesystem source reads."""
from copy import deepcopy
from datetime import timedelta

import pytest

from backend.app.domain import Bar, iso
from backend.app.market import calendar
from backend.app.paper_noise_context import BASIS, NoiseAreaContext, NoiseAreaContextError, data_hash
from backend.app.runtime_noise_area import build_row


def context_payload(day="2026-08-03", *, symbol="SOXL", interval=5):
    """Reusable normalized synthetic evidence. Raw hashes are references only."""
    cal = calendar()
    previous = cal.previous_session(day)
    opening, closing = cal.session_open(day).to_pydatetime(), cal.session_close(day).to_pydatetime()
    receipt = cal.session_close(previous).to_pydatetime() + timedelta(minutes=10)

    def source(data, at=receipt):
        return dict(provider="synthetic", dataset="test.fixture", symbol=symbol, price_basis=BASIS,
                    received_at=iso(at), raw_sha256=data_hash({"synthetic_raw": data}), data_sha256=data_hash(data))

    def bars_for(name):
        start, end = cal.session_open(name).to_pydatetime(), cal.session_close(name).to_pydatetime()
        count = int((end - start).total_seconds() / 60 / interval)
        return [Bar(symbol, iso(start + timedelta(minutes=interval * (i + 1))),
                    100. if i == 0 else 102., 103., 99., 102., 100000., "synthetic").dict()
                for i in range(count)]

    sessions = []
    for session in cal.sessions_window(previous, -14):
        name = str(session.date())
        bars = bars_for(name)
        sessions.append(dict(day=name, interval=interval, bars=bars,
                             source=source(bars, cal.session_close(name).to_pydatetime() + timedelta(minutes=10))))
    daily = [dict(date=str(previous.date()), open=100., high=101., low=99., close=100.)]
    payload = dict(schema_version=1, symbol=symbol, day=day, price_basis=BASIS, sessions=sessions,
                   exclusions=[], daily=dict(rows=daily, source=source(daily)),
                   dividends=dict(events={}, source=source({})), splits=dict(events={}, source=source({})))
    current = [Bar(**raw) for raw in bars_for(day)]
    return payload, current, dict(opening=opening, closing=closing, as_of=opening + timedelta(minutes=30))


def rehash(payload):
    for session in payload["sessions"]:
        session["source"]["data_sha256"] = data_hash(session["bars"])
    payload["daily"]["source"]["data_sha256"] = data_hash(payload["daily"]["rows"])
    for name in ("dividends", "splits"):
        payload[name]["source"]["data_sha256"] = data_hash(payload[name]["events"])


@pytest.mark.parametrize("day,interval,symbol", [
    ("2026-08-03", 1, "SOXL"), ("2026-03-09", 5, "TQQQ"), ("2026-11-27", 5, "SOXL"),
])
def test_context_derives_seed_from_full_prior_sessions_and_copies_all_evidence(day, interval, symbol):
    payload, bars, clock = context_payload(day, symbol=symbol, interval=interval)
    original = deepcopy(payload)
    context = NoiseAreaContext(payload, as_of=clock["as_of"])
    count = 30 // interval
    row = context.row(bars[:count], as_of=clock["as_of"], interval=interval)
    assert context.day == day and context.symbol == symbol
    assert context.opening == clock["opening"] and context.closing == clock["closing"]
    assert context.sha256 == data_hash(payload)
    assert context.as_dict() == original
    # The raw first opening is100 and all completed closes102 => same-time move .02.
    assert row["upper"] == pytest.approx(102.)
    expected = build_row(day, bars[:count], context._seed, payload["daily"]["rows"], {},
                         as_of=clock["as_of"], daily_received_at=payload["daily"]["source"]["received_at"],
                         opening=context.opening, closing=context.closing, symbol=symbol, interval=interval)
    assert row == expected
    payload["sessions"][0]["bars"][0]["close"] = 1.
    copied = context.as_dict()
    copied["dividends"]["events"][day] = 99.
    assert context.as_dict() == original and context.sha256 == data_hash(original)
    assert context.row(bars[:count], as_of=clock["as_of"], interval=interval) == row


@pytest.mark.parametrize("change", ["current_seed", "incomplete", "duplicate", "future_bar", "wrong_symbol",
                                    "zero_five_volume", "thirteen", "nonfinite", "bool_price"])
def test_raw_seed_cannot_be_replaced_by_unproved_moves_or_incomplete_sessions(change):
    payload, _, clock = context_payload()
    item = payload["sessions"][-1]
    if change == "current_seed":
        item["day"] = payload["day"]
    elif change == "incomplete":
        item["bars"].pop()
    elif change == "duplicate":
        item["bars"][2] = deepcopy(item["bars"][1])
    elif change == "future_bar":
        item["bars"][-1]["time"] = iso(clock["closing"])
    elif change == "wrong_symbol":
        item["bars"][0]["symbol"] = "TQQQ"
    elif change == "zero_five_volume":
        item["bars"][0]["volume"] = 0
    elif change == "thirteen":
        payload["sessions"].pop()
    elif change == "nonfinite":
        item["bars"][0]["close"] = float("nan")
    else:
        item["bars"][0]["open"] = True
    if change != "nonfinite":
        rehash(payload)
    with pytest.raises(NoiseAreaContextError):
        NoiseAreaContext(payload, as_of=clock["as_of"])


@pytest.mark.parametrize("which", ["sessions", "daily", "dividends", "splits"])
@pytest.mark.parametrize("kind", ["premature", "future", "wrong_basis", "wrong_symbol", "content_changed"])
def test_all_snapshots_need_finalized_available_matching_source_content(which, kind):
    payload, _, clock = context_payload()
    snap = payload["sessions"][-1] if which == "sessions" else payload[which]
    source = snap["source"]
    if kind == "premature":
        source["received_at"] = iso(calendar().session_open(payload["sessions"][-1]["day"]).to_pydatetime())
    elif kind == "future":
        source["received_at"] = iso(clock["as_of"] + timedelta(seconds=1))
    elif kind == "wrong_basis":
        source["price_basis"] = "split_adjusted"
    elif kind == "wrong_symbol":
        source["symbol"] = "TQQQ"
    else:
        source["data_sha256"] = "0" * 64
    with pytest.raises(NoiseAreaContextError):
        NoiseAreaContext(payload, as_of=clock["as_of"])


def test_late_snapshot_cannot_retroactively_supply_an_earlier_decision():
    payload, bars, clock = context_payload()
    late = clock["as_of"] + timedelta(seconds=1)
    payload["dividends"]["source"]["received_at"] = iso(late)
    context = NoiseAreaContext(payload, as_of=late)
    with pytest.raises(NoiseAreaContextError, match="RECEIPT_AFTER_DECISION"):
        context.row(bars[:6], as_of=clock["as_of"], interval=5)


def test_stale_fourteen_sessions_require_explicit_evidence_for_intervening_missing_day():
    payload, _, clock = context_payload()
    missing = payload["sessions"].pop()
    old_day = str(calendar().previous_session(payload["sessions"][0]["day"]).date())
    earlier, _, _ = context_payload(payload["sessions"][0]["day"])
    assert earlier["sessions"][-1]["day"] == old_day
    payload["sessions"].insert(0, earlier["sessions"][-1])
    with pytest.raises(NoiseAreaContextError, match="UNEXPLAINED_SESSION_GAP"):
        NoiseAreaContext(payload, as_of=clock["as_of"])
    payload["exclusions"] = [dict(day=missing["day"], reason="incomplete-provider-session",
                                  received_at=missing["source"]["received_at"], evidence_sha256="1" * 64)]
    context = NoiseAreaContext(payload, as_of=clock["as_of"])
    assert context.as_dict()["exclusions"] == payload["exclusions"]
    payload["exclusions"].append(deepcopy(payload["exclusions"][0]))
    with pytest.raises(NoiseAreaContextError, match="EXCLUSIONS_INVALID"):
        NoiseAreaContext(payload, as_of=clock["as_of"])


@pytest.mark.parametrize("change", ["missing_previous", "current_daily", "future_daily", "duplicate_daily",
                                    "missing_dividends", "missing_splits", "current_split"])
def test_daily_and_corporate_action_context_is_explicit_and_current(change):
    payload, _, clock = context_payload()
    if change == "missing_previous":
        payload["daily"]["rows"][0]["date"] = payload["sessions"][-2]["day"]
    elif change == "current_daily":
        payload["daily"]["rows"][0]["date"] = payload["day"]
    elif change == "future_daily":
        payload["daily"]["rows"][0]["date"] = str(calendar().next_session(payload["day"]).date())
    elif change == "duplicate_daily":
        payload["daily"]["rows"].append(deepcopy(payload["daily"]["rows"][0]))
    elif change == "current_split":
        payload["splits"]["events"][payload["day"]] = 2.
    else:
        payload.pop(change.removeprefix("missing_"))
    if "dividends" in payload and "splits" in payload:
        rehash(payload)
    with pytest.raises(NoiseAreaContextError):
        NoiseAreaContext(payload, as_of=clock["as_of"])


def test_prior_split_relative_moves_and_known_future_events_are_preserved_without_future_adjustment():
    payload, bars, clock = context_payload()
    original = NoiseAreaContext(payload, as_of=clock["as_of"]).row(bars[:6], as_of=clock["as_of"], interval=5)
    future = str(calendar().next_session(payload["day"]).date())
    payload["splits"]["events"] = {payload["sessions"][4]["day"]: 2., future: .5}
    payload["dividends"]["events"] = {future: 999.}
    rehash(payload)
    context = NoiseAreaContext(payload, as_of=clock["as_of"])
    assert context.row(bars[:6], as_of=clock["as_of"], interval=5) == original
    assert context.as_dict()["splits"]["events"] == payload["splits"]["events"]


@pytest.mark.parametrize("change", ["tuple", "nonstring_key", "unknown_field", "bool_schema", "naive_asof",
                                    "raw_hash", "provider", "date_shape"])
def test_strict_json_schema_and_provenance_shape(change):
    payload, _, clock = context_payload()
    if change == "tuple":
        payload["sessions"] = tuple(payload["sessions"])
    elif change == "nonstring_key":
        payload[True] = "not-json-object-key"
    elif change == "unknown_field":
        payload["verified"] = True
    elif change == "bool_schema":
        payload["schema_version"] = True
    elif change == "naive_asof":
        clock["as_of"] = clock["as_of"].replace(tzinfo=None)
    elif change == "raw_hash":
        payload["daily"]["source"]["raw_sha256"] = "not-a-hash"
    elif change == "provider":
        payload["daily"]["source"]["provider"] = ""
    else:
        payload["day"] = "2026-8-03"
    with pytest.raises(NoiseAreaContextError):
        NoiseAreaContext(payload, as_of=clock["as_of"])


@pytest.mark.parametrize("symbol", [None, [], {}, True])
def test_malformed_symbol_has_defined_public_error(symbol):
    payload, _, clock = context_payload()
    payload["symbol"] = symbol
    with pytest.raises(NoiseAreaContextError, match="SCHEMA_INVALID"):
        NoiseAreaContext(payload, as_of=clock["as_of"])


def test_known_current_dividend_uses_receipt_bound_snapshot_and_changes_anchor():
    payload, bars, clock = context_payload()
    payload["daily"]["rows"][0].update(open=105., high=106., low=104., close=105.)
    rehash(payload)
    plain = NoiseAreaContext(payload, as_of=clock["as_of"])
    payload["dividends"]["events"][payload["day"]] = 1.
    rehash(payload)
    ex_date = NoiseAreaContext(payload, as_of=clock["as_of"])
    assert plain.row(bars[:6], as_of=clock["as_of"], interval=5)["upper"] == pytest.approx(105 * 1.02)
    assert ex_date.row(bars[:6], as_of=clock["as_of"], interval=5)["upper"] == pytest.approx(104 * 1.02)
    assert ex_date.sha256 != plain.sha256
