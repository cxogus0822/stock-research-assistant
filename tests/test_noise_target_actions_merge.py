"""Independent target-day evidence contracts using synthetic public raw captures."""
import hashlib
import json
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from email.utils import format_datetime
from uuid import UUID

import pytest

from backend.app import noise_target_actions as actions
from backend.app.domain import timestamp
from backend.app.market import calendar
from tests.test_noise_target_actions import issuer_capture, receipt

DAY = "2026-10-26"
ANCHOR_DAY = "2026-09-22"
YAHOO_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/SOXL?range=2y&interval=1d&"
             "includePrePost=false&events=div%2Csplits")
POLICY = "soxl-current-day-provider-observed-v1"


def opening(day):
    return calendar().session_open(day).to_pydatetime()


def seconds(at):
    return int(at.timestamp())


def wrap(body, url, received):
    raw = json.dumps(body, separators=(",", ":")).encode()
    return raw, receipt(raw, url, received=received, age="0")


def edit(capture, mutate):
    raw, record = capture
    body = json.loads(raw)
    mutate(body)
    raw = json.dumps(body, separators=(",", ":")).encode()
    record = deepcopy(record)
    record.update(raw_sha256=hashlib.sha256(raw).hexdigest(), body_size=len(raw))
    return raw, record


def replace_raw(capture, before, after):
    raw, record = capture
    assert before in raw
    raw = raw.replace(before, after)
    record = deepcopy(record)
    record.update(raw_sha256=hashlib.sha256(raw).hexdigest(), body_size=len(raw))
    return raw, record


def query(day, page=1, *, internal=False):
    base = "https://api.nyse.com/corpax/" if internal else "https://www.nyse.com/api/nyseservice/v1/corpax/"
    return f"{base}?action_date__gte={day}&action_date__lte={day}&page={page}&page_size=20"


def event(index, day, *, symbol="OTHER", kind="Reverse Stock Split"):
    return dict(action_date=day, action_status="Effective before the Open", action_type=kind,
                issue_symbol=symbol, issuer_name="Synthetic issuer",
                updated_at=(opening(day) - timedelta(hours=1)).isoformat(), market_event=str(UUID(int=index)))


def nyse(rows, day, received):
    chunks = [rows[n:n + 20] for n in range(0, len(rows), 20)] or [[]]
    captures = []
    for index, values in enumerate(chunks, 1):
        body = dict(count=len(rows), next=query(day, index + 1, internal=True) if index < len(chunks) else None,
                    previous=query(day, index - 1, internal=True) if index > 1 else None, results=values)
        captures.append(wrap(body, query(day, index), received + timedelta(seconds=index - 1)))
    return captures


def yahoo(day=DAY, *, received=None, target_dividend=None):
    start = opening(day)
    received = received or start + timedelta(minutes=30)
    anchor_at = opening(ANCHOR_DAY)
    previous_anchor = opening("2026-06-23")
    dividends = {str(seconds(previous_anchor)): dict(amount=0.068, date=seconds(previous_anchor)),
                 str(seconds(anchor_at)): dict(amount=0.093, date=seconds(anchor_at))}
    if target_dividend is not None:
        dividends[str(seconds(start))] = dict(amount=target_dividend, date=seconds(start))
    days = sorted({seconds(previous_anchor), seconds(anchor_at), seconds(start)})
    body = {"chart": {"error": None, "result": [{
        "meta": dict(currency="USD", symbol="SOXL", exchangeName="PCX", fullExchangeName="NYSEArca",
                     instrumentType="ETF", exchangeTimezoneName="America/New_York",
                     regularMarketTime=seconds(received - timedelta(seconds=1)), dataGranularity="1d", range="2y",
                     currentTradingPeriod={"regular": {"start": seconds(start),
                         "end": seconds(calendar().session_close(day).to_pydatetime())}}),
        "timestamp": days,
        "events": {"dividends": dividends},
        "indicators": {"quote": [dict(open=[100] * len(days), high=[101] * len(days),
                                       low=[99] * len(days), close=[100] * len(days), volume=[1000] * len(days))],
                       "adjclose": [{"adjclose": [99] * len(days)}]},
    }]}}
    return wrap(body, YAHOO_URL, received)


