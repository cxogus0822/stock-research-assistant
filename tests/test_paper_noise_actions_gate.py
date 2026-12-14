"""Actual private raw archives drive the gate; no network, broker, or orders."""
from copy import deepcopy
from datetime import timedelta

import pytest

from backend.app import noise_actions_archive as archives
from backend.app import paper_noise_actions_gate as gate_module
from backend.app.domain import iso, timestamp
from backend.app.paper_noise_context import NoiseAreaContext, data_hash
from tests.test_noise_target_actions import issuer_capture
from tests.test_noise_target_actions_merge import (
    ANCHOR_DAY,
    DAY,
    case,
    edit,
    event,
    nyse,
    opening,
    seconds,
    yahoo,
)
from tests.test_paper_noise_context import context_payload, rehash


def scenario(tmp_path, *, day=DAY):
    values = case(day, target_dividend=0.093 if day == ANCHOR_DAY else None)
    base = tmp_path / "actions"
    evidence = archives.publish_actions(base, **values)
    report = evidence.report()
    assert report["usable_for_paper_context"] is True
    payload, _, _ = context_payload(day=day)
    payload["schema_version"] = 2
    payload["action_evidence"] = dict(
        archive_id=evidence.archive_id, policy=report["policy"], evidence_sha256=report["evidence_sha256"],
        evaluated_at=report["as_of"], valid_until=report["valid_until"],
        cash_adjustment_usd=report["cash"]["amount_usd"], split_ratio="1", scope="target_day",
        evidence_basis="provider_observed_target_day", all_actions_complete=False,
    )
    received = max(item["received_at"] for source in report["sources"].values() for item in source["receipts"])
    for name in ("dividends", "splits"):
        payload[name]["events"] = {day: float(amount) for day, amount in report[name].items()}
        payload[name]["source"].update(provider="NYSE-Yahoo-Direxion", dataset="provider-observed-target-day-v1",
                                         raw_sha256=evidence.archive_id, received_at=received)
    rehash(payload)
    return base, NoiseAreaContext(payload, as_of=values["as_of"]), evidence, values


def next_values(values, *, at=None):
    day = values["day"]
    received = at or values["as_of"] + timedelta(minutes=1)
    return dict(day=day, as_of=received + timedelta(seconds=1), nyse_pages=nyse([], day, received),
                yahoo_capture=yahoo(day, received=received, target_dividend=0.093 if day == ANCHOR_DAY else None),
                issuer_capture=issuer_capture(received=received))


def restore(context, base, gate, *, as_of, records=None, checkpoint=None):
    point = checkpoint or gate.checkpoint()
    return gate_module.NoiseActionGate(context, actions_base=base, as_of=as_of,
        records=gate.records() if records is None else records,
        expected_head=point["head"], expected_count=point["count"])


def new_gate(tmp_path, *, day=DAY):
    base, context, evidence, values = scenario(tmp_path, day=day)
    gate = gate_module.NoiseActionGate(context, actions_base=base, as_of=values["as_of"])
    return gate, base, context, evidence, values


def test_initial_raw_binding_expiry_and_expired_restart_preserve_context_and_do_not_authorize(tmp_path):
    gate, base, context, evidence, values = new_gate(tmp_path)
    original_context = context.as_dict()
    assert gate.status(as_of=values["as_of"])["entry_ready"] is True
    expiry = timestamp(evidence.report()["valid_until"])
    assert gate.status(as_of=expiry)["entry_ready"] is True
    assert gate.status(as_of=expiry + timedelta(microseconds=1)) == dict(
        entry_ready=False, reason="ACTION_OBSERVATION_EXPIRED", valid_until=iso(expiry), review_required=False)
    expired = gate_module.NoiseActionGate(context, actions_base=base, as_of=expiry + timedelta(seconds=1))
    assert expired.status(as_of=expiry + timedelta(seconds=1))["entry_ready"] is False
    reopened = restore(context, base, gate, as_of=expiry + timedelta(days=1))
    assert reopened.records() == gate.records()
    assert reopened.status(as_of=expiry + timedelta(days=1))["entry_ready"] is False
    assert context.as_dict() == original_context


