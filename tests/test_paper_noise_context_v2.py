"""Schema 2 action bindings; synthetic supplied evidence, no provider access."""
from copy import deepcopy
from datetime import timedelta, timezone
from decimal import Decimal

import pytest

from backend.app.domain import iso
from backend.app.paper_noise_context import NoiseAreaContext, NoiseAreaContextError, data_hash
from tests.test_paper_noise_context import context_payload, rehash


def v2_payload(*, cash="0", day="2026-08-03", interval=5):
    payload, bars, clock = context_payload(day=day, interval=interval)
    payload["schema_version"] = 2
    payload["action_evidence"] = dict(
        archive_id="a" * 64, policy="soxl-current-day-provider-observed-v1",
        evidence_sha256="b" * 64, evaluated_at=iso(clock["as_of"]),
        valid_until=iso(clock["as_of"] + timedelta(minutes=15)),
        cash_adjustment_usd=cash, split_ratio="1", scope="target_day",
        evidence_basis="provider_observed_target_day", all_actions_complete=False,
    )
    payload["dividends"]["events"] = {} if cash == "0" else {day: float(Decimal(cash))}
    for name in ("dividends", "splits"):
        payload[name]["source"].update(
            provider="NYSE-Yahoo-Direxion", dataset="provider-observed-target-day-v1",
            raw_sha256=payload["action_evidence"]["archive_id"],
            received_at=iso(clock["opening"] + timedelta(minutes=15)),
        )
    rehash(payload)
    return payload, bars, clock


@pytest.mark.parametrize("schema,symbol", [(1, "SOXL"), (1, "TQQQ"), (2, "SOXL")])
def test_schema1_output_and_hash_stay_unchanged_while_schema2_binds_copied_metadata(schema, symbol):
    payload, bars, clock = (context_payload(symbol=symbol) if schema == 1 else v2_payload())
    original = deepcopy(payload)
    context = NoiseAreaContext(payload, as_of=clock["as_of"])
    assert context.schema_version == schema
    assert context.sha256 == data_hash(original)
    assert context.as_dict() == original
    expected = original.get("action_evidence")
    assert context.action_evidence == expected
    first = context.row(bars[:6], as_of=clock["as_of"], interval=5)
    assert first["upper"] == pytest.approx(102)
    payload["sessions"][0]["bars"][0]["close"] = 1
    if schema == 2:
        payload["action_evidence"]["archive_id"] = "c" * 64
        copied = context.action_evidence
        copied["cash_adjustment_usd"] = "99"
    assert context.action_evidence == expected
    assert context.as_dict() == original
    assert context.row(bars[:6], as_of=clock["as_of"], interval=5) == first
    with pytest.raises(AttributeError):
        context.schema_version = 2
    with pytest.raises(AttributeError):
        context.action_evidence = {}


def test_expired_baseline_remains_readable_without_changing_original_context_hash():
    payload, bars, clock = v2_payload()
    current = NoiseAreaContext(payload, as_of=clock["as_of"])
    reopened = NoiseAreaContext(payload, as_of=clock["as_of"] + timedelta(days=3))
    assert reopened.sha256 == current.sha256
    assert reopened.action_evidence == payload["action_evidence"]
    # Construction and row derivation do not claim current entry authorization.
    assert reopened.row(bars[:6], as_of=clock["as_of"] + timedelta(minutes=16), interval=5)
    assert "entry_authorized" not in reopened.action_evidence


def test_decision_cannot_precede_evaluation_even_after_all_source_receipts_arrive():
    payload, bars, clock = v2_payload()
    context = NoiseAreaContext(payload, as_of=clock["as_of"])
    with pytest.raises(NoiseAreaContextError, match="RECEIPT_AFTER_DECISION"):
        context.row(bars[:3], as_of=clock["opening"] + timedelta(minutes=15), interval=5)
    assert context.row(bars[:6], as_of=clock["as_of"], interval=5)