def case(day=DAY, *, target_dividend=None):
    received = opening(day) + timedelta(minutes=30)
    return dict(day=day, as_of=received + timedelta(seconds=1),
                nyse_pages=nyse([], day, received), yahoo_capture=yahoo(day, received=received, target_dividend=target_dividend),
                issuer_capture=issuer_capture(received=received))


def parse_yahoo(capture, *, day=DAY, as_of=None):
    as_of = as_of or timestamp(capture[1]["received_at"]) + timedelta(seconds=1)
    return actions.parse_yahoo_target_actions(*capture, symbol="SOXL", day=day, as_of=as_of)


def derive(values, **changes):
    return actions.derive_target_actions(**{**values, **changes})


def assert_blocked(report):
    assert report["usable_for_paper_context"] is False
    assert report["cash"]["amount_usd"] is None
    assert report["dividends"] is None
    assert report["splits"] is None


def test_complete_fresh_absence_is_explicitly_bounded_provider_observation():
    values = case()
    original = deepcopy(values)
    result = derive(values)
    assert result["usable_for_paper_context"] is True
    assert result["cash"] == {"status": "none_observed", "amount_usd": "0"}
    assert result["split"]["status"] == "none_observed"
    assert result["dividends"] == {} and result["splits"] == {}
    assert result["evidence_basis"] == "provider_observed_target_day"
    assert result["paper_only"] is True
    assert result["all_actions_complete"] is False
    assert result["future_revisions_possible"] is True
    assert result["model_provenance"]["policy"] == POLICY
    assert values == original
    assert timestamp(result["valid_until"]) == timestamp(values["yahoo_capture"][1]["received_at"]) + timedelta(seconds=899)


@pytest.mark.parametrize("kind", ["missing", "empty", "empty_dividends", "only_historical_splits"])
def test_healthy_price_snapshot_without_positive_event_anchor_never_implies_zero(kind):
    values = case()
    def mutate(body):
        result = body["chart"]["result"][0]
        if kind == "missing":
            result.pop("events")
        elif kind == "empty":
            result["events"] = {}
        elif kind == "empty_dividends":
            result["events"] = {"dividends": {}}
        else:
            at = seconds(opening("2026-07-15"))
            result["events"] = {"splits": {str(at): dict(date=at, numerator=2, denominator=1, splitRatio="2:1")}}
    values["yahoo_capture"] = edit(values["yahoo_capture"], mutate)
    assert parse_yahoo(values["yahoo_capture"])["current_observation_usable"] is False
    assert_blocked(derive(values))


@pytest.mark.parametrize("kind", ["before_maturity", "previous_market", "previous_daily", "market_stale", "receipt_stale",
                                   "http_stale", "missing_date", "future_target_day"])
def test_current_observation_requires_current_session_mature_fresh_evidence(kind):
    values = case()
    if kind == "before_maturity":
        at = opening(DAY) + timedelta(minutes=14, seconds=59)
        values["yahoo_capture"] = yahoo(received=at)
        values["nyse_pages"] = nyse([], DAY, at)
        values["issuer_capture"] = issuer_capture(received=at)
        values["as_of"] = at
    elif kind == "previous_market":
        values["yahoo_capture"] = edit(values["yahoo_capture"], lambda body: body["chart"]["result"][0]["meta"].update(
            regularMarketTime=seconds(calendar().session_close("2026-10-23").to_pydatetime())))
    elif kind == "previous_daily":
        values["yahoo_capture"] = edit(values["yahoo_capture"], lambda body: body["chart"]["result"][0]["timestamp"].__setitem__(
            -1, seconds(opening("2026-10-23"))))
    elif kind == "market_stale":
        values["yahoo_capture"] = edit(values["yahoo_capture"], lambda body: body["chart"]["result"][0]["meta"].update(
            regularMarketTime=seconds(values["as_of"] - timedelta(seconds=901))))
    elif kind == "receipt_stale":
        values["as_of"] += timedelta(seconds=901)
    elif kind == "http_stale":
        values["yahoo_capture"][1]["age"] = "901"
    elif kind == "missing_date":
        values["yahoo_capture"][1]["date"] = None
    elif kind == "future_target_day":
        values["day"] = "2026-10-27"
        values["nyse_pages"] = nyse([], values["day"], timestamp(values["yahoo_capture"][1]["received_at"]))
    assert_blocked(derive(values))


