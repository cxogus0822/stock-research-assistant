"""Synthetic target-day action observations; no network or provider credentials."""
import hashlib
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from uuid import UUID

import pytest

from backend.app import noise_target_actions as actions
from backend.app.market import calendar

DAY = "2026-09-22"
UTC = timezone.utc
NYSE = "https://www.nyse.com/api/nyseservice/v1/corpax/"
INTERNAL = "https://api.nyse.com/corpax/"
ISSUER = "https://flo.uri.sh/visualisation/30318166/embed"
SOXL = ["SOXL", "25459W458", "Direxion Daily Semiconductor Bull 3X ETF", "0.09290"]


def url(number=1, *, day=DAY, base=NYSE):
    return f"{base}?action_date__gte={day}&action_date__lte={day}&page={number}&page_size=20"


def receipt(raw, source, *, received=None, content_type="application/json", age=None):
    received = received or calendar().session_close(DAY).to_pydatetime() + timedelta(minutes=1)
    return dict(request_url=source, response_url=source,
                request_sha256=hashlib.sha256(source.encode()).hexdigest(), status=200,
                received_at=received.isoformat(), raw_sha256=hashlib.sha256(raw).hexdigest(),
                body_size=len(raw), content_type=content_type,
                date=format_datetime(received.astimezone(UTC), usegmt=True), age=age)


def row(index=1, *, symbol="OTHER", day=DAY, **changes):
    return dict(action_date=day, action_status="Effective before the Open", action_type="Reverse Stock Split",
                issue_symbol=symbol, issuer_name="Synthetic issuer for offline tests",
                updated_at=f"{DAY}T12:00:00+00:00", market_event=str(UUID(int=index)), **changes)


def nyse_pages(rows=None, *, received=None):
    rows = [row()] if rows is None else rows
    count = len(rows)
    chunks = [rows[index:index + 20] for index in range(0, count, 20)] or [[]]
    result = []
    for index, chunk in enumerate(chunks, 1):
        value = dict(count=count, next=url(index + 1, base=INTERNAL) if index < len(chunks) else None,
                     previous=url(index - 1, base=INTERNAL) if index > 1 else None, results=chunk)
        raw = json.dumps(value, separators=(",", ":")).encode()
        result.append((raw, receipt(raw, url(index), received=received)))
    return result


def mutate_page(pages, index, update):
    raw, record = pages[index]
    body = json.loads(raw)
    update(body)
    raw = json.dumps(body, separators=(",", ":")).encode()
    record.update(raw_sha256=hashlib.sha256(raw).hexdigest(), body_size=len(raw))
    pages[index] = raw, record


def parse(pages, *, as_of=None, symbol="SOXL", day=DAY):
    as_of = as_of or datetime.fromisoformat(pages[-1][1]["received_at"]) + timedelta(seconds=1)
    return actions.parse_nyse_target_day(pages, symbol=symbol, day=day, as_of=as_of)


def issuer_capture(rows=None, *, title="Sep 22, 2026 Income Distribution", received=None):
    rows = [SOXL.copy()] if rows is None else rows
    names = {"rows": {"columns": ["Ticker", "CUSIP", "Fund_Name", "Rate_Per_Share"]}}
    data = {"rows": [{"columns": value} for value in rows]}
    raw = ("<html><head><title>" + title + "</title></head><script>\n"
           "var _Flourish_data_column_names = " + json.dumps(names) + ",\n"
           '_Flourish_data_timestamps = {"rows":{"last_updated":new Date(1790025916964)}},\n'
           "_Flourish_data = " + json.dumps(data) + ",\n"
           "_Flourish_visualisation_id = 30318166,\n"
           "_Flourish_visualisation_version_number = 22;\n"
           "window.template.metadata = " + json.dumps({"visualization_title": title}) + ";\n"
           "</script></html>").encode()
    return raw, receipt(raw, ISSUER, received=received, content_type="text/html; charset=utf-8")


def parse_income(capture, *, day=DAY, as_of=None, symbol="SOXL"):
    raw, record = capture
    as_of = as_of or datetime.fromisoformat(record["received_at"]) + timedelta(seconds=1)
    return actions.parse_direxion_income_table(raw, record, symbol=symbol, day=day, as_of=as_of)


