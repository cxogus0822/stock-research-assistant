"""Broad filing triage; discovery candidates are never automatic recommendations."""

from datetime import datetime, time

from backend.app.korean_research import KST, instant

CATALYST_TERMS = (
    "공급계약", "실적", "현금ㆍ현물배당결정", "주식소각", "주식 소각", "자기주식취득결정",
    "자기주식취득신탁계약체결", "시설투자", "유형자산취득", "타법인주식및출자증권취득",
    "타법인주식및출자증권양수", "투자판단", "수시공시의무", "기업가치제고", "기업가치 제고",
    "임상", "허가", "특허",
)
RISK_TERMS = ("유상증자", "전환사채", "신주인수권", "소송", "횡령", "배임", "거래정지", "관리종목", "감사",
              "채무보증", "채무인수", "금전대여", "담보제공", "부도", "회생", "파산", "상장폐지",
              "불성실공시", "최대주주변경", "유형자산처분", "영업정지", "생산중단", "해지")


def discover_filings(leads, *, information_cutoff):
    cutoff = instant(information_cutoff)
    included, withheld, seen = [], [], set()
    for source in leads:
        if source.get("market") not in ("KOSPI", "KOSDAQ"):
            continue
        row = dict(source)
        receipt = row["rcept_no"]
        if receipt in seen:
            raise ValueError("DUPLICATE_DISCOVERY_RECEIPT")
        seen.add(receipt)
        day = datetime.strptime(row["published_date"], "%Y%m%d").date()
        if row.get("published_at"):
            published = instant(row["published_at"])
            if published.date() != day:
                raise ValueError("PUBLICATION_DATE_MISMATCH")
        elif day < cutoff.date():
            # A date-only prior-day filing was public by day end, not necessarily
            # at midnight. Never infer publication time from receipt-number prefix.
            published = datetime.combine(day, time.max, tzinfo=KST)
            row["timestamp_precision"] = "DATE_ONLY_UPPER_BOUND"
        else:
            withheld.append({**row, "reason": "PUBLICATION_TIME_REQUIRED"})
            continue
        if published > cutoff:
            withheld.append({**row, "reason": "AFTER_CUTOFF"})
            continue
        row["published_at"] = published.isoformat()
        title = row["title"]
        row["catalyst_review"] = any(term in title for term in CATALYST_TERMS) and "증권발행실적" not in title
        row["risk_review"] = any(term in title for term in RISK_TERMS)
        included.append(row)
    return {
        "information_cutoff": cutoff.isoformat(), "status": "TITLE_TRIAGE_NOT_BUY_RECOMMENDATIONS",
        "filing_count": len(included), "company_count": len({r["code"] for r in included}),
        "market_counts": {m: sum(r["market"] == m for r in included) for m in ("KOSPI", "KOSDAQ")},
        "candidates": [r for r in included if r["catalyst_review"]],
        "risks": [r for r in included if r["risk_review"]], "all_filings": included,
        "withheld": withheld,
        "limitations": "공시 제목 분류는 원문 분석 전 단계. 뉴스·정책·산업 및 상장 당시 목록 검증은 별도 필요.",
    }
