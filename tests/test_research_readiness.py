from copy import deepcopy
from datetime import date, timedelta

import pytest

from backend.app.research_readiness import assess_readiness, protocol_digest


def fixture():
    gates = dict(min_sessions=60, min_trades=30, min_profit_factor=1.2, max_drawdown_pct=5.,
                 bootstrap_samples=2000, bootstrap_block_days=5, bootstrap_lower_quantile=.025,
                 candidate_count=2, minimum_coverage=1.)
    declared = [dict(symbol=s, strategy="noise_area", exit_mode="intrabar") for s in ("SOXL", "TQQQ")]
    p = dict(sealed_at="2026-01-01T00:00:00+00:00", first_eligible_session="2026-01-02",
             config=dict(initial_capital=1000.), candidates=declared, gates=gates)
    eq, balance = {}, 1000.
    for i in range(60):
        balance += -.2 if i % 3 == 0 else 1.
        eq[(date(2026, 1, 2) + timedelta(days=i)).isoformat()] = balance
    net = balance - 1000.
    values = dict(daily_equity=eq, net_pnl=net, return_pct=net / 10, profit_factor=10.,
                  max_drawdown_pct=-.02, pnl_without_best_day=net - 1, fees=2., realized_pnl=net,
                  unrealized_pnl=0., dividend_income=0., trade_count=60, buy_count=60, open_quantity=0,
                  overnight_incidents=[], final_liquidation_pending=False)
    rows = [dict(**c, sessions=60, result=deepcopy(values), stress=deepcopy(values),
                 session_hashes={f"{c['symbol']}-{d}.session.json": "a" * 64 for d in eq},
                 assessment=dict(passed=True, reasons=[], bootstrap_lower_daily_usd=.1)) for c in declared]
    r = dict(sealed_at=p["sealed_at"], first_eligible_session=p["first_eligible_session"],
             as_of="2026-05-01T23:00:00+00:00", expected_sessions=60, gates=deepcopy(gates),
             live_ready=False, rows=rows)
    plan = dict(sealed_at=p["sealed_at"], first_eligible_session=p["first_eligible_session"],
                fixed_sessions=60, candidate_count=2, decision_looks=1, protocol_sha256=protocol_digest(p))
    return p, r, plan


def codes(result):
    return {b["code"] for b in [*result["blockers"], *(r for c in result["candidates"] for r in c["rejections"]) ]}


def test_complete_synthetic_fixture_qualifies_only_for_review_without_mutation():
    p, r, plan = fixture()
    before = deepcopy((p, r, plan))
    result = assess_readiness(p, r, evaluation_plan=plan)
    assert result["ready_for_review"], result
    assert result["live_ready"] is False and (p, r, plan) == before


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), None, True])
@pytest.mark.parametrize("scenario", ["result", "stress"])
@pytest.mark.parametrize("field", ["net_pnl", "profit_factor", "max_drawdown_pct", "fees"])
def test_nonfinite_missing_or_boolean_metrics_never_qualify(bad, scenario, field):
    p, r, plan = fixture()
    r["rows"][0][scenario][field] = bad
    result = assess_readiness(p, r, evaluation_plan=plan)
    assert not result["candidates"][0]["evidence_passed"]
    assert result["candidates"][1]["evidence_passed"] and result["live_ready"] is False
    assert "NONFINITE_OR_MISSING_METRICS" in codes(result)


@pytest.mark.parametrize("field,value,code", [
    ("open_quantity", 2, "UNCLOSED_OR_OVERNIGHT_POSITION"),
    ("overnight_incidents", ["2026-01-05"], "UNCLOSED_OR_OVERNIGHT_POSITION"),
    ("final_liquidation_pending", True, "UNCLOSED_OR_OVERNIGHT_POSITION"),
    ("max_drawdown_pct", -25., "DRAWDOWN_GATE_FAILED"),
    ("net_pnl", -1., "NONPOSITIVE_PROFIT"),
    ("trade_count", 29, "INSUFFICIENT_OR_INVALID_TRADES"),
])
def test_stress_guards_cannot_be_bypassed_by_positive_normal_result(field, value, code):
    p, r, plan = fixture()
    r["rows"][0]["stress"][field] = value
    assert code in codes(assess_readiness(p, r, evaluation_plan=plan))


def test_unregistered_stopping_rule_blocks_even_passing_old_assessment():
    p, r, _ = fixture()
    result = assess_readiness(p, r)
    assert not result["ready_for_review"] and "FIXED_HORIZON_NOT_PREREGISTERED" in codes(result)


@pytest.mark.parametrize("change,code", [
    ({"sealed_at": "2026-01-02T14:30:00+00:00"}, "RETROSPECTIVE_EVALUATION_PLAN"),
    ({"fixed_sessions": 61}, "OUTSIDE_FIXED_HORIZON"),
    ({"fixed_sessions": 59}, "INVALID_FIXED_HORIZON"),
    ({"decision_looks": 2}, "INVALID_DECISION_LOOKS"),
    ({"candidate_count": 1}, "INVALID_DECISION_LOOKS"),
    ({"protocol_sha256": "b" * 64}, "EVALUATION_PLAN_MISMATCH"),
])
def test_only_exact_preregistered_single_decision_can_qualify(change, code):
    p, r, plan = fixture()
    plan.update(change)
    assert code in codes(assess_readiness(p, r, evaluation_plan=plan))


def test_missing_daily_data_manifest_candidate_and_scenario_fail_closed():
    p, r, plan = fixture()
    r["rows"][0]["result"]["daily_equity"].pop(next(iter(r["rows"][0]["result"]["daily_equity"])))
    r["rows"][0].pop("stress")
    r["rows"][1]["symbol"] = "QQQ"
    result = assess_readiness(p, r, evaluation_plan=plan)
    assert not result["ready_for_review"]
    assert {"INVALID_DAILY_EQUITY", "MISSING_SCENARIO", "CANDIDATE_SET_MISMATCH"} <= codes(result)


def test_accounting_mismatch_and_nan_statistical_bound_fail_closed():
    p, r, plan = fixture()
    r["rows"][0]["result"]["realized_pnl"] += 1
    r["rows"][0]["assessment"]["bootstrap_lower_daily_usd"] = float("nan")
    assert {"PNL_RECONCILIATION_FAILED", "STATISTICAL_LOWER_BOUND_FAILED"} <= codes(assess_readiness(p, r, evaluation_plan=plan))


def test_missing_schema_and_weaker_gate_cannot_qualify():
    assert not assess_readiness({}, {})["ready_for_review"]
    p, r, plan = fixture()
    p["gates"]["min_sessions"] = 59
    assert "WEAKENED_OR_INVALID_GATES" in codes(assess_readiness(p, r, evaluation_plan=plan))


def test_one_passing_candidate_is_reviewable_when_all_candidates_are_reported():
    p, r, plan = fixture()
    r["rows"][0]["result"]["profit_factor"] = 1.1
    result = assess_readiness(p, r, evaluation_plan=plan)
    assert result["ready_for_review"] and result["live_ready"] is False
    assert not result["candidates"][0]["evidence_passed"] and result["candidates"][1]["evidence_passed"]
