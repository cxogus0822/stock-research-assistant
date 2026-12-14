"""Fail-closed review of research evidence. The caller verifies all file seals.

Numerical qualification is only a research review, never execution approval.
"""

import hashlib
import json
import math
from datetime import date, datetime, time
from zoneinfo import ZoneInfo


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _integer(value):
    return type(value) is int and value >= 0


def _timestamp(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo else None
    except (AttributeError, TypeError, ValueError):
        return None


def protocol_digest(protocol):
    raw = json.dumps(protocol, ensure_ascii=False, sort_keys=True, allow_nan=False,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def assess_readiness(protocol, report, *, evaluation_plan=None, protocol_file_sha256=None):
    # Production callers pass the verified original file hash. Re-serializing
    # parsed integer dictionary keys need not reproduce the sealed file bytes.
    blockers, candidates = [], []

    def block(code, message, symbol=None):
        item = dict(code=code, message=message)
        if symbol is not None:
            item["symbol"] = symbol
        blockers.append(item)

    def finish():
        global_blockers = [b for b in blockers if "symbol" not in b]
        return dict(schema_version=1, live_ready=False,
                    ready_for_review=not global_blockers and any(c["evidence_passed"] for c in candidates),
                    label="연구 근거 검토 전용 · 실거래 승인 아님",
                    blockers=global_blockers, candidates=candidates)

    if not isinstance(protocol, dict) or not isinstance(report, dict):
        block("INVALID_INPUT", "프로토콜과 평가 보고서가 필요합니다.")
        return finish()
    gates, declared, config = (protocol.get(k) for k in ("gates", "candidates", "config"))
    if not isinstance(gates, dict) or not isinstance(config, dict) or not isinstance(declared, list):
        block("INVALID_PROTOCOL", "검증 기준·자금·후보 사전등록이 누락됐습니다.")
        return finish()
    keys = ("symbol", "strategy", "exit_mode")
    if not declared or not all(isinstance(c, dict) and all(isinstance(c.get(k), str) and c[k] for k in keys)
                               for c in declared):
        block("INVALID_CANDIDATES", "후보 정보가 유효하지 않습니다.")
        return finish()
    identities = [tuple(c[k] for k in keys) for c in declared]
    required = ("min_sessions", "min_trades", "min_profit_factor", "max_drawdown_pct", "bootstrap_samples",
                "bootstrap_block_days", "bootstrap_lower_quantile", "candidate_count", "minimum_coverage")
    if not all(_number(gates.get(k)) for k in required):
        block("INVALID_GATES", "검증 기준이 누락됐거나 유한하지 않습니다.")
        return finish()
    valid_gates = (
        len(set(identities)) == len(identities)
        and _integer(gates["min_sessions"]) and gates["min_sessions"] >= 60
        and _integer(gates["min_trades"]) and gates["min_trades"] >= 30
        and gates["min_profit_factor"] >= 1.2 and 0 < gates["max_drawdown_pct"] <= 5
        and _integer(gates["bootstrap_samples"]) and gates["bootstrap_samples"] >= 2000
        and gates["bootstrap_block_days"] == 5
        and _integer(gates["candidate_count"]) and gates["candidate_count"] == len(identities)
        and 0 < gates["bootstrap_lower_quantile"] <= min(.025, .05 / len(identities))
        and gates["minimum_coverage"] == 1
    )
    if not valid_gates:
        block("WEAKENED_OR_INVALID_GATES", "검증 기준이 원래 기준보다 약하거나 유효하지 않습니다.")
        return finish()
    initial, expected = config.get("initial_capital"), report.get("expected_sessions")
    if not _number(initial) or initial <= 0 or not _integer(expected):
        block("INVALID_CAPITAL_OR_SESSIONS", "초기 자금 또는 예상 거래일 수가 유효하지 않습니다.")
        return finish()
    for key in ("gates", "sealed_at", "first_eligible_session"):
        if report.get(key) != protocol.get(key):
            block("REPORT_PROTOCOL_MISMATCH", f"보고서의 {key} 값이 사전등록과 다릅니다.")
    if report.get("live_ready") is not False:
        block("UNSUPPORTED_LIVE_CLAIM", "연구 결과를 실거래 준비 완료로 사용할 수 없습니다.")
    sealed, as_of = _timestamp(protocol.get("sealed_at")), _timestamp(report.get("as_of"))
    if sealed is None or as_of is None or as_of < sealed:
        block("INVALID_EVIDENCE_DATES", "사전등록 또는 평가 시각이 유효하지 않습니다.")
    if evaluation_plan is None:
        block("FIXED_HORIZON_NOT_PREREGISTERED", "고정 평가 시점이 사전등록되지 않아 반복 확인 후 채택할 수 없습니다.")
    elif not isinstance(evaluation_plan, dict):
        block("INVALID_EVALUATION_PLAN", "평가 계획이 유효하지 않습니다.")
    else:
        plan = evaluation_plan
        planned_at, first = _timestamp(plan.get("sealed_at")), protocol.get("first_eligible_session")
        try:
            opening = datetime.combine(date.fromisoformat(first), time(9, 30), ZoneInfo("America/New_York"))
            expected_hash = protocol_file_sha256 if protocol_file_sha256 is not None else protocol_digest(protocol)
            matches = plan.get("protocol_sha256") == expected_hash and plan.get("first_eligible_session") == first
        except (TypeError, ValueError, OverflowError):
            opening, matches = None, False
        if planned_at is None or opening is None or planned_at >= opening:
            block("RETROSPECTIVE_EVALUATION_PLAN", "관측 시작 후 정한 계획은 소급 적용할 수 없습니다.")
        if not matches:
            block("EVALUATION_PLAN_MISMATCH", "평가 계획과 프로토콜이 연결되지 않습니다.")
        if (not _integer(plan.get("candidate_count")) or plan["candidate_count"] != len(identities)
                or type(plan.get("decision_looks")) is not int or plan["decision_looks"] != 1):
            block("INVALID_DECISION_LOOKS", "후보 수와 한 번의 확정 평가를 미리 고정해야 합니다.")
        horizon = plan.get("fixed_sessions")
        if not _integer(horizon) or horizon < gates["min_sessions"]:
            block("INVALID_FIXED_HORIZON", "고정 평가 기간이 부족하거나 누락됐습니다.")
        elif expected != horizon:
            block("OUTSIDE_FIXED_HORIZON", "현재 보고서는 사전등록한 확정 평가 시점이 아닙니다.")
    rows = report.get("rows")
    if not isinstance(rows, list):
        block("MISSING_CANDIDATE_RESULTS", "후보별 결과가 없습니다.")
        return finish()
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            block("INVALID_CANDIDATE_RESULT", "후보 결과가 유효하지 않습니다.")
            continue
        identity = tuple(row.get(k) for k in keys)
        if not all(isinstance(x, str) for x in identity) or identity not in identities or identity in seen:
            block("CANDIDATE_SET_MISMATCH", "미등록·중복·변경된 후보가 있습니다.")
            continue
        seen.add(identity)
        symbol, before = identity[0], len(blockers)
        count, manifest = row.get("sessions"), row.get("session_hashes")
        if not _integer(count) or count != expected or count < gates["min_sessions"]:
            block("INSUFFICIENT_OR_MISSING_SESSIONS", "완료 거래일 또는 전체 관측 범위가 부족합니다.", symbol)
        if not isinstance(manifest, dict) or len(manifest) != count:
            block("INVALID_SESSION_MANIFEST", f"{symbol} 세션 해시 목록과 거래일 수가 다릅니다.")
        dates_by_scenario = []
        for scenario in ("result", "stress"):
            values = row.get(scenario)
            if not isinstance(values, dict):
                block("MISSING_SCENARIO", f"{symbol} {scenario} 결과가 없습니다.")
                continue
            metrics = ("net_pnl", "return_pct", "profit_factor", "max_drawdown_pct", "pnl_without_best_day",
                       "fees", "realized_pnl", "unrealized_pnl", "dividend_income")
            valid_metrics = all(_number(values.get(k)) for k in metrics)
            if not valid_metrics:
                block("NONFINITE_OR_MISSING_METRICS", f"{scenario} 지표가 누락됐거나 유한하지 않습니다.", symbol)
            else:
                if values["net_pnl"] <= 0 or values["pnl_without_best_day"] <= 0:
                    block("NONPOSITIVE_PROFIT", f"{scenario} 비용·최고 수익일 제외 후 이익이 없습니다.", symbol)
                if values["profit_factor"] < gates["min_profit_factor"]:
                    block("PROFIT_FACTOR_BELOW_GATE", f"{scenario} 총이익/총손실 기준 미달입니다.", symbol)
                if not -gates["max_drawdown_pct"] <= values["max_drawdown_pct"] <= 0:
                    block("DRAWDOWN_GATE_FAILED", f"{scenario} 낙폭 기준 미달입니다.", symbol)
                if values["fees"] < 0:
                    block("INVALID_COSTS", f"{scenario} 비용이 음수입니다.", symbol)
                accounted = sum(values[k] for k in ("realized_pnl", "unrealized_pnl", "dividend_income"))
                if (not math.isclose(values["net_pnl"], accounted, abs_tol=1e-7)
                        or not math.isclose(values["return_pct"], values["net_pnl"] / initial * 100, abs_tol=1e-7)):
                    block("PNL_RECONCILIATION_FAILED", f"{scenario} 손익 항목이 일치하지 않습니다.", symbol)
            if (not _integer(values.get("trade_count")) or values["trade_count"] < gates["min_trades"]
                    or not _integer(values.get("buy_count")) or values["trade_count"] > values["buy_count"]):
                block("INSUFFICIENT_OR_INVALID_TRADES", f"{scenario} 거래 표본이 부족하거나 모순됩니다.", symbol)
            if (not _integer(values.get("open_quantity")) or values["open_quantity"] != 0
                    or values.get("overnight_incidents") != [] or values.get("final_liquidation_pending") is not False):
                block("UNCLOSED_OR_OVERNIGHT_POSITION", f"{scenario} 당일 청산 완료를 확인할 수 없습니다.", symbol)
            equity = values.get("daily_equity")
            if (not isinstance(equity, dict) or not equity or len(equity) != count
                    or not all(isinstance(k, str) and _number(v) and v > 0 for k, v in equity.items())):
                block("INVALID_DAILY_EQUITY", f"{scenario} 일별 자산 자료가 유효하지 않습니다.", symbol)
                continue
            dates = sorted(equity)
            dates_by_scenario.append(dates)
            if list(equity) != dates:
                block("UNORDERED_DAILY_EQUITY", f"{scenario} 통계 입력이 시간순이 아닙니다.", symbol)
            if isinstance(manifest, dict) and set(manifest) != {f"{symbol}-{day}.session.json" for day in dates}:
                block("SESSION_DATE_MISMATCH", f"{scenario} 원본과 평가 거래일이 다릅니다.", symbol)
            if valid_metrics:
                prior, daily_pnl = initial, []
                for day in dates:
                    daily_pnl.append(equity[day] - prior)
                    prior = equity[day]
                if (not math.isclose(prior - initial, values["net_pnl"], abs_tol=1e-7)
                        or not math.isclose(values["pnl_without_best_day"], values["net_pnl"] - max(daily_pnl), abs_tol=1e-7)):
                    block("DAILY_EQUITY_RECONCILIATION_FAILED", f"{scenario} 일별 자산과 보고 손익이 다릅니다.", symbol)
        if len(dates_by_scenario) == 2 and dates_by_scenario[0] != dates_by_scenario[1]:
            block("SCENARIO_COVERAGE_MISMATCH", "기본·비용 악화 시나리오의 거래일이 다릅니다.", symbol)
        assessment = row.get("assessment")
        if not isinstance(assessment, dict):
            block("MISSING_ORIGINAL_ASSESSMENT", "기존 검증 결과가 없습니다.", symbol)
        else:
            lower = assessment.get("bootstrap_lower_daily_usd")
            if not _number(lower) or lower <= 0:
                block("STATISTICAL_LOWER_BOUND_FAILED", "유한한 양수 통계 하한이 없습니다.", symbol)
            if assessment.get("passed") is not True or assessment.get("reasons") != []:
                block("ORIGINAL_ASSESSMENT_NOT_PASSED", "기존 사전등록 검증을 통과하지 못했습니다.", symbol)
        rejections = blockers[before:]
        candidates.append(dict(symbol=symbol, strategy=identity[1], exit_mode=identity[2],
                               evidence_passed=not rejections, rejections=rejections))
    if seen != set(identities):
        block("CANDIDATE_SET_MISMATCH", "모든 사전등록 후보의 결과가 필요합니다.")
    return finish()