@pytest.mark.parametrize("cash", ["1", "0.0934", "0.10000000000000000000000000000000000001"])
def test_exact_cash_string_is_preserved_with_its_float_map_and_changes_daily_anchor(cash):
    payload, bars, clock = v2_payload(cash=cash)
    payload["daily"]["rows"][0].update(open=105, high=106, low=104, close=105)
    rehash(payload)
    context = NoiseAreaContext(payload, as_of=clock["as_of"])
    assert context.action_evidence["cash_adjustment_usd"] == cash
    assert context.as_dict()["dividends"]["events"] == {payload["day"]: float(Decimal(cash))}
    expected = (105 - float(Decimal(cash))) * 1.02
    assert context.row(bars[:6], as_of=clock["as_of"], interval=5)["upper"] == pytest.approx(expected)


def test_evidence_identity_is_part_of_context_hash_even_when_the_modeled_values_match():
    payload, bars, clock = v2_payload()
    original = NoiseAreaContext(payload, as_of=clock["as_of"])
    payload["action_evidence"]["evidence_sha256"] = "c" * 64
    changed = NoiseAreaContext(payload, as_of=clock["as_of"])
    assert changed.sha256 != original.sha256
    assert changed.row(bars[:6], as_of=clock["as_of"], interval=5) == original.row(
        bars[:6], as_of=clock["as_of"], interval=5)


@pytest.mark.parametrize("field,value", [
    ("archive_id", "A" * 64), ("archive_id", "a" * 63), ("archive_id", []),
    ("evidence_sha256", "x" * 64), ("evidence_sha256", None),
    ("policy", "provider_observed_v1"), ("policy", {}), ("scope", "all_dates"),
    ("evidence_basis", "complete_provider_history"), ("all_actions_complete", True),
    ("all_actions_complete", 0), ("split_ratio", 1), ("split_ratio", "1.0"), ("split_ratio", "2"),
])
def test_action_evidence_requires_exact_policy_scope_types_and_hashes(field, value):
    payload, _, clock = v2_payload()
    payload["action_evidence"][field] = value
    with pytest.raises(NoiseAreaContextError, match="ACTION_EVIDENCE_INVALID"):
        NoiseAreaContext(payload, as_of=clock["as_of"])


@pytest.mark.parametrize("change", ["missing_metadata", "extra_metadata", "missing_field", "unknown_field",
                                    "tqqq", "schema1_with_metadata", "unknown_schema"])
def test_schema2_exact_keys_do_not_extend_legacy_schema1_or_other_symbols(change):
    payload, _, clock = v2_payload()
    if change == "missing_metadata":
        payload.pop("action_evidence")
    elif change == "extra_metadata":
        payload["verified"] = True
    elif change == "missing_field":
        payload["action_evidence"].pop("scope")
    elif change == "unknown_field":
        payload["action_evidence"]["verified"] = True
    elif change == "tqqq":
        payload["symbol"] = "TQQQ"
    elif change == "schema1_with_metadata":
        payload["schema_version"] = 1
    else:
        payload["schema_version"] = 3
    with pytest.raises(NoiseAreaContextError):
        NoiseAreaContext(payload, as_of=clock["as_of"])


@pytest.mark.parametrize("cash", [None, 0, 1.0, True, "-1", "-0", "0.0", "00", "01", ".1",
                                 "+1", "1e-3", "NaN", "Infinity", "1 ", "0." + "0" * 330 + "1",
                                 "9" * 400])
def test_cash_is_an_exact_finite_nonnegative_fixed_decimal_string(cash):
    payload, _, clock = v2_payload()
    payload["action_evidence"]["cash_adjustment_usd"] = cash
    with pytest.raises(NoiseAreaContextError, match="ACTION_CASH_INVALID"):
        NoiseAreaContext(payload, as_of=clock["as_of"])


@pytest.mark.parametrize("field", ["evaluated_at", "valid_until"])
@pytest.mark.parametrize("kind", ["naive", "offset", "z", "date", "not_string"])
def test_action_times_are_aware_canonical_utc_strings(field, kind):
    payload, _, clock = v2_payload()
    at = clock["as_of"]
    value = {"naive": at.replace(tzinfo=None).isoformat(),
             "offset": at.astimezone(timezone(timedelta(hours=9))).isoformat(),
             "z": at.isoformat().replace("+00:00", "Z"), "date": payload["day"], "not_string": 42}[kind]
    payload["action_evidence"][field] = value
    with pytest.raises(NoiseAreaContextError):
        NoiseAreaContext(payload, as_of=clock["as_of"])


