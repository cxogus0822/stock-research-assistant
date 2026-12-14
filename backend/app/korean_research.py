"""Experimental evidence rubrics and research views, never order approval.

Automatic observation scores use source-bound interpretation and normalized accounts.
Missing components earn no points; insufficient total coverage remains unrated.
The thresholds are declared research hypotheses, not fitted return probabilities.
"""

import hashlib
import json
import math
import re
from datetime import date, datetime, time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from backend.app.briefing_policy import recommendation_allowed
from backend.app.korean_entry_plan import build_entry_plan
from backend.app.korean_scoring import observation_score

KST = ZoneInfo("Asia/Seoul")
RULE_VERSION = "evidence-rubric-0.4"


def instant(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("TIMEZONE_REQUIRED")
    return result.astimezone(KST)


def number(value):
    if isinstance(value, bool):
        raise ValueError("INVALID_NUMBER")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("INVALID_NUMBER")
    return result


def safe_text(value, limit=100):
    text = "".join(c for c in str(value) if c.isprintable())
    return re.sub(r"[@`*_<>\[\]\\]", "", text)[:limit]


def source_available(item, cutoff):
    try:
        url = urlsplit(item["url"])
        published, captured = instant(item["published_at"]), instant(item["captured_at"])
        # A prior-day date-only filing uses day end as an availability upper bound,
        # not an exact publication time. A cached original may have been downloaded
        # earlier that same day. Preserve both timestamps; never backdate a capture
        # or weaken the information cutoff for exact/unknown publication times.
        date_bound = (item.get("timestamp_precision") == "DATE_ONLY_UPPER_BOUND"
                      and published.time().replace(tzinfo=None) == time.max
                      and captured.date() == published.date())
        return (url.scheme == "https" and bool(url.hostname) and not url.username and not url.password
                and not any(c.isspace() for c in item["url"])
                and published <= cutoff and captured <= cutoff
                and (published <= captured or date_bound))
    except (ValueError, KeyError, TypeError):
        return False


def reviewed(item, cutoff, max_age_days):
    return (isinstance(item, dict) and item.get("reviewed") is True
            and isinstance(item.get("reviewer"), str) and bool(item["reviewer"].strip())
            and source_available(item, cutoff)
            and 0 <= (cutoff - instant(item["published_at"])).days <= max_age_days)


def analysis_input_hash(stock):
    evidence = {key: value for key, value in stock.items() if key != "disclosure_analysis"}
    return hashlib.sha256(json.dumps(evidence, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


def checked_analysis(stock, cutoff):
    """A written conclusion is valid only for the exact evidence that was reviewed."""
    analysis = stock.get("disclosure_analysis")
    if not isinstance(analysis, dict):
        return None
    try:
        if (analysis.get("input_sha256") != analysis_input_hash(stock)
                or not analysis.get("reviewer") or instant(analysis["reviewed_at"]) > cutoff
                or analysis.get("action") not in ("우선 관찰", "중장기 관찰", "관찰", "관망", "추천 제외")):
            return None
        sources = {e["url"]: e for e in stock.get("events", []) if source_available(e, cutoff)}
        if source_available(stock.get("financials", {}), cutoff):
            sources[stock["financials"]["url"]] = stock["financials"]
        references = analysis.get("source_urls")
        if (not isinstance(references, list) or not references
                or any(url not in sources or instant(sources[url]["captured_at"]) > instant(analysis["reviewed_at"])
                       for url in references)):
            return None
        facts = analysis.get("facts")
        if not isinstance(facts, list) or not 1 <= len(facts) <= 5:
            return None
        fields = ("conclusion", "impact", "priced_in", "risk", "next_check", "invalidation", "financial_read")
        strings = [*facts, *(analysis.get(key) for key in fields)]
        if any(not isinstance(s, str) or not s.strip() or len(s) > 400 or re.search(r"https?://", s)
               for s in strings):
            return None
        return {**{key: safe_text(analysis[key], 400) for key in fields},
                "facts": [safe_text(f, 400) for f in facts], "action": analysis["action"]}
    except (ValueError, KeyError, TypeError):
        return None


def price_metrics(stock, cutoff):
    rows, days = [], set()
    bars = stock.get("bars", [])
    if not isinstance(bars, list) or len(bars) > 500:
        raise ValueError("INVALID_BARS")
    for bar in bars:
        day = date.fromisoformat(bar["date"])
        if day in days:
            raise ValueError("DUPLICATE_PRICE_DATE")
        days.add(day)
        close, volume = number(bar["close"]), number(bar["volume"])
        if close <= 0 or volume < 0:
            raise ValueError("INVALID_BAR")
        if day < cutoff.date():
            rows.append((day, close, volume))
    rows.sort()
    if len(rows) < 21 or (cutoff.date() - rows[-1][0]).days > 7:
        return None
    prices = [row[1] for row in rows]
    sma20 = sum(prices[-20:]) / 20
    return {"basis_date": rows[-1][0].isoformat(), "close": prices[-1],
            "return_1d_pct": round((prices[-1] / prices[-2] - 1) * 100, 2),
            "return_5d_pct": round((prices[-1] / prices[-6] - 1) * 100, 2),
            "return_20d_pct": round((prices[-1] / prices[-21] - 1) * 100, 2),
            "sma20": round(sma20, 2), "sma20_distance_pct": round((prices[-1] / sma20 - 1) * 100, 2),
            # Close x volume is only a liquidity proxy, never labelled official turnover.
            "mean_close_times_volume_20d": sum(c * v for _, c, v in rows[-20:]) / 20}


def evaluate_stock(stock, cutoff):
    code = stock.get("code")
    if not isinstance(code, str) or not re.fullmatch(r"[0-9A-Z]{6}", code):
        raise ValueError("INVALID_CODE")
    if stock.get("market") not in ("KOSPI", "KOSDAQ"):
        raise ValueError("INVALID_MARKET")
    metrics = price_metrics(stock, cutoff)
    missing = []
    price_ok = (metrics is not None and stock.get("price_verified") is True
                and stock.get("price_basis") in ("adjusted", "unadjusted")
                and source_available(stock.get("price_source", {}), cutoff))
    if not price_ok:
        missing.append("가격 기준·교차 확인")
    events = stock.get("events", [])
    if not isinstance(events, list) or len(events) > 30:
        raise ValueError("INVALID_EVENTS")
    visible_events = [e for e in events if isinstance(e, dict) and source_available(e, cutoff)]
    positives = [e for e in visible_events if reviewed(e, cutoff, 14)
                 and e.get("source_type") == "primary" and e.get("tone") == "positive"]
    if not positives:
        missing.append("신규 호재 원문 확인")
    finance, valuation, risk = (stock.get(key) for key in ("financials", "valuation", "risk_review"))
    for item, label, age in ((finance, "재무·현금흐름", 200), (valuation, "가치평가 가정", 90),
                             (risk, "악재·거래위험 검토", 7)):
        if not reviewed(item, cutoff, age):
            missing.append(label)
    invalidation = stock.get("invalidation")
    if not isinstance(invalidation, str) or not invalidation.strip():
        missing.append("판단 철회 조건")
    analysis = checked_analysis(stock, cutoff)
    if not analysis:
        missing.append("공시 해석·판단")
    result = {"code": code, "name": safe_text(stock.get("name", code), 40), "market": stock["market"],
              "rating": None, "status": "평가 보류", "metrics": metrics, "missing": missing,
              "events": visible_events, "entry_range": None, "score_breakdown": {},
              "invalidation": safe_text(invalidation or "미작성", 240),
              "risk_note": safe_text(stock.get("risk_note", "위험 검토 미완료"), 180),
              "price_verified": bool(price_ok), "eligible": False,
              "analysis": analysis,
              "entry_plan": build_entry_plan(stock, cutoff, action=analysis["action"] if analysis else None)}
    if not analysis and result["entry_plan"]["status"] == "CONDITIONAL":
        result["entry_plan"].update(status="WAIT_ANALYSIS", reason="공시·사업 위험 해석 확인 전이므로 진입 대기")
    automatic = observation_score(stock, result, cutoff)
    if automatic:
        result.update(rating=automatic['rating'], score=automatic['score'], caps=automatic['caps'],
                      observation_score=automatic, status='관찰 우선순위·성과 미검증',
                      score_breakdown={i['name']: i['score'] for i in automatic['items']})
        return result
    if missing:
        return result
    try:
        sales_growth, earnings_growth = number(finance["revenue_yoy_pct"]), number(finance["operating_profit_yoy_pct"])
        profit, cashflow, debt = (number(finance[key]) for key in
                                 ("operating_profit", "operating_cashflow", "debt_to_equity_pct"))
        eps, pe_low, pe_high = (number(valuation[key]) for key in ("forward_eps", "pe_low", "pe_high"))
        if eps <= 0 or not 0 < pe_low <= pe_high or debt < 0:
            raise ValueError("INVALID_VALUATION_INPUT")
        if valuation.get("method") != "forward_eps_times_pe" or not valuation.get("assumptions"):
            raise ValueError("VALUATION_ASSUMPTIONS_REQUIRED")
        if not isinstance(risk.get("blockers"), list) or not isinstance(risk.get("material_adverse"), bool):
            raise ValueError("RISK_REVIEW_REQUIRED")
    except (ValueError, TypeError, KeyError):
        result["missing"].append("재무·가치평가 수치 또는 위험 항목")
        return result
    lower_value, upper_value = eps * pe_low, eps * pe_high
    # Explicit experimental 20–30% discount to the conservative scenario, not a price forecast.
    entry = {"low": round(lower_value * .7, 2), "high": round(lower_value * .8, 2),
             "fair_scenario_low": lower_value, "fair_scenario_high": upper_value,
             "formula": "예상 EPS × 보수적 PER × 0.70~0.80", "assumptions": valuation["assumptions"],
             "url": valuation["url"], "label": "가정 기반 검토 범위·호가단위 미적용"}
    close = metrics["close"]
    headroom = lower_value / close - 1
    scores = {
        "새로운 근거": 15 + (5 if any(e.get("material") is True for e in positives) else 0)
                     + (5 if any(e.get("forward_event") is True for e in positives) else 0),
        "재무": sum(5 for condition in (sales_growth > 0, earnings_growth > 0, profit > 0,
                                       cashflow > 0, debt <= 100) if condition),
        "선반영": (10 if metrics["return_5d_pct"] <= 5 else 5 if metrics["return_5d_pct"] <= 10 else 0)
                  + (5 if metrics["return_20d_pct"] <= 10 else 2 if metrics["return_20d_pct"] <= 20 else 0)
                  + (5 if metrics["sma20_distance_pct"] <= 5 else 2 if metrics["sma20_distance_pct"] <= 10 else 0),
        "가격 가정": 20 if headroom >= .3 else 12 if headroom >= .15 else 5 if headroom > 0 else 0,
        "위험": (0 if risk["material_adverse"] else 5)
                + (5 if metrics["mean_close_times_volume_20d"] >= 500_000_000 else 0),
    }
    total = sum(scores.values())
    rating = 5 if total >= 90 else 4 if total >= 75 else 3 if total >= 55 else 2 if total >= 35 else 1
    caps = []
    if metrics["return_5d_pct"] >= 15 or metrics["return_20d_pct"] >= 30 or close > entry["high"]:
        rating = min(rating, 3)
        caps.append("최근 상승 또는 검토가격 초과: 최대 3점")
    if any(e.get("tone") in ("negative", "mixed") for e in visible_events) or risk["material_adverse"]:
        rating = min(rating, 2)
        caps.append("악재·상충 근거: 최대 2점")
    if risk["blockers"]:
        rating = 1
        caps.append("거래 제외 위험 확인")
    if result["analysis"] and result["analysis"]["action"] == "추천 제외":
        rating = min(rating, 2)
        caps.append("공시 분석 결과 추천 제외: 최대 2점")
    result.update(rating=rating, status="시험 별점·성과 미검증", entry_range=entry,
                  score_breakdown=scores, score=total, caps=caps, eligible=rating >= 4)
    return result


def build_research_report(bundle):
    if bundle.get("schema_version") != 2:
        raise ValueError("INVALID_RESEARCH_SCHEMA")
    cutoff = instant(bundle["decision_at"])
    information_cutoff = instant(bundle.get("information_cutoff", bundle["decision_at"]))
    filtered = information_cutoff < cutoff
    retrospective = filtered and bundle.get("mode") == "RETROSPECTIVE_PUBLICATION_CUTOFF_NOT_LIVE_MORNING_RUN"
    if information_cutoff > cutoff or (filtered and bundle.get("mode") not in (
            "RETROSPECTIVE_PUBLICATION_CUTOFF_NOT_LIVE_MORNING_RUN", "LIVE_PUBLICATION_CUTOFF")):
        raise ValueError("INVALID_INFORMATION_CUTOFF")
    stocks = bundle.get("stocks")
    if not isinstance(stocks, list) or not 1 <= len(stocks) <= 5000:
        raise ValueError("INVALID_STOCKS")
    universe_size = bundle.get("universe_size")
    if isinstance(universe_size, bool) or not isinstance(universe_size, int) or universe_size < len(stocks):
        raise ValueError("INVALID_COVERAGE")
    if filtered:
        for stock in stocks:
            # Capture/review timestamps remain actual times. Reconstruction may use
            # earlier public facts, but may never import later events or daily bars.
            items = [*stock.get("events", [])]
            items += [stock[k] for k in ("financials", "valuation", "risk_review") if stock.get(k)]
            if any(instant(item["published_at"]) > information_cutoff for item in items):
                raise ValueError("EVIDENCE_AFTER_INFORMATION_CUTOFF")
            if any(date.fromisoformat(bar["date"]) >= information_cutoff.date() for bar in stock.get("bars", [])):
                raise ValueError("PRICE_AFTER_INFORMATION_CUTOFF")
    rows = [evaluate_stock(stock, cutoff) for stock in stocks]
    if len({row["code"] for row in rows}) != len(rows):
        raise ValueError("DUPLICATE_CODE")
    priority = {"우선 관찰": 0, "중장기 관찰": 1, "관찰": 2, "관망": 3, "추천 제외": 4}
    rows.sort(key=lambda row: (-(row["rating"] or 0), -(row.get("score") or 0),
                              priority.get(row["analysis"]["action"], 2) if row["analysis"] else 5,
                              row["code"]))
    visible = [row for row in rows if recommendation_allowed(row["rating"])]
    recommended = [row for row in visible if row["eligible"]][:10]
    observations = [row for row in visible if not row["eligible"]][:10 - len(recommended)]
    return {"report_type": "RESEARCH_V1", "rule_version": RULE_VERSION, "as_of": information_cutoff.date().isoformat(),
            "information_cutoff": information_cutoff.isoformat(), "retrospective": retrospective,
            "decision_at": cutoff.isoformat(), "review_status": "EXPERIMENTAL_NOT_ORDER_APPROVAL",
            "observation_sessions": 20,
            "universe_size": universe_size, "evaluated_count": len(rows), "recommended": recommended,
            "observations": observations, "all_rows": rows, "shortfall": max(0, 5 - len(recommended)),
            "input_sha256": hashlib.sha256(json.dumps(bundle, sort_keys=True, ensure_ascii=False,
                                                      allow_nan=False).encode()).hexdigest(),
            "research_input": bundle}


def rating_text(row):
    rating = row["rating"]
    if not rating:
        return "⚪ 별점 미정 · 평가자료 미완성"
    label = " · 관찰 우선순위" if row.get('observation_score') else ""
    total = f" · 총점 {row['score']:g}/100점" if row.get('score') is not None else ""
    return "⭐" * rating + f" · {rating}/5" + total + label


def research_judgment(row):
    if row["rating"] is None:
        return "관찰 · 근거 확인 후 재평가"
    if row["eligible"]:
        return "시험 추천 조건 충족 · 매수 전 추가 확인"
    return "관찰 · 추천 기준 미달"


def momentum_note(row):
    metric = row["metrics"]
    if not metric:
        return "가격 이력 부족으로 상승 선반영 여부 판단 보류"
    if metric["return_5d_pct"] >= 15 or metric["return_20d_pct"] >= 30:
        return "최근 급등 구간 · 재료가 이미 가격에 반영됐는지 우선 확인"
    if metric["return_5d_pct"] > 5 or metric["return_20d_pct"] > 10:
        return "최근 상승분 확인 필요 · 재료 대비 추가 상승 여력 검토"
    return "최근 등락만으로 저평가·상승 전 구간이라고 판단할 수 없음"


def split_discord_markdown(content, limit=1900):
    """Prefer section boundaries; never discard the end of a long briefing."""
    chunks, current = [], ""
    for block in content.split("\n\n"):
        if len(block) > limit:
            # Renderer bounds each paragraph. Refuse malformed oversized data rather
            # than cutting a link, source note or risk sentence in half.
            raise ValueError("RESEARCH_SECTION_TOO_LONG")
        joined = current + "\n\n" + block if current else block
        if len(joined) > limit:
            chunks.append(current)
            current = block
        else:
            current = joined
    if current:
        chunks.append(current)
    return chunks or [""]


def screening_decision_text(decision):
    labels = {"SCREEN_EXCLUDED": "후보 탐색 단계 제외", "DETAIL_EXCLUDED": "상세 검토 후 목록 제외",
              "DEFERRED_CAPACITY": "추가 조사 대기 · 상세 분석 미완료",
              "DETAIL_NOT_TOP10": "전체 상세 검토 후 최종 10개 밖"}
    return (f"## {safe_text(decision['name'], 40)} · `{safe_text(decision['code'], 6)}`\n\n"
            f"**{labels.get(decision['stage'], '검토 상태 확인 필요')}**\n"
            f"{safe_text(decision['reason'], 350)}\n\n"
            "-# 제외·보류는 하락 예측이 아닙니다. 자료 부족과 조사 한도를 구분해 확인하세요.")


def render_screening_notice(report, *, today, code=None):
    if report.get("as_of") != today:
        return "오늘 날짜의 검토 자료가 없습니다."
    if code:
        decision = next((r for r in report['screening_decisions'] if r['code'] == code.strip().upper()), None)
        return screening_decision_text(decision) if decision else "이번 조사 후보에 없는 종목코드입니다."
    return ("## 🇰🇷 국내주식 브리핑\n\n**오늘 검토에서 최종 관찰 목록에 넣은 종목이 없습니다.**\n"
            "후보별 제외·조사 대기 이유를 기록했습니다. 종목코드로 조회할 수 있습니다.\n\n"
            + safe_text(report['summary'], 500))


def render_research_report(stored, *, today, code=None):
    # Derive stars again from evidence, never trust hand-edited stored ratings.
    report = build_research_report(stored["research_input"])
    if report["as_of"] != today:
        return "오늘 날짜의 검토 자료가 없습니다. 과거 후보는 오늘의 추천으로 표시하지 않습니다."
    stamp = instant(report["decision_at"]).strftime("%m/%d %H:%M")
    timing = f"{stamp} KST 자료 · 수동 조회"
    if report["retrospective"]:
        public_stamp = instant(report["information_cutoff"]).strftime("%m/%d %H:%M")
        timing = f"{public_stamp}까지 공개된 정보로 사후 재구성 · 분석 {stamp} KST"
    elif report["research_input"].get("mode") == "LIVE_PUBLICATION_CUTOFF":
        public_stamp = instant(report["information_cutoff"]).strftime("%m/%d %H:%M")
        timing = f"정보 마감 {public_stamp} · 분석 {stamp} KST · 자동 분석"
    if code:
        code = code.strip().upper()
        rows = [row for row in report["all_rows"] if row["code"] == code]
        if not rows:
            decision = next((r for r in report["research_input"].get("screening_decisions", [])
                             if r["code"] == code), None)
            if decision:
                return screening_decision_text(decision)
            return "이번 검토 목록에 없는 종목코드입니다."
        row = rows[0]
        market = "코스피" if row["market"] == "KOSPI" else "코스닥"
        blocks = [f"## {row['name']} · `{code}`\n"
                  f"{market}\n**{rating_text(row)}**\n"
                  f"-# {timing}",
                  f"> **판단: {row['analysis']['action'] if row['analysis'] else research_judgment(row)}**\n> "
                  + (row["analysis"]["conclusion"] if row["analysis"] else "공시 분석 미완료로 결론을 보류했어요.")]
        if not recommendation_allowed(row["rating"]):
            blocks.insert(1, "**추천 목록 제외 · 별 3개 미만 또는 별점 미정입니다.**")
        metrics = row["metrics"]
        decision = next((r for r in report['research_input'].get('screening_decisions', [])
                         if r['code'] == code), None)
        if decision and decision['stage'] == 'DETAIL_NOT_TOP10':
            blocks.append("### 최종 목록에서 빠진 이유\n" + safe_text(decision['reason'], 400))
        if metrics:
            price_label = "교차 확인 완료" if row["price_verified"] else "교차 확인 전 · 잠정값"
            blocks.append("### 가격과 최근 움직임\n"
                          f"- **종가 {metrics['close']:,.0f}원** · {metrics['basis_date']} 기준\n"
                          f"- 1거래일 **{metrics['return_1d_pct']:+.2f}%** · "
                          f"5거래일 **{metrics['return_5d_pct']:+.2f}%** · "
                          f"20거래일 **{metrics['return_20d_pct']:+.2f}%**\n"
                          f"- 20일 평균 대비 **{metrics['sma20_distance_pct']:+.2f}%**\n"
                          f"- 가격 신뢰도: **{price_label}**")
        else:
            blocks.append("### 가격과 최근 움직임\n가격 이력이 부족해 계산을 보류했어요.")
        analysis = row["analysis"]
        if analysis:
            blocks.append("### 확인한 사실\n" + "\n".join(f"- {fact}" for fact in analysis["facts"]))
            blocks.append("### 실적에 미치는 영향 · 해석\n" + analysis["impact"]
                          + "\n- **재무 확인:** " + analysis["financial_read"])
            blocks.append("### 이미 가격에 반영됐을까?\n" + analysis["priced_in"])
        else:
            blocks.append("### 공시 분석 결과\n분석을 완료하지 못해 판단을 보류했어요.")
        plan = row["entry_plan"]
        if "entry_low" in plan:
            label = "조건 충족 시 검토" if plan["status"] == "CONDITIONAL" else "현재 진입 대기"
            blocks.append("### 얼마에 살지 · 조건부 가격 계획\n"
                          f"**{label}** · {plan['basis_date']}까지 완료된 일봉 기준\n"
                          f"- **검토 구간: {plan['entry_low']:,.0f}~{plan['entry_high']:,.0f}원**\n"
                          f"- **추격하지 않을 상한: {plan['no_chase_above']:,.0f}원**\n"
                          f"- **손절 검토선: {plan['stop']:,.0f}원** · 상단 진입 시 약 {plan['loss_to_stop_pct']:.1f}% 가격 하락\n"
                          f"- **1차 저항/익절 검토: {plan['target']:,.0f}원** · 비용 가정 후 손익비 {plan['reward_risk_after_cost']:.2f}\n"
                          f"- **지금 행동:** {safe_text(plan['reason'], 250)}\n"
                          + ("- **추가 대기 사유:** " + " / ".join(plan['additional_reasons']) + "\n" if plan.get('additional_reasons') else "")
                          + "- **진입 확인:** 최근 완료된 5분봉이 구간 하단을 지키고 상승 마감하며 현재 호가도 구간 안일 때. 장중 조회에서 확인합니다.\n"
                          f"- 계산 근거: 20일 평균 {plan['sma20']:,.0f}원 · 14일 변동폭(ATR) {plan['atr14']:,.0f}원 · 10일 저가 {plan['low10']:,.0f}원\n"
                          f"- 계산: {plan['formula']}\n"
                          "-# 시험 기준·성과 미검증. 적정가나 목표 도달 예측이 아닙니다. 갭 하락 시 손절선보다 큰 손실 가능.\n"
                          f"-# {plan['price_check']}")
        elif any(s.get('entry_prices') for s in report['research_input']['stocks'] if s['code'] == code):
            blocks.append("### 조건부 가격 계획\n" + safe_text(plan['reason'], 240))
        entry = row["entry_range"]
        if entry:
            blocks.append("### 기업가치 기준 검토 범위\n"
                          f"**{entry['low']:,.0f}~{entry['high']:,.0f}원** · 가정 기반 범위\n"
                          f"- 계산: {entry['formula']}\n"
                          f"- 가정: {safe_text(entry['assumptions'], 240)}\n"
                          "-# 보수적 평가액에서 20~30% 할인한 시험 기준 · 주문 가격 아님")
        else:
            blocks.append("### 기업가치 기준 검토 범위\n"
                          "**매수 검토 범위: 미산정 · 매수 판단 보류**\n"
                          "가격 교차 확인·재무·가치평가 등 필수 검토가 남아 기업가치에 따른 적정가는 아직 미산정입니다. "
                          "전일 종가를 매수 가격으로 사용하라는 뜻은 아닙니다.\n"
                          f"- 지금 호가·예상 금액 확인: `/매수검토 종목코드:{code} 수량:1`\n"
                          "- 지정가를 생략하면 가격 계획 상한과 최신 매도호가를 비교합니다. 계획이 없으면 호가 참고값만 표시하며 모의 주문만 가능합니다.")
        blocks.append("### 위험과 판단 철회\n"
                      f"- **주요 위험:** {analysis['risk'] if analysis else row['risk_note']}\n"
                      f"- **이 경우 다시 판단:** {analysis['invalidation'] if analysis else row['invalidation']}")
        if analysis:
            blocks.append("### 다음 판단 기준\n" + analysis["next_check"])
        automatic = row.get('observation_score')
        if automatic:
            blocks.append(f"### ⭐ 별점 계산 · {automatic['score']}/100점\n"
                          f"- 평가자료 충족 {automatic['coverage']}/100 · 미확인 항목은 가점 없음\n"
                          f"- 진입 평가 **{automatic['entry_score']}/20점** · 4개 항목에 부분점수 부여\n"
                          + "\n".join(f"- {i['name']}: **{i['score']}/{i['max']}점** · "
                                      + (safe_text(i['reason'], 130) if i['known'] else '자료 미확인')
                                      for i in automatic['items']))
            blocks.append("### 별점 제한과 재무 기준\n"
                          + "\n".join('- ' + c for c in automatic['caps'])
                          + '\n- 재무 기준: ' + (automatic['financials']['period'] or '기간 확인 불가')
                          + '\n- 평가 기준: ' + automatic['version']
                          + '\n- 관찰 우선순위이며 적정가·상승 확률·매수 승인이 아닙니다.')
        if row["missing"]:
            heading = "매수 판단에 남은 검토" if automatic else "별점이 미정인 이유"
            labels = {"재무·현금흐름": "재무 주석·일회성 이익 등 심층 검토",
                      "신규 호재 원문 확인": "호재의 실제 실적 기여·지속성 검증",
                      "악재·거래위험 검토": "수집 자료 밖의 위험과 추가 거래위험 검토"} if automatic else {}
            blocks.append(f"### {heading}\n" + "\n".join(f"- {labels.get(item, item)}" for item in row["missing"]))
        elif not automatic:
            blocks.append(f"### 별점 근거 · {row['score']}/100점\n"
                          + "\n".join(f"- {key}: **{value}점**" for key, value in row["score_breakdown"].items())
                          + ("\n" + "\n".join(f"- {cap}" for cap in row["caps"]) if row["caps"] else ""))
        blocks.append("-# 별점은 시험 평가이며 상승 확률이 아닙니다. 관찰 기간 20거래일.\n"
                      "-# 주문·예약 상태는 `/상태` · 목록으로: `/브리핑`")
    else:
        recommended, observations = report["recommended"], report["observations"]
        priority = {"우선 관찰": 0, "중장기 관찰": 1, "관찰": 2, "관망": 3, "추천 제외": 4}
        observations = sorted(observations, key=lambda row: priority.get(
            row["analysis"]["action"] if row["analysis"] else "관찰", 2))
        conclusion = (f"시험 추천 조건 충족 **{len(recommended)}개** · 그 외 검토 **{len(observations)}개**"
                      if recommended else "**별 3개 이상 관찰 종목만 표시합니다.** 종목별 분석 결론을 확인하세요."
                      if observations else "**별 3개 이상 조건을 충족한 종목이 없습니다.**")
        blocks = ["## 🇰🇷 국내주식 브리핑\n" + f"-# {timing}",
                  f"> **오늘의 결론**\n> {conclusion}",
                  f"전체 목록 **{report['universe_size']:,}개 중 {report['evaluated_count']}개** 자료 검토\n"
                  f"추천 조건 충족 {len(recommended)}개 · 그 외 검토 {len(observations)}개\n"
                  "-# 전체 시장 분석이 완료된 결과는 아닙니다."]
        blocks.append("추천·관찰 목록은 **별 3개 이상**만 표시합니다. 별점 미정과 3개 미만은 제외합니다.")
        coverage = report["research_input"].get("discovery_summary")
        if coverage:
            blocks[2] = safe_text(coverage, 500)
        market_analysis = report["research_input"].get("market_analysis")
        if market_analysis:
            sources = market_analysis.get("sources", [])
            if sources and all(source_available(s, instant(report["decision_at"]))
                               and instant(s["published_at"]) <= instant(report["information_cutoff"]) for s in sources):
                blocks.append("### 시장·정책에서 확인한 점\n" + safe_text(market_analysis.get("summary", ""), 350))
        for row in recommended + observations:
            market = "코스피" if row["market"] == "KOSPI" else "코스닥"
            label = "시험 추천" if row["eligible"] else row["analysis"]["action"] if row["analysis"] else "관찰"
            lines = [f"### {row['name']} · `{row['code']}`",
                     f"{market} · **{label}**", f"**{rating_text(row)}**"]
            if row.get('observation_score'):
                automatic = row['observation_score']
                lines.append(f"- **진입 평가 {automatic['entry_score']}/20** · 평가자료 충족 {automatic['coverage']}/100")
            analysis = row["analysis"]
            if analysis:
                lines.append(f"- **결론 — {analysis['action']}:** {analysis['conclusion']}")
                lines.append(f"- **분석 근거:** {analysis['facts'][0]}")
            else:
                lines.append("- **판단 보류:** 공시 분석을 완료하지 못했어요.")
            metric = row["metrics"]
            if metric:
                suffix = " · 잠정값" if not row["price_verified"] else ""
                lines += [f"- **종가 {metric['close']:,.0f}원** · {metric['basis_date'][5:]}{suffix}",
                          f"- 5거래일 **{metric['return_5d_pct']:+.1f}%** · "
                          f"20거래일 **{metric['return_20d_pct']:+.1f}%**"]
            else:
                lines.append("- **가격:** 이력 부족 · 판단 보류")
            lines.append(f"- **주의:** {safe_text(analysis['risk'] if analysis else row['risk_note'], 150)}")
            if metric and (metric["return_5d_pct"] >= 15 or metric["return_20d_pct"] >= 30):
                lines.append("- **이미 급등:** 재료 선반영 여부부터 확인")
            if row["entry_range"]:
                entry = row["entry_range"]
                lines.append(f"- **검토 범위:** {entry['low']:,.0f}~{entry['high']:,.0f}원 · 가정 기반")
            else:
                plan = row["entry_plan"]
                if "entry_low" in plan:
                    label = "조건부 검토" if plan["status"] == "CONDITIONAL" else "진입 대기"
                    lines += [f"- **가격 계획 · {label}: {plan['entry_low']:,.0f}~{plan['entry_high']:,.0f}원**",
                              f"- **상한 {plan['no_chase_above']:,.0f}원 · 손절 {plan['stop']:,.0f}원 · 1차 저항 {plan['target']:,.0f}원**",
                              f"- **조건:** {safe_text(plan['reason'], 130)}"]
                else:
                    lines.append("- **매수가 판단: 보류** · " + safe_text(plan["reason"], 130))
            if analysis:
                lines.append(f"- **매수 전 확인:** {safe_text(analysis['next_check'], 100)}")
            blocks.append("\n".join(lines))
        notes = ["### 읽는 기준", "- **잠정값:** 가격 출처 간 일치 여부를 확인 중입니다.",
                 "- **⚪ 별점 미정:** 점수 계산에 필요한 평가자료가 미완성입니다. 낮은 점수나 0점을 뜻하지 않습니다. 종목 상세에 미완료 항목을 표시합니다.",
                 "- **⭐ 관찰 우선순위:** 재료·재무·선반영·진입 평가·위험·유동성의 시험 점수. 진입 평가는 4개 항목의 부분점수이며, 진입 대기만으로 별점 상한을 씌우지 않습니다. 중대한 위험·자료 부족의 상한은 유지합니다.",
                 "- **실제 매수 조건:** 별점과 별도로 확인합니다. 별점이 높아져도 대기 상태의 주문은 차단됩니다."]
        if report["shortfall"]:
            notes.append(f"- 추천 목표 5개까지 **{report['shortfall']}개 부족** · 관찰은 추천에 포함하지 않아요.")
        notes += ["- 별점은 시험 평가이며 상승 확률이 아닙니다."]
        notes += ["- **가격 계획:** 완료 일봉의 평균·변동폭·지지/저항으로 계산한 시험 기준. 가치평가와 수익성 검증은 미완료입니다.",
                  "- `/매수검토`에 종목코드·수량만 입력하면 계획 구간과 현재 호가·진입 조건을 함께 확인해요."]
        blocks.append("\n".join(notes))
        if recommended or observations:
            first = (recommended + observations)[0]["code"]
            blocks.append(f"**근거·매수 범위·판단 철회 조건 보기**\n`/브리핑 종목코드:{first}`\n"
                          "-# 주문·예약 상태는 `/상태`")
    content = "\n\n".join(blocks)
    split_discord_markdown(content)  # Validate each section before any response is sent.
    return content