def test_failure_cannot_be_cleared_by_replaying_still_fresh_pre_failure_receipts(tmp_path):
    gate, base, context, evidence, values = new_gate(tmp_path)
    at = values["as_of"] + timedelta(seconds=1)
    assert gate.failed(as_of=at)
    assert gate.status(as_of=at)["reason"] == "ACTION_REFRESH_FAILED"
    assert gate.refresh(evidence.archive_id, as_of=at)
    assert gate.status(as_of=at) == dict(entry_ready=False, reason="ACTION_OBSERVATION_BEFORE_FAILURE",
        valid_until=evidence.report()["valid_until"], review_required=False)
    # Updating only the historical issuer receipt does not prove new current observations.
    replay = deepcopy(values)
    replay["issuer_capture"] = issuer_capture(received=at + timedelta(seconds=1))
    replay["as_of"] = at + timedelta(seconds=2)
    archived = archives.publish_actions(base, **replay)
    gate.refresh(archived.archive_id, as_of=replay["as_of"])
    assert gate.status(as_of=replay["as_of"])["reason"] == "ACTION_OBSERVATION_BEFORE_FAILURE"
    current = next_values(values, at=at)
    updated = archives.publish_actions(base, **current)
    gate.refresh(updated.archive_id, as_of=replay["as_of"])
    assert gate.status(as_of=replay["as_of"])["entry_ready"] is True
    assert restore(context, base, gate, as_of=replay["as_of"]).status(as_of=replay["as_of"])["entry_ready"] is True


@pytest.mark.parametrize("blocked", ["expired", "coverage_unknown"])
def test_stale_or_unknown_evidence_blocks_without_sticky_review_and_fresh_equal_values_recover(tmp_path, blocked):
    gate, base, _, _, values = new_gate(tmp_path)
    changed = next_values(values)
    if blocked == "expired":
        changed["as_of"] += timedelta(minutes=16)
    else:
        changed["yahoo_capture"] = edit(changed["yahoo_capture"], lambda body:
            body["chart"]["result"][0]["indicators"]["quote"][0]["volume"].__setitem__(-1, 0))
    record = archives.publish_actions(base, **changed)
    gate.refresh(record.archive_id, as_of=changed["as_of"])
    status = gate.status(as_of=changed["as_of"])
    assert status["entry_ready"] is False and status["review_required"] is False
    fresh = next_values(values, at=changed["as_of"] + timedelta(seconds=1))
    record = archives.publish_actions(base, **fresh)
    gate.refresh(record.archive_id, as_of=fresh["as_of"])
    assert gate.status(as_of=fresh["as_of"])["entry_ready"] is True


@pytest.mark.parametrize("kind,reason", [
    ("split", "CURRENT_SPLIT_UNSUPPORTED"), ("nyse", "NYSE_TARGET_ACTION_OBSERVED"),
    ("capital", "UNSUPPORTED_TARGET_CASH_EVENT"), ("cash_conflict", "TARGET_CASH_EVENT_CONFLICT"),
    ("anchor_conflict", "ISSUER_ANCHOR_AMOUNT_CONFLICT"), ("anchor_missing", "LATEST_ISSUER_ANCHOR_UNRECONCILED"),
])
def test_known_target_action_change_is_sticky_across_fresh_recovery_and_restore(tmp_path, kind, reason):
    day = ANCHOR_DAY if kind == "cash_conflict" else DAY
    gate, base, context, _, values = new_gate(tmp_path, day=day)
    changed = next_values(values)
    at = seconds(opening(day))
    if kind == "nyse":
        changed["nyse_pages"] = nyse([event(1, day, symbol="SOXL")], day, changed["as_of"] - timedelta(seconds=1))
    else:
        def mutate(body):
            events = body["chart"]["result"][0]["events"]
            if kind == "split":
                events["splits"] = {str(at): dict(date=at, numerator=2, denominator=1, splitRatio="2:1")}
            elif kind == "capital":
                events["capitalGains"] = {str(at): dict(date=at, amount=0.01)}
            elif kind == "cash_conflict":
                events["dividends"].pop(str(at))
            elif kind == "anchor_conflict":
                events["dividends"][str(seconds(opening(ANCHOR_DAY)))]["amount"] = 0.1
            else:
                events["dividends"].pop(str(seconds(opening(ANCHOR_DAY))))
        changed["yahoo_capture"] = edit(changed["yahoo_capture"], mutate)
    record = archives.publish_actions(base, **changed)
    assert reason in record.report()["reasons"]
    gate.refresh(record.archive_id, as_of=changed["as_of"])
    assert gate.status(as_of=changed["as_of"])["reason"] == reason
    fresh = next_values(values, at=changed["as_of"] + timedelta(seconds=1))
    record = archives.publish_actions(base, **fresh)
    assert record.report()["usable_for_paper_context"] is True
    gate.refresh(record.archive_id, as_of=fresh["as_of"])
    status = gate.status(as_of=fresh["as_of"])
    assert status["entry_ready"] is False and status["review_required"] is True and status["reason"] == reason
    assert restore(context, base, gate, as_of=fresh["as_of"]).status(as_of=fresh["as_of"]) == status