@pytest.mark.parametrize("kind", ["market_future", "timestamp_future", "event_key_mismatch",
                                   "bool_market", "bool_timestamp", "descending", "duplicate_stamp",
                                   "negative_amount", "bool_amount", "nonfinite", "duplicate_json",
                                   "wrong_symbol", "wrong_currency", "wrong_exchange", "wrong_timezone",
                                   "wrong_interval", "wrong_range", "wrong_request_events", "chart_error"])
def test_malformed_yahoo_data_or_identity_fails_instead_of_creating_evidence(kind):
    capture = yahoo()
    def mutate(body):
        chart = body["chart"]
        result = chart["result"][0]
        meta, stamps, events = result["meta"], result["timestamp"], result["events"]["dividends"]
        last = str(seconds(opening(ANCHOR_DAY)))
        if kind == "market_future":
            meta["regularMarketTime"] += 3600
        elif kind == "timestamp_future":
            stamps.append(seconds(opening("2026-10-27")))
        elif kind == "event_key_mismatch":
            events[last]["date"] += 1
        elif kind == "bool_market":
            meta["regularMarketTime"] = True
        elif kind == "bool_timestamp":
            stamps[0] = True
        elif kind == "descending":
            stamps.reverse()
        elif kind == "duplicate_stamp":
            stamps.append(stamps[-1])
        elif kind == "negative_amount":
            events[last]["amount"] = -0.1
        elif kind == "bool_amount":
            events[last]["amount"] = True
        elif kind in {"wrong_symbol", "wrong_currency", "wrong_exchange", "wrong_timezone", "wrong_interval", "wrong_range"}:
            key, value = {"wrong_symbol": ("symbol", "SOXS"), "wrong_currency": ("currency", "KRW"),
                          "wrong_exchange": ("exchangeName", "NMS"), "wrong_timezone": ("exchangeTimezoneName", "Asia/Seoul"),
                          "wrong_interval": ("dataGranularity", "1m"), "wrong_range": ("range", "1mo")}[kind]
            meta[key] = value
        elif kind == "chart_error":
            chart["error"] = {"description": "unsupported"}
    capture = edit(capture, mutate)
    if kind == "nonfinite":
        capture = replace_raw(capture, b'"amount":0.093', b'"amount":NaN')
    elif kind == "duplicate_json":
        capture = replace_raw(capture, b'"currency":"USD"', b'"currency":"USD","currency":"USD"')
    elif kind == "wrong_request_events":
        source = YAHOO_URL.replace("events=div%2Csplits", "events=history")
        capture[1].update(request_url=source, response_url=source, request_sha256=hashlib.sha256(source.encode()).hexdigest())
    with pytest.raises(ValueError):
        parse_yahoo(capture)


@pytest.mark.parametrize("amount,accepted", [("0.0934", True), ("0.0924", True),
                                            ("0.0934000000000000000001", False), ("0.0923999999999999999999", False),
                                            ("0.0934000000000000000000000000000000001", False)])
def test_anchor_comparison_preserves_decimal_precision_at_policy_boundary(amount, accepted):
    values = case()
    values["yahoo_capture"] = replace_raw(values["yahoo_capture"], b'"amount":0.093', b'"amount":' + amount.encode())
    parsed = parse_yahoo(values["yahoo_capture"])
    assert parsed["dividend_events"][ANCHOR_DAY] == amount
    result = derive(values)
    assert result["usable_for_paper_context"] is accepted
    if not accepted:
        assert_blocked(result)


@pytest.mark.parametrize("kind", ["missing_latest", "newer_provider_event", "issuer_missing_target"])
def test_older_or_missing_anchor_cannot_overwrite_latest_provider_event(kind):
    values = case()
    if kind == "missing_latest":
        values["yahoo_capture"] = edit(values["yahoo_capture"], lambda body: body["chart"]["result"][0]["events"]["dividends"].pop(
            str(seconds(opening(ANCHOR_DAY)))))
    elif kind == "newer_provider_event":
        at = seconds(opening("2026-10-23"))
        values["yahoo_capture"] = edit(values["yahoo_capture"], lambda body: body["chart"]["result"][0]["events"]["dividends"].update(
            {str(at): dict(date=at, amount=0.1)}))
    else:
        values["issuer_capture"] = issuer_capture([], received=timestamp(values["issuer_capture"][1]["received_at"]))
    assert_blocked(derive(values))


