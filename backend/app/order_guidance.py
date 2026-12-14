"""Advisory research text for user-confirmed orders; never an execution gate."""

from backend.app.discord_commands import read_json
from backend.app.korean_research import KST, build_research_report, instant, safe_text


def research_row(directory, code, now):
    try:
        stored = read_json(directory / "briefing.json", 30_000_000)
        report = build_research_report(stored["research_input"])
        if report["as_of"] != now.astimezone(KST).date().isoformat() or instant(report["decision_at"]) > now:
            return None
        return next((r for r in report["all_rows"] if r["code"] == code), None)
    except (OSError, ValueError, TypeError, KeyError):
        return None


def price_guidance(directory, code, *, now, reference):
    guidance = "매수 추천 가격은 아직 미산정입니다. 아래 호가는 현재 매도자가 제시한 가격이며 적정 매수가를 뜻하지 않습니다."
    row = research_row(directory, code, now)
    if row:
        entry = row["entry_range"]
        if entry:
            position = "범위 안" if entry["low"] <= float(reference) <= entry["high"] else "범위 밖 · 재검토 필요"
            guidance = (f"브리핑의 가정 기반 검토 범위 {entry['low']:,.0f}~{entry['high']:,.0f}원. "
                        f"입력/참고 지정가는 {position}. 확정 매수 추천은 아닙니다.")
        plan = row["entry_plan"]
        if "entry_low" in plan:
            guidance = (f"**진입 검토 {plan['entry_low']:,.0f}~{plan['entry_high']:,.0f}원** · "
                        f"상한 {plan['no_chase_above']:,.0f}원\n"
                        f"- 손절 검토 {plan['stop']:,.0f}원 · 1차 저항 {plan['target']:,.0f}원\n"
                        f"- 지금 판단: {safe_text(plan['reason'], 180)}\n"
                        "- 평균 가격·변동폭 기반 시험 계획이며 적정가·수익 보장이 아닙니다.")
        if row.get("analysis"):
            guidance += "\n- 브리핑 판단: " + safe_text(row["analysis"]["action"], 30)
            guidance += "\n- 다음 판단 조건: " + safe_text(row["analysis"]["next_check"], 180)
    return guidance