@pytest.mark.parametrize("case", ["future_evaluation", "valid_before_evaluation"])
def test_action_evaluation_and_validity_order(case):
    payload, _, clock = v2_payload()
    if case == "future_evaluation":
        payload["action_evidence"]["evaluated_at"] = iso(clock["as_of"] + timedelta(microseconds=1))
    else:
        payload["action_evidence"]["valid_until"] = iso(clock["as_of"] - timedelta(microseconds=1))
    with pytest.raises(NoiseAreaContextError, match="ACTION_TIME_INVALID"):
        NoiseAreaContext(payload, as_of=clock["as_of"])


def test_zero_length_original_validity_is_allowed_but_does_not_extend_on_reopen():
    payload, _, clock = v2_payload()
    payload["action_evidence"]["valid_until"] = payload["action_evidence"]["evaluated_at"]
    context = NoiseAreaContext(payload, as_of=clock["as_of"] + timedelta(seconds=1))
    assert context.action_evidence["valid_until"] == iso(clock["as_of"])


@pytest.mark.parametrize("which", ["dividends", "splits"])
@pytest.mark.parametrize("change", ["provider", "dataset", "raw_hash", "before_maturity", "after_evaluation", "noncanonical"])
def test_both_action_sources_bind_the_same_archive_and_mature_evaluation_window(which, change):
    payload, _, clock = v2_payload()
    source = payload[which]["source"]
    if change == "provider":
        source["provider"] = "NYSE"
    elif change == "dataset":
        source["dataset"] = "test.fixture"
    elif change == "raw_hash":
        source["raw_sha256"] = "c" * 64
    elif change == "before_maturity":
        source["received_at"] = iso(clock["opening"] + timedelta(minutes=15, microseconds=-1))
    elif change == "after_evaluation":
        source["received_at"] = iso(clock["as_of"] + timedelta(microseconds=1))
        clock["as_of"] += timedelta(seconds=1)
    else:
        source["received_at"] = source["received_at"].replace("+00:00", "Z")
    with pytest.raises(NoiseAreaContextError):
        NoiseAreaContext(payload, as_of=clock["as_of"])


@pytest.mark.parametrize("case", ["cash_missing", "cash_different", "zero_day_event", "old_cash", "future_cash",
                                 "old_split", "future_split", "current_split", "bool_split", "bool_cash"])
def test_event_maps_exactly_match_current_day_interpretation(case):
    payload, _, clock = v2_payload(cash="0.0934" if case in {"cash_missing", "cash_different"} else "0")
    previous = payload["sessions"][-1]["day"]
    future = "2026-08-04"
    if case == "cash_missing":
        payload["dividends"]["events"] = {}
    elif case == "cash_different":
        payload["dividends"]["events"][payload["day"]] = 0.093
    elif case == "zero_day_event":
        payload["dividends"]["events"] = {payload["day"]: 0.0}
    elif case in {"old_cash", "future_cash"}:
        payload["dividends"]["events"] = {previous if case == "old_cash" else future: 0.1}
    elif case in {"old_split", "future_split"}:
        payload["splits"]["events"] = {previous if case == "old_split" else future: 1}
    elif case == "current_split":
        payload["splits"]["events"] = {payload["day"]: 2}
    elif case == "bool_split":
        payload["splits"]["events"] = {payload["day"]: True}
    else:
        payload["dividends"]["events"] = {payload["day"]: False}
    rehash(payload)
    with pytest.raises(NoiseAreaContextError):
        NoiseAreaContext(payload, as_of=clock["as_of"])


@pytest.mark.parametrize("split", [{}, {"2026-08-03": 1}])
def test_current_unit_split_and_explicit_empty_split_are_supported(split):
    payload, _, clock = v2_payload()
    payload["splits"]["events"] = split
    rehash(payload)
    assert NoiseAreaContext(payload, as_of=clock["as_of"]).as_dict()["splits"]["events"] == split