def test_stale_historical_issuer_anchor_is_usable_without_claiming_fresh_current_income():
    values = case()
    values["issuer_capture"][1]["age"] = "339710"
    assert derive(values)["usable_for_paper_context"] is True


@pytest.mark.parametrize("kind", ["target_split", "capital_gain", "unknown_event", "nyse_split", "nyse_other", "nyse_undated"])
def test_any_unsupported_current_basis_change_or_cash_type_blocks_context(kind):
    values = case()
    at = seconds(opening(DAY))
    if kind in {"target_split", "capital_gain", "unknown_event"}:
        category = {"target_split": "splits", "capital_gain": "capitalGains", "unknown_event": "specialCash"}[kind]
        item = dict(date=at, numerator=2, denominator=1, splitRatio="2:1") if kind == "target_split" else dict(date=at, amount=0.1)
        values["yahoo_capture"] = edit(values["yahoo_capture"], lambda body: body["chart"]["result"][0]["events"].update(
            {category: {str(at): item}}))
        if kind == "unknown_event":
            with pytest.raises(ValueError):
                derive(values)
            return
    else:
        item = event(1, DAY, symbol="SOXL", kind="Change Symbol" if kind == "nyse_other" else "Reverse Stock Split")
        if kind == "nyse_undated":
            item.update(action_date=None, action_status=None)
        values["nyse_pages"] = nyse([item], DAY, timestamp(values["yahoo_capture"][1]["received_at"]))
    assert_blocked(derive(values))


def test_historical_split_does_not_change_current_day_nominal_share_basis():
    values = case()
    at = seconds(opening("2026-07-15"))
    values["yahoo_capture"] = edit(values["yahoo_capture"], lambda body: body["chart"]["result"][0]["events"].update(
        {"splits": {str(at): dict(date=at, numerator=2, denominator=1, splitRatio="2:1")}}))
    result = derive(values)
    assert result["usable_for_paper_context"] is True
    assert result["splits"] == {}


def test_current_cash_uses_exact_fresh_issuer_amount_not_rounded_provider_amount():
    values = case(ANCHOR_DAY, target_dividend=0.093)
    result = derive(values)
    assert result["usable_for_paper_context"] is True
    assert result["cash"] == {"status": "event_observed", "amount_usd": "0.09290"}
    assert result["dividends"] == {ANCHOR_DAY: "0.09290"}
    assert Decimal(result["cash"]["amount_usd"]) != Decimal("0.093")


@pytest.mark.parametrize("kind", ["cash_conflict", "stale_issuer", "yahoo_missing_current", "unknown_capital_gain"])
def test_positive_cash_requires_consistent_fresh_exact_issuer_evidence(kind):
    values = case(ANCHOR_DAY, target_dividend=0.1 if kind == "cash_conflict" else 0.093)
    if kind == "stale_issuer":
        values["issuer_capture"][1]["age"] = "901"
    elif kind == "yahoo_missing_current":
        values["yahoo_capture"] = edit(values["yahoo_capture"], lambda body: body["chart"]["result"][0]["events"]["dividends"].pop(
            str(seconds(opening(ANCHOR_DAY)))))
    elif kind == "unknown_capital_gain":
        at = seconds(opening(ANCHOR_DAY))
        values["yahoo_capture"] = edit(values["yahoo_capture"], lambda body: body["chart"]["result"][0]["events"].update(
            {"capitalGains": {str(at): dict(date=at, amount=0.01)}}))
    assert_blocked(derive(values))


def test_later_merge_cutoff_recomputes_expiry_without_extending_old_evidence():
    values = case()
    nyse_report = actions.parse_nyse_target_day(values["nyse_pages"], symbol="SOXL", day=DAY, as_of=values["as_of"])
    yahoo_report = parse_yahoo(values["yahoo_capture"])
    issuer_report = actions.parse_direxion_income_table(*values["issuer_capture"], symbol="SOXL", day=DAY, as_of=values["as_of"])
    original = actions.merge_target_actions(nyse_report, yahoo_report, issuer_report, day=DAY, as_of=values["as_of"])
    cutoff = timestamp(original["valid_until"]) + timedelta(microseconds=1)
    assert_blocked(actions.merge_target_actions(nyse_report, yahoo_report, issuer_report, day=DAY, as_of=cutoff))
    assert derive(values)["valid_until"] == original["valid_until"]