@pytest.mark.parametrize("amount,review", [("0.092900", False), ("0.09300", True)])
def test_cash_meaning_compares_exact_decimal_value_not_string_shape_or_float_rounding(tmp_path, amount, review):
    gate, base, _, _, values = new_gate(tmp_path, day=ANCHOR_DAY)
    changed = next_values(values)
    raw, receipt = changed["issuer_capture"]
    raw = raw.replace(b"0.09290", amount.encode())
    from hashlib import sha256
    receipt.update(raw_sha256=sha256(raw).hexdigest(), body_size=len(raw))
    changed["issuer_capture"] = raw, receipt
    record = archives.publish_actions(base, **changed)
    assert record.report()["usable_for_paper_context"] is True
    gate.refresh(record.archive_id, as_of=changed["as_of"])
    status = gate.status(as_of=changed["as_of"])
    assert status["review_required"] is review and status["entry_ready"] is not review


def test_context_metadata_must_rederive_from_baseline_raw_archive(tmp_path):
    _, base, context, _, values = new_gate(tmp_path)
    forged = context.as_dict()
    forged["action_evidence"]["evidence_sha256"] = "f" * 64
    wrong = NoiseAreaContext(forged, as_of=values["as_of"])
    with pytest.raises(gate_module.NoiseActionGateError, match="BASELINE_MISMATCH"):
        gate_module.NoiseActionGate(wrong, actions_base=base, as_of=values["as_of"])


@pytest.mark.parametrize("change", ["head", "count", "missing", "prefix", "boolean_count"])
def test_restore_requires_independent_checkpoint_and_rejects_truncated_prefix(tmp_path, change):
    gate, base, context, _, values = new_gate(tmp_path)
    at = values["as_of"] + timedelta(seconds=1)
    gate.failed(as_of=at)
    records, point = gate.records(), gate.checkpoint()
    kwargs = dict(expected_head=point["head"], expected_count=point["count"])
    if change == "head":
        kwargs["expected_head"] = "0" * 64
    elif change == "count":
        kwargs["expected_count"] += 1
    elif change == "boolean_count":
        kwargs["expected_count"] = True
    elif change == "prefix":
        records.pop()
    else:
        kwargs = {}
    with pytest.raises(ValueError):
        gate_module.NoiseActionGate(context, actions_base=base, as_of=at, records=records, **kwargs)


@pytest.mark.parametrize("field,value", [("report_sha256", "f" * 64), ("reason", "ACTION_OBSERVATION_READY"),
                                        ("review_required", True), ("valid_until", "2030-01-01T00:00:00+00:00")])
def test_rehashed_nodes_cannot_override_raw_report_derivation(tmp_path, field, value):
    gate, base, context, evidence, values = new_gate(tmp_path)
    at = values["as_of"] + timedelta(minutes=16)
    gate.refresh(evidence.archive_id, as_of=at)
    records = gate.records()
    records[-1][field] = value
    records[-1]["id"] = data_hash({key: value for key, value in records[-1].items() if key != "id"})
    point = dict(head=records[-1]["id"], count=len(records))
    with pytest.raises(gate_module.NoiseActionGateError, match="DERIVATION_MISMATCH"):
        restore(context, base, gate, as_of=at, records=records, checkpoint=point)


def test_missing_raw_archive_prevents_restore_without_repair(tmp_path):
    gate, base, context, evidence, values = new_gate(tmp_path)
    raw = next((base / evidence.archive_id / "raw").iterdir())
    raw.unlink()
    with pytest.raises(ValueError):
        restore(context, base, gate, as_of=values["as_of"])
    assert not raw.exists()