def replace_income(capture, before, after):
    raw, record = capture
    assert before in raw
    raw = raw.replace(before, after)
    record.update(raw_sha256=hashlib.sha256(raw).hexdigest(), body_size=len(raw))
    return raw, record


def test_complete_two_page_chain_observes_only_exact_target_and_copies_inputs():
    rows = [row(index) for index in range(1, 22)]
    rows[-1]["issue_symbol"] = "SOXL"
    pages = nyse_pages(rows)
    original = deepcopy(pages)
    result = parse(pages)
    assert result["observation"] == "event_observed"
    assert result["split_observation"] == "split_observed"
    assert len(result["target_events"]) == 1
    assert result["target_events"][0]["issue_symbol"] == "SOXL"
    assert result["mature_after_open"] is True
    assert result["fresh"] is True
    assert result["current_observation_usable"] is True
    assert result["runtime_eligible"] is False
    assert pages == original
    result["target_events"][0]["issue_symbol"] = "CHANGED"
    assert pages == original


@pytest.mark.parametrize("rows", [[], [row(symbol="SOXS")], [row(symbol="XSOXL")]])
def test_empty_or_other_symbol_results_are_only_negative_observations(rows):
    result = parse(nyse_pages(rows))
    assert result["observation"] == "none_observed"
    assert result["split_observation"] == "none_observed"
    assert result["target_events"] == []
    assert result["runtime_eligible"] is False


def test_unrelated_undated_rows_do_not_invent_target_actions():
    value = row(day=None)
    value["action_status"] = None
    result = parse(nyse_pages([value]))
    assert result["observation"] == "none_observed"
    assert result["current_observation_usable"] is True


def test_undated_target_blocks_using_negative_current_day_observation():
    value = row(symbol="SOXL", day=None)
    value["action_status"] = None
    result = parse(nyse_pages([value]))
    assert result["observation"] == "undated_event_observed"
    assert result["current_observation_usable"] is False
    assert len(result["target_events"]) == 1
    assert result["runtime_eligible"] is False


@pytest.mark.parametrize("kind", ["preopen", "stale_receipt", "stale_http_age"])
def test_unmatured_or_stale_observation_remains_readable_but_unusable(kind):
    opening = calendar().session_open(DAY).to_pydatetime()
    received = opening - timedelta(minutes=1) if kind == "preopen" else opening + timedelta(minutes=30)
    pages = nyse_pages(received=received)
    as_of = received + timedelta(seconds=901 if kind == "stale_receipt" else 1)
    if kind == "stale_http_age":
        pages[0][1]["age"] = "901"
    result = parse(pages, as_of=as_of)
    assert result["current_observation_usable"] is False
    assert result["mature_after_open"] is (kind != "preopen")
    assert result["fresh"] is (kind == "preopen")
    assert result["runtime_eligible"] is False


@pytest.mark.parametrize("kind", ["missing_page", "count_drift", "wrong_next", "wrong_previous",
                                   "short_nonfinal", "duplicate_event", "wrong_row_day",
                                   "row_extra", "future_update", "invalid_uuid", "count_bool"])
def test_malformed_or_incomplete_nyse_chains_cannot_claim_no_action(kind):
    pages = nyse_pages([row(index) for index in range(1, 22)])
    if kind == "missing_page":
        pages.pop()
    elif kind == "count_drift":
        def drift(body):
            body.update(count=22)
            body["results"].append(row(22))
        mutate_page(pages, 1, drift)
    elif kind == "wrong_next":
        mutate_page(pages, 0, lambda body: body.update(next=url(2, day="2026-09-23", base=INTERNAL)))
    elif kind == "wrong_previous":
        mutate_page(pages, 1, lambda body: body.update(previous="https://untrusted.invalid/corpax/"))
    elif kind == "short_nonfinal":
        mutate_page(pages, 0, lambda body: body["results"].pop())
    elif kind == "duplicate_event":
        mutate_page(pages, 1, lambda body: body["results"][0].update(market_event=str(UUID(int=1))))
    elif kind == "wrong_row_day":
        mutate_page(pages, 0, lambda body: body["results"][0].update(action_date="2026-09-23"))
    elif kind == "row_extra":
        mutate_page(pages, 0, lambda body: body["results"][0].update(unexpected=True))
    elif kind == "future_update":
        mutate_page(pages, 0, lambda body: body["results"][0].update(updated_at="2030-01-01T00:00:00+00:00"))
    elif kind == "invalid_uuid":
        mutate_page(pages, 0, lambda body: body["results"][0].update(market_event="not-a-uuid"))
    elif kind == "count_bool":
        mutate_page(pages, 0, lambda body: body.update(count=True))
    with pytest.raises(ValueError):
        parse(pages)