def test_mutating_preserved_inputs_changes_future_derivation_without_rewriting_old_report():
    values = case()
    original = derive(values)
    values["nyse_pages"] = nyse([event(1, DAY, symbol="SOXL")], DAY, timestamp(values["yahoo_capture"][1]["received_at"]))
    assert_blocked(derive(values))
    assert original["cash"]["status"] == "none_observed"
    assert original["usable_for_paper_context"] is True


def test_modified_receipt_cannot_reuse_previous_integrity_result():
    values = case()
    assert derive(values)["usable_for_paper_context"] is True
    values["yahoo_capture"][1]["raw_sha256"] = "0" * 64
    with pytest.raises(ValueError):
        derive(values)


@pytest.mark.parametrize("kind", ["missing_recheck", "changed_recheck", "typed_recheck", "early_recheck", "collection_too_long"])
def test_nontransactional_nyse_pagination_requires_bounded_stable_final_recheck(kind):
    values = case()
    received = timestamp(values["yahoo_capture"][1]["received_at"])
    values["nyse_pages"] = nyse([event(index, DAY) for index in range(1, 22)], DAY, received - timedelta(seconds=10))
    raw, record = deepcopy(values["nyse_pages"][0])
    record.update(received_at=received.isoformat(), date=format_datetime(received, usegmt=True))
    values["nyse_recheck"] = (raw, record)
    if kind == "missing_recheck":
        values.pop("nyse_recheck")
    elif kind == "changed_recheck":
        values["nyse_recheck"] = edit(values["nyse_recheck"], lambda body: body["results"][0].update(action_type="Change Symbol"))
    elif kind == "typed_recheck":
        values["nyse_recheck"] = edit(values["nyse_recheck"], lambda body: body.update(count=float(body["count"])))
    elif kind == "early_recheck":
        early = received - timedelta(seconds=30)
        record.update(received_at=early.isoformat(), date=format_datetime(early, usegmt=True))
    elif kind == "collection_too_long":
        earlier = received - timedelta(seconds=61)
        values["nyse_pages"][0][1].update(received_at=earlier.isoformat(), date=format_datetime(earlier, usegmt=True))
    with pytest.raises(ValueError):
        derive(values)


def test_complete_stable_multi_page_nyse_chain_rechecks_before_usable_observation():
    values = case()
    received = timestamp(values["yahoo_capture"][1]["received_at"])
    values["nyse_pages"] = nyse([event(index, DAY) for index in range(1, 22)], DAY, received - timedelta(seconds=10))
    raw, record = deepcopy(values["nyse_pages"][0])
    record.update(received_at=received.isoformat(), date=format_datetime(received, usegmt=True))
    assert derive(values, nyse_recheck=(raw, record))["usable_for_paper_context"] is True


def test_us_session_day_remains_authoritative_when_korea_calendar_has_advanced():
    values = case()
    received = calendar().session_close(DAY).to_pydatetime() - timedelta(minutes=1)
    values.update(as_of=received + timedelta(seconds=1), nyse_pages=nyse([], DAY, received),
                  yahoo_capture=yahoo(received=received), issuer_capture=issuer_capture(received=received))
    assert derive(values)["usable_for_paper_context"] is True
    values.update(day="2026-10-27", nyse_pages=nyse([], "2026-10-27", received))
    assert_blocked(derive(values))


@pytest.mark.parametrize("change", [{"symbol": "TQQQ"}, {"symbol": "SOXS"}, {"symbol": True},
                                    {"policy": "unreviewed-policy"}, {"as_of": "2026-10-26T14:00:01"}])
def test_public_integrity_boundary_rejects_unsupported_identity_policy_or_naive_cutoff(change):
    with pytest.raises(ValueError):
        derive(case(), **change)


def test_current_unit_split_does_not_invent_a_nonunit_share_basis_change():
    values = case()
    at = seconds(opening(DAY))
    values["yahoo_capture"] = edit(values["yahoo_capture"], lambda body: body["chart"]["result"][0]["events"].update(
        {"splits": {str(at): dict(date=at, numerator=1, denominator=1, splitRatio="1:1")}}))
    assert derive(values)["usable_for_paper_context"] is True