def test_time_order_duplicate_suppression_and_defensive_copies(tmp_path):
    gate, base, context, evidence, values = new_gate(tmp_path)
    at = values["as_of"]
    original = gate.records()
    assert gate.refresh(evidence.archive_id, as_of=at) is False
    assert gate.records() == original
    assert gate.failed(as_of=at) is True
    assert gate.failed(as_of=at) is False
    assert gate.status(as_of=at - timedelta(microseconds=1))["entry_ready"] is False
    with pytest.raises(gate_module.NoiseActionGateError, match="TIME_REGRESSION"):
        gate.failed(as_of=at - timedelta(microseconds=1))
    copied = gate.records()
    copied[0]["semantics"]["cash_adjustment_usd"] = "100"
    copied.clear()
    point = gate.checkpoint()
    point["count"] = 0
    assert gate.checkpoint()["count"] == 2
    assert restore(context, base, gate, as_of=at).records() == gate.records()


def test_record_budget_fails_without_dropping_a_failure_or_resetting_chain(tmp_path):
    gate, _, _, _, values = new_gate(tmp_path)
    for number in range(1, 512):
        assert gate.failed(as_of=values["as_of"] + timedelta(milliseconds=number))
    before = gate.records()
    with pytest.raises(gate_module.NoiseActionGateError, match="RECORD_LIMIT"):
        gate.failed(as_of=values["as_of"] + timedelta(seconds=1))
    assert gate.records() == before and gate.checkpoint()["count"] == 512


def test_gate_never_mutates_context_or_sell_ledger_and_only_exposes_entry_readiness(tmp_path):
    gate, _, context, _, values = new_gate(tmp_path)
    pending = {"orders": [{"side": "SELL", "remaining": 3, "status": "PARTIAL"}],
               "paper_exit_intent": {"reason": "STOP", "qty": 3}, "position": {"qty": 3}}
    unchanged = deepcopy(pending), context.as_dict()
    gate.failed(as_of=values["as_of"])
    assert gate.status(as_of=values["as_of"])["entry_ready"] is False
    assert (pending, context.as_dict()) == unchanged
    assert not any(hasattr(gate, name) for name in ("submit", "cancel", "close", "execute", "portfolio"))


def test_status_never_authorizes_outside_context_day_or_regular_session(tmp_path):
    gate, _, context, _, values = new_gate(tmp_path)
    for at in (context.opening - timedelta(seconds=1), context.closing, context.closing + timedelta(days=1)):
        assert gate.status(as_of=at)["entry_ready"] is False
    assert gate.status(as_of=context.closing + timedelta(days=1))["reason"] == "ACTION_CONTEXT_DAY_MISMATCH"


def test_restore_checkpoint_preflight_rejects_before_opening_any_archive(tmp_path, monkeypatch):
    gate, base, context, _, values = new_gate(tmp_path)
    reads = []

    def unexpected(*args, **kwargs):
        reads.append(True)
        raise AssertionError("invalid checkpoint must be rejected before evidence reads")

    monkeypatch.setattr(gate_module, "load_actions", unexpected)
    with pytest.raises(gate_module.NoiseActionGateError, match="CHECKPOINT_INVALID"):
        gate_module.NoiseActionGate(context, actions_base=base, as_of=values["as_of"], records=gate.records())
    assert not reads


def test_failed_refresh_has_no_partial_mutation_and_explicit_failure_blocks_the_prior_ready_state(tmp_path):
    gate, _, _, _, values = new_gate(tmp_path)
    original, point = gate.records(), gate.checkpoint()
    at = values["as_of"] + timedelta(seconds=1)
    with pytest.raises(ValueError):
        gate.refresh("f" * 64, as_of=at)
    assert gate.records() == original and gate.checkpoint() == point
    assert gate.failed(as_of=at)
    assert gate.status(as_of=at)["entry_ready"] is False


@pytest.mark.parametrize("code", ["provider said: sensitive body", "A" * 65, None])
def test_failure_code_is_bounded_and_never_serializes_arbitrary_error_text(tmp_path, code):
    gate, _, _, _, values = new_gate(tmp_path)
    original = gate.records()
    with pytest.raises(gate_module.NoiseActionGateError, match="^NOISE_ACTION_GATE_FAILURE_CODE_INVALID$"):
        gate.failed(as_of=values["as_of"], code=code)
    assert gate.records() == original