@pytest.mark.parametrize("field,value", [("status", 200.0), ("status", 503), ("body_size", True),
                                        ("raw_sha256", "0" * 64), ("request_sha256", "0" * 64),
                                        ("response_url", "https://evil.invalid/"),
                                        ("received_at", "2030-01-01T00:00:00+00:00"),
                                        ("received_at", "2026-09-22T20:01:00"),
                                        ("content_type", "text/html"), ("age", "NaN"),
                                        ("age", "-1"), ("age", True)])
def test_malformed_nyse_receipts_are_rejected(field, value):
    pages = nyse_pages()
    original_as_of = datetime.fromisoformat(pages[0][1]["received_at"]) + timedelta(seconds=1)
    pages[0][1][field] = value
    with pytest.raises(ValueError):
        parse(pages, as_of=original_as_of)


@pytest.mark.parametrize("kind", ["extra_receipt", "missing_receipt", "duplicate_json", "nan_json", "utf16", "future_http_date"])
def test_receipt_and_json_shape_are_literal_and_bounded(kind):
    pages = nyse_pages()
    raw, record = pages[0]
    if kind == "extra_receipt":
        record["authorization"] = "synthetic-not-a-real-secret"
    elif kind == "missing_receipt":
        record.pop("request_sha256")
    elif kind == "future_http_date":
        record["date"] = "Tue, 01 Jan 2030 00:00:00 GMT"
    else:
        if kind == "duplicate_json":
            raw = b'{"count":0,"count":0,"next":null,"previous":null,"results":[]}'
        elif kind == "nan_json":
            raw = b'{"count":NaN,"next":null,"previous":null,"results":[]}'
        else:
            raw = raw.decode().encode("utf-16")
        record.update(raw_sha256=hashlib.sha256(raw).hexdigest(), body_size=len(raw))
        pages[0] = raw, record
    with pytest.raises(ValueError):
        parse(pages)


@pytest.mark.parametrize("symbol", ["TQQQ", "SOXS", "soxl", "SOXL "])
def test_only_explicit_supported_target_identity_is_accepted(symbol):
    with pytest.raises(ValueError):
        parse(nyse_pages(), symbol=symbol)
    with pytest.raises(ValueError):
        parse_income(issuer_capture(), symbol=symbol)


def test_income_distribution_is_exact_positive_event_for_matching_ex_date():
    capture = issuer_capture()
    original = deepcopy(capture)
    result = parse_income(capture)
    assert result["ex_date"] == DAY
    assert result["amount"] == "0.09290"
    assert result["target_day_match"] is True
    assert result["cash_status"] == "event_observed"
    assert result["runtime_eligible"] is False
    assert capture == original


@pytest.mark.parametrize("rows,day", [([], DAY), ([SOXL.copy()], "2026-10-26"),
                                      ([["SOXS", "25461H291", "Direxion Daily Semiconductor Bear 3X ETF", "0.43641"]], DAY)])
def test_missing_or_other_date_income_never_implies_zero_cash(rows, day):
    result = parse_income(issuer_capture(rows), day=day)
    assert result["cash_status"] == "unknown"
    assert result["runtime_eligible"] is False
    if not rows or rows[0][0] != "SOXL":
        assert result["amount"] is None
    else:
        assert result["amount"] == "0.09290"
        assert result["target_day_match"] is False


@pytest.mark.parametrize("kind", ["wrong_cusip", "wrong_fund", "negative", "zero", "nan", "number", "duplicate_target",
                                   "columns", "wrong_id", "duplicate_data", "expression", "future_updated", "invalid_title"])