def test_quote_array_values_are_never_promoted_to_unadjusted_price_evidence():
    values = case()
    values["yahoo_capture"] = edit(values["yahoo_capture"], lambda body: body["chart"]["result"][0].update(
        indicators={"quote": [{"open": [999999] * 3, "high": [999999] * 3, "low": [999999] * 3,
                               "close": [999999] * 3, "volume": [1000] * 3}], "adjclose": [{"adjclose": [1, 1, 1]}]}))
    result = derive(values)
    assert result["usable_for_paper_context"] is True
    assert result["cash"]["amount_usd"] == "0"
    assert "prices" not in result and "bars" not in result



def test_preannounced_future_effective_event_is_retained_without_affecting_today_anchor_or_cash():
    values = case()
    at = seconds(opening("2026-10-27"))
    values["yahoo_capture"] = edit(values["yahoo_capture"], lambda body: body["chart"]["result"][0]["events"]["dividends"].update(
        {str(at): dict(date=at, amount=0.2)}))
    parsed = parse_yahoo(values["yahoo_capture"])
    assert parsed["dividend_events"]["2026-10-27"] == "0.2"
    assert parsed["target_dividends"] == {}
    result = derive(values)
    assert result["usable_for_paper_context"] is True
    assert result["cash"]["amount_usd"] == "0"
    assert result["anchor_comparison"]["ex_date"] == ANCHOR_DAY


@pytest.mark.parametrize("kind", ["null_close", "zero_volume", "fractional_volume", "inverted_range", "negative_close"])
def test_last_daily_row_requires_actual_valid_current_quote_observation(kind):
    values = case()
    def mutate(body):
        quote = body["chart"]["result"][0]["indicators"]["quote"][0]
        if kind == "null_close":
            quote["close"][-1] = None
        elif kind == "zero_volume":
            quote["volume"][-1] = 0
        elif kind == "fractional_volume":
            quote["volume"][-1] = 1.1
        elif kind == "inverted_range":
            quote["high"][-1] = 98
        elif kind == "negative_close":
            quote["close"][-1] = -1
    values["yahoo_capture"] = edit(values["yahoo_capture"], mutate)
    parsed = parse_yahoo(values["yahoo_capture"])
    assert parsed["current_quote_observed"] is False
    assert parsed["target_day_covered"] is False
    assert parsed["current_observation_usable"] is False
    assert_blocked(derive(values))


def test_derived_report_cannot_substitute_for_original_raw_capture():
    values = case()
    parsed = parse_yahoo(values["yahoo_capture"])
    parsed.update(current_observation_usable=True, target_dividends={})
    with pytest.raises(ValueError):
        derive(values, yahoo_capture=parsed)


def test_derived_receipt_copy_cannot_mutate_preserved_raw_inputs():
    values = case()
    before = deepcopy(values)
    result = derive(values)
    result["sources"]["yahoo"]["receipts"][0]["raw_sha256"] = "0" * 64
    assert values == before
    assert derive(values)["usable_for_paper_context"] is True


def test_evidence_digest_binds_exact_preserved_raw_even_when_cash_interpretation_matches():
    values = case()
    original = derive(values)
    body = {key: value for key, value in original.items() if key != "evidence_sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()
    assert hashlib.sha256(canonical).hexdigest() == original["evidence_sha256"]
    values["yahoo_capture"] = edit(values["yahoo_capture"], lambda payload: payload["chart"]["result"][0]["indicators"]["quote"][0]["close"].__setitem__(-1, 100.5))
    changed = derive(values)
    assert changed["cash"] == original["cash"]
    assert changed["evidence_sha256"] != original["evidence_sha256"]
    assert changed["sources"]["yahoo"]["normalized_report_sha256"] != original["sources"]["yahoo"]["normalized_report_sha256"]


@pytest.mark.parametrize("literal", ["1e-1000000000", "1." + "1" * 129])
@pytest.mark.parametrize("field", ["metadata", "quote"])
def test_extreme_decimal_literal_is_rejected_while_decoding_before_any_semantic_use(literal, field):
    capture = yahoo()
    if field == "metadata":
        capture = replace_raw(capture, b'"currency":"USD"', b'"unusedNumericMetadata":' + literal.encode() + b',"currency":"USD"')
    else:
        capture = replace_raw(capture, b'"close":[100,100,100]', b'"close":[100,100,' + literal.encode() + b']')
    with pytest.raises(ValueError):
        parse_yahoo(capture)