def test_issuer_table_rejects_ambiguous_identity_or_nonliteral_data(kind):
    values = SOXL.copy()
    if kind == "wrong_cusip":
        values[1] = "25461H291"
    elif kind == "wrong_fund":
        values[2] = "Direxion Daily Semiconductor Bear 3X ETF"
    elif kind == "negative":
        values[3] = "-0.1"
    elif kind == "zero":
        values[3] = "0.00000"
    elif kind == "nan":
        values[3] = "NaN"
    elif kind == "number":
        values[3] = 0.09290
    capture = issuer_capture([values, values.copy()] if kind == "duplicate_target" else [values])
    if kind == "columns":
        capture = replace_income(capture, b'"Rate_Per_Share"', b'"Unknown_Column"')
    elif kind == "wrong_id":
        capture = replace_income(capture, b"_Flourish_visualisation_id = 30318166", b"_Flourish_visualisation_id = 123")
    elif kind == "duplicate_data":
        capture = replace_income(capture, b"</script>", b'_Flourish_data = {"rows": []};</script>')
    elif kind == "expression":
        capture = replace_income(capture, b'_Flourish_data = {"rows":', b'_Flourish_data = execute({"rows":')
    elif kind == "future_updated":
        capture = replace_income(capture, b"new Date(1790025916964)", b"new Date(1990025916964)")
    elif kind == "invalid_title":
        capture = issuer_capture(title="An unrelated income table")
    with pytest.raises(ValueError):
        parse_income(capture)


@pytest.mark.parametrize("kind", ["missing_date", "stale_date", "age_plus_elapsed"])
def test_cache_freshness_uses_origin_date_and_total_elapsed_content_age(kind):
    pages = nyse_pages()
    received = datetime.fromisoformat(pages[0][1]["received_at"])
    if kind == "missing_date":
        pages[0][1]["date"] = None
        as_of = received + timedelta(seconds=1)
    elif kind == "stale_date":
        pages[0][1]["date"] = format_datetime(received - timedelta(seconds=901), usegmt=True)
        as_of = received + timedelta(seconds=1)
    else:
        pages[0][1]["age"] = "800"
        as_of = received + timedelta(seconds=101)
    result = parse(pages, as_of=as_of)
    assert result["mature_after_open"] is True
    assert result["fresh"] is False
    assert result["current_observation_usable"] is False


def test_exact_freshness_boundary_uses_inclusive_budget_without_double_counting_age():
    pages = nyse_pages()
    received = datetime.fromisoformat(pages[0][1]["received_at"])
    pages[0][1]["age"] = "800"
    pages[0][1]["date"] = format_datetime(received - timedelta(seconds=800), usegmt=True)
    result = parse(pages, as_of=received + timedelta(seconds=100))
    assert result["fresh"] is True
    assert result["current_observation_usable"] is True


@pytest.mark.parametrize("header", ["not a date", "Tue, 22 Sep 2026 20:01:00"])
def test_malformed_or_timezone_missing_http_date_cannot_establish_freshness(header):
    pages = nyse_pages()
    pages[0][1]["date"] = header
    with pytest.raises(ValueError):
        parse(pages)


def test_stale_issuer_table_keeps_known_amount_without_fresh_or_complete_cash_claim():
    capture = issuer_capture()
    capture[1]["age"] = "339710"
    result = parse_income(capture)
    assert result["amount"] == "0.09290"
    assert result["fresh"] is False
    assert result["all_cash_distributions_complete"] is False
    assert result["runtime_eligible"] is False


def test_identifier_suffix_is_not_an_exact_issuer_data_assignment():
    capture = replace_income(issuer_capture(), b"_Flourish_data =", b"ignored_Flourish_data =")
    with pytest.raises(ValueError):
        parse_income(capture)


def test_raw_response_size_bound_is_checked_before_json_or_html_parsing(monkeypatch):
    pages = nyse_pages()
    capture = issuer_capture()
    monkeypatch.setattr(actions, "MAX_BYTES", min(len(pages[0][0]), len(capture[0])) - 1)
    with pytest.raises(ValueError):
        parse(pages)
    with pytest.raises(ValueError):
        parse_income(capture)
