"""Collect -> select -> read originals/financials -> analyze -> validate -> save.

This module never sends Discord messages or invokes account/order endpoints.
"""

import asyncio
import hashlib
import json
import re
from datetime import date, datetime
from pathlib import Path

from backend.app.analysis_provider import SETTINGS as ANALYSIS_SETTINGS
from backend.app.briefing_ai import ANALYSIS_SCHEMA, BRIEFING_EFFORT, BRIEFING_MODEL, analyze_json
from backend.app.briefing_policy import recommendation_allowed
from backend.app.briefing_runtime import (
    briefing_context,
    error_details,
    gather_completed,
    record_failure,
    record_validation,
)
from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_news import collect_news, company_mentions
from backend.app.korean_research import (
    KST,
    analysis_input_hash,
    build_research_report,
    instant,
    render_research_report,
    render_screening_notice,
    safe_text,
    source_available,
    split_discord_markdown,
)
from backend.app.korean_scoring import assessment_evidence
from backend.app.korean_universe import collect_universe
from backend.app.morning_checkpoint import load_checkpoint, save_checkpoint
from backend.app.morning_screening import screen_all, select_audited, validate_final_decisions
from backend.app.morning_sources import (
    analysis_window,
    collect_discovery,
    enrich_originals,
    filings_in_window,
    market_calendar,
)
from scripts.prepare_korean_research import prepare


def now_kst():
    return datetime.now(KST)


def ready_artifact(day, cutoff, content, *, report=None, state="READY"):
    pages = split_discord_markdown(content)
    if len(pages) > 8:
        raise ValueError("TOO_MANY_BRIEFING_PAGES")
    return {"date": day, "information_cutoff": cutoff, "generated_at": now_kst().isoformat(),
            "status": state, "pages": pages, "report": report,
            "content_sha256": hashlib.sha256(json.dumps(pages, ensure_ascii=False).encode()).hexdigest()}


def screening_notice(day, cutoff, summary, decisions):
    report = {"report_type": "SCREENING_ONLY", "as_of": day, "information_cutoff": cutoff,
              "summary": summary, "screening_decisions": [
                  {k: r[k] for k in ("code", "name", "stage", "reason")} for r in decisions]}
    return ready_artifact(day, cutoff, render_screening_notice(report, today=day), report=report)


def selected_codes(result, scan, *, limit=20):
    codes = result.get("codes")
    allowed = {r["code"] for r in scan["all_filings"]} | set(scan.get("news_codes", []))
    if (not isinstance(codes, list) or len(codes) > limit or any(c not in allowed for c in codes)
            or len(set(codes)) != len(codes)):
        raise ValueError("AI_SELECTION_INVALID")
    return codes


def analysis_packets(packets):
    """Pass core financial accounts without dropping any collected filing original.

    Complete account responses remain in the audit file; this is an explicit
    financial scope, not a claim to audit every financial-statement note.
    """
    accounts = {"ifrs-full_Revenue", "ifrs_Revenue", "dart_OperatingIncomeLoss",
                "ifrs-full_ProfitLoss", "ifrs-full_Assets", "ifrs-full_Liabilities", "ifrs-full_Equity",
                "ifrs-full_CashAndCashEquivalents", "ifrs-full_CurrentAssets", "ifrs-full_CurrentLiabilities",
                "ifrs-full_CashFlowsFromUsedInOperatingActivities", "ifrs-full_CashFlowsFromUsedInInvestingActivities",
                "ifrs-full_CashFlowsFromUsedInFinancingActivities"}
    return [{**p, "financials": [a for a in p["financials"] if a.get("account_id") in accounts],
             "financial_scope": "매출·영업이익·순이익·자산·부채·자본·현금 및 현금흐름 기본 계정만. 전체 주석 감사 아님."}
            for p in packets]


def analysis_prompt(packets, cutoff):
    companies = analysis_packets(packets)
    news = {n["id"]: n for p in packets for n in p.get("news_originals", [])}
    context = {r['source_id']: r for p in packets for r in p.get('market_context_reviews', [])}
    for company in companies:
        company["news_originals"] = [n["id"] for n in company.get("news_originals", [])]
        company.pop('market_context_reviews', None)
    return ("아래 기업 전부의 공시 원문·재무·전일 가격을 읽고 기업별 분석을 작성하라. "
            "이 묶음에서 상위 몇 개만 미리 고르지 마라. 최종 5~10개는 모든 묶음의 검토 후 코드가 비교한다. "
            "모든 입력 기업을 stocks 또는 excluded 중 정확히 한 곳에 넣어라. 누락·중복 금지. "
            "name과 code는 입력 회사명·종목코드 쌍을 그대로 사용하라. "
            "최종 목록 밖 기업도 excluded에 구체적 reason과 실제 읽은 receipts/news_ids를 기록하라. "
            "원문·재무가 부족하면 그 사실을 제외 이유로 명시하고 가치가 없다고 단정하지 마라. "
            "사업 위험이나 자료 부족에 따른 제외는 구체적인 사유를 기록하라. 상승 보장·매수 확정·임의 가격·별점 금지. "
            "entry_plan은 코드로 계산한 시험용 진입·손절·저항 가격이며 적정가나 상승 예측이 아니다. "
            "숫자나 규칙을 임의 변경하지 말고 WAIT/EXCLUDED 상태와 사업 위험을 판단에 반영하라. "
            "market_context_reviews는 앞 단계에서 전체 원문을 읽은 시장 배경·위험 요약이다. 기업 위험 판단에 함께 고려하되 "
            "기업별 원문 증거가 아니므로 이것만으로 수혜·호재 점수를 주거나 news_ids/market_news_ids에 인용하지 마라. "
            "기사 링크를 읽으라고 하지 말고 원문 해석 결과를 제시하라. 각 문자열 350자 이하, facts 1~5개. "
            "receipts는 해당 회사 originals에 있는 실제로 해석한 접수번호만, news_ids는 news_originals의 실제 해석한 원문 ID만. "
            "각 종목에는 둘 중 최소 하나의 원문 참조가 있어야 한다. 뉴스뿐인 종목은 보도 근거 관찰임을 명시. "
            "시장·정책 핵심 해석은 market_summary에 간결히 쓰고 실제 사용한 news_originals의 ID를 market_news_ids로 명시. "
            "market_summary에는 투자 판단에 필요한 시장·정책 결론만 2~3문장으로 쓰고, "
            "시스템 필드명·수집 절차·오류 건수·내부 검증 설명은 넣지 마라. 수집 범위는 별도 표시된다. "
            "기사 문장을 길게 복사하지 말고 결과를 요약하라. 뉴스 근거가 없으면 market_news_ids는 빈 배열. "
            "정책 발표·보도설명·부인과 언론 보도를 구별하라. 정책 예산을 해당 회사 매출로 계산하지 마라. "
            "회사와 직접 연결되는 내용이 없으면 정책 수혜주라고 단정하지 마라. 같은 사건 재전송은 신규 호재로 세지 마라. "
            "재무 계정의 당분기와 누적을 섞지 말고 이익·현금흐름·부채를 읽되 불확실하면 명시하라. "
            "catalyst_assessment는 기업에 직접 연결된 확정 사업 호재 confirmed, 조건부 성과/미확정 계약/임상 진행 conditional, "
            "간접 테마 indirect, 호재 아님 none, 판단 불가 unknown으로 분류하라. 계약 취소·감액·단순 정정은 확정 호재가 아니다. "
            "risk_assessment는 읽은 자료 범위에서 구체적인 위험을 limited/보통 moderate/중대 high/치명적 critical/불명 unknown으로 분류하라. "
            "위험 공시가 없다는 이유만으로 limited를 주지 마라. 두 assessment 모두 reference에 실제 사용한 receipts 또는 news_ids 하나, "
            "excerpt에는 그 원문의 연속된 구절 10~250자를 그대로, reason에는 해당 분류의 이유를 써라. "
            "원문 근거가 없으면 unknown과 빈 reference/excerpt를 사용하라. 별점·점수는 코드가 계산하니 만들지 마라. "
            "현재 가격은 교차 확인 전 잠정값이며 최근 5일 15%/20일 30% 이상 상승은 관망을 우선한다. "
            "위험 공시, 실패한 원문, omitted_originals, 뉴스 수집 누락·가치평가는 한계에 반영. "
            "timestamp_precision=DATE_ONLY_UPPER_BOUND의 23:59 시각은 날짜 끝의 보수적 상한이며 실제 발표 시각이 아니다. "
            "정보 마감 이후 사건이나 모델 기억의 기업 수치를 가져오지 마라. 재료 확실성·영향·선반영·위험으로 "
            "우선 관찰/관찰/관망/추천 제외/중장기 관찰을 구분. 주가 상승 이후 결과를 아는 척하지 마라.\n"
            + json.dumps({"information_cutoff": cutoff, "companies": companies, "news_originals": list(news.values()),
                          "market_context_reviews": list(context.values())}, ensure_ascii=False))


def attach_company_news(packets, news, reviews):
    """Keep every direct original, and share all screened macro context as summaries."""
    context = [r for r in reviews if r['source_id'].startswith('news-') and
               (r['decision'] == 'CONTEXT' or (r['decision'] == 'RISK' and not r['companies']))]
    for packet in packets:
        linked = {r['source_id'] for r in reviews if any(c['code'] == packet['code'] for c in r['companies'])}
        packet['news_originals'] = [n for n in news['articles'] if
            packet['code'] in n.get('company_codes', []) or n['id'] in linked]
        packet['market_context_reviews'] = context


def compile_analysis(response, packets, price_report, *, cutoff, summary):
    stocks, seen = [], set()
    packet_map = {p["code"]: p for p in packets}
    price_map = {s["code"]: s for s in price_report["research_input"]["stocks"]}
    notes = response.get("stocks")
    if not isinstance(notes, list) or not 1 <= len(notes) <= 10:
        raise ValueError("AI_ANALYSIS_COUNT_INVALID")
    reviewed_at = now_kst().isoformat()
    for note in notes:
        code = note.get("code")
        if code in seen or code not in packet_map or code not in price_map:
            raise ValueError("AI_ANALYSIS_UNKNOWN_OR_DUPLICATE_CODE")
        seen.add(code)
        originals = {o["rcept_no"]: o for o in packet_map[code]["originals"]}
        references = note.get("receipts")
        news = {n["id"]: n for n in packet_map[code].get("news_originals", [])}
        news_refs = note.get("news_ids", [])
        if (not isinstance(references, list) or not isinstance(news_refs, list)
                or not (references or news_refs) or any(r not in originals for r in references)
                or any(n not in news for n in news_refs)):
            raise ValueError("AI_ANALYSIS_REFERENCE_INVALID")
        events = [{"url": originals[r]["url"], "title": originals[r]["title"],
                   "published_at": originals[r]["published_at"], "captured_at": originals[r]["captured_at"],
                   "original_sha256": originals[r]["archive_sha256"], "source_type": "primary",
                   "timestamp_precision": originals[r].get("timestamp_precision", "EXACT"),
                   "reviewed": True, "reviewer": "Codex automated original-document analysis",
                   # An automated interpretation alone cannot satisfy the positive-event rating gate.
                   "tone": "unclassified"} for r in references]
        for reference in news_refs:
            article = news[reference]
            if article.get("status") != "ORIGINAL_FETCHED":
                raise ValueError("NEWS_ORIGINAL_REQUIRED")
            if (instant(article["published_at"]) > instant(cutoff) or
                    (article.get("modified_at") and instant(article["modified_at"]) > instant(cutoff))):
                raise ValueError("NEWS_ORIGINAL_AFTER_CUTOFF")
            events.append({"url": article["url"], "title": article["title"], "published_at": article["published_at"],
                "captured_at": article["captured_at"], "original_sha256": article["content_sha256"],
                "source_type": "primary" if article["kind"] == "policy" else "secondary",
                "reviewed": True, "reviewer": "Codex automated public-original analysis", "tone": "unclassified"})
        if any(not source_available(e, instant(reviewed_at)) for e in events):
            raise ValueError("AI_ANALYSIS_SOURCE_TIMESTAMP_INVALID")
        packet = packet_map[code]
        audit_packet = analysis_packets([{**packet, "financials": packet.get("financials", [])}])[0]
        stock = {**price_map[code], "events": events, "invalidation": note["invalidation"], "risk_note": note["risk"],
                 "scoring_evidence": assessment_evidence(note, packet),
                 "automated_financial_evidence": {"accounts": audit_packet["financials"],
                     "period": packet.get("financial_period"), "verified": False},
                 "company_evidence_sha256": hashlib.sha256(json.dumps(packet, sort_keys=True,
                                                                       ensure_ascii=False).encode()).hexdigest()}
        stock["disclosure_analysis"] = {k: v for k, v in note.items() if k not in (
            "code", "receipts", "news_ids", "catalyst_assessment", "risk_assessment")}
        stock["disclosure_analysis"].update(reviewer="Codex automated original-document analysis",
            reviewed_at=reviewed_at, source_urls=[e["url"] for e in events], input_sha256=analysis_input_hash(stock))
        stocks.append(stock)
    bundle = {"schema_version": 2, "decision_at": now_kst().isoformat(), "information_cutoff": cutoff,
              "mode": "LIVE_PUBLICATION_CUTOFF", "universe_size": price_report["universe_size"],
              "selection_method": "BOTH_MARKETS_FILINGS_NEWS_POLICY_ORIGINAL_ANALYSIS",
              "discovery_summary": summary, "stocks": stocks}
    all_news = {a["id"]: a for packet in packets for a in packet.get("news_originals", [])}
    market_refs = response.get("market_news_ids", [])
    if not isinstance(market_refs, list) or any(n not in all_news for n in market_refs):
        raise ValueError("AI_MARKET_NEWS_REFERENCE_INVALID")
    if market_refs:
        if any(not source_available(all_news[n], now_kst()) or instant(all_news[n]["published_at"]) > instant(cutoff)
               or (all_news[n].get("modified_at") and instant(all_news[n]["modified_at"]) > instant(cutoff))
               for n in market_refs):
            raise ValueError("AI_MARKET_NEWS_AFTER_CUTOFF")
        market_text = response.get("market_summary", "")
        if not isinstance(market_text, str) or not market_text.strip() or len(market_text) > 350 or re.search(r"https?://", market_text):
            raise ValueError("AI_MARKET_SUMMARY_INVALID")
        bundle["market_analysis"] = {"summary": safe_text(market_text, 350),
                                     "sources": [{k: v for k, v in all_news[n].items() if k != "text"} for n in market_refs]}
    report = build_research_report(bundle)
    if any(not r["analysis"] for r in report["all_rows"]):
        raise ValueError("AI_ANALYSIS_FIELDS_OR_EVIDENCE_INVALID")
    # Validate every detail before publishing the summary.
    for stock in stocks:
        render_research_report(report, today=report["as_of"], code=stock["code"])
    return report


async def collect_candidate_prices(codes, universe, *, runtime=None):
    """The quote endpoint is bounded per request, not by dropping candidates."""
    reports = []
    for offset in range(0, len(codes), 100):
        reports.append(await prepare({"stocks": [{"code": c, "events": []}
                                                 for c in codes[offset:offset + 100]]}, universe,
                                     **({"runtime": runtime} if runtime is not None else {})))
    return {"universe_size": len(universe["stocks"]),
            "all_rows": [row for report in reports for row in report["all_rows"]],
            "research_input": {"stocks": [stock for report in reports
                                          for stock in report["research_input"]["stocks"]]}}


def analysis_groups(packets, cutoff):
    groups = []
    def add(group):
        if len(analysis_prompt(group, cutoff)) <= 700_000:
            groups.append(group)
        elif len(group) > 1:
            middle = len(group) // 2
            add(group[:middle])
            add(group[middle:])
        else:
            raise ValueError("ANALYSIS_TOO_LARGE_NO_SILENT_TRUNCATION")
    for offset in range(0, len(packets), 8):
        add(packets[offset:offset + 8])
    return groups


async def analyze_all_candidates(packets, prices, universe, directory, *, cutoff, summary, import_legacy=False):
    """Every detailed candidate is resolved before any final top-ten selection."""
    groups = analysis_groups(packets, cutoff)
    slots = asyncio.Semaphore(6)
    expected = [p['code'] for p in packets]
    completed, reused = set(), set()
    def progress(status):
        write_private_json(directory / 'analysis-coverage.json', {
            'status': status, 'expected_codes': expected, 'resolved_codes': sorted(completed),
            'batches': len(groups), 'completed_candidates': len(completed), 'reused_batches': len(reused)})
    write_private_json(directory / 'analysis-coverage.json', {
        'status': 'ANALYZING', 'expected_codes': expected, 'batches': len(groups)})

    async def run(index, group):
        prompt, error = analysis_prompt(group, cutoff), None
        codes = {p['code'] for p in group}
        signature = hashlib.sha256(json.dumps({
            'prompt': prompt, 'schema': ANALYSIS_SCHEMA, 'analysis_profile': ANALYSIS_SETTINGS.profile, 'model': BRIEFING_MODEL, 'effort': BRIEFING_EFFORT,
            'prices': [p for p in prices['research_input']['stocks'] if p['code'] in codes],
            'instructions': (Path(__file__).resolve().parents[2]
                             / 'deploy/briefing-ai-instructions.md').read_text()},
            ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        cache = directory / f'analysis-{index:03d}.json'

        def validate(response):
            validate_final_decisions(response, group, universe)
            return (compile_analysis(response, group, prices, cutoff=cutoff, summary=summary)
                    if response['stocks'] else None)

        prior = []
        if cache.exists():
            saved = read_json(cache)
            if saved.get('input_sha256') == signature:
                prior.append(saved['response'])
        if import_legacy:
            # Explicit incident recovery only: preserve old attempts and recheck
            # their full company partition, references, quotes and price evidence.
            prior += [read_json(p) for p in sorted(directory.glob(f'analysis-{index:03d}-attempt-*.json'), reverse=True)]
        for response in prior:
            try:
                report = validate(response)
            except (ValueError, KeyError, TypeError):
                continue
            write_private_json(cache, {'input_sha256': signature, 'response': response})
            completed.update(codes)
            reused.add(index)
            progress('ANALYZING')
            return response, report
        async with slots:
            for attempt in range(2):
                with briefing_context(stage="company_analysis", batch=f"analysis-{index:03d}"):
                    response = await analyze_json(prompt + (f"\n직전 검증 오류: {error}. 기업별 누락·코드·근거를 수정하라."
                                                           if error else ""), ANALYSIS_SCHEMA, timeout=600)
                write_private_json(directory / f"analysis-{index:03d}-attempt-{attempt + 1}.json", response)
                try:
                    report = validate(response)
                except (ValueError, KeyError, TypeError) as exc:
                    record_validation(directory, f"analysis-{index:03d}", exc, attempt + 1)
                    error = str(exc) if isinstance(exc, ValueError) else 'INVALID_ANALYSIS_STRUCTURE'
                    continue
                write_private_json(cache, {'input_sha256': signature, 'response': response})
                completed.update(codes)
                progress('ANALYZING')
                return response, report
        raise ValueError('FINAL_ANALYSIS_REPAIR_FAILED')

    tasks = [asyncio.create_task(run(i, group)) for i, group in enumerate(groups)]
    try:
        results = await gather_completed(tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        progress('INCOMPLETE')
        raise
    response = {'stocks': [r for result, _ in results for r in result['stocks']],
                'excluded': [r for result, _ in results for r in result['excluded']],
                'market_summary': results[0][0]['market_summary'],
                'market_news_ids': results[0][0]['market_news_ids']}
    validate_final_decisions(response, packets, universe)
    reports = [report for _, report in results if report is not None]
    report = None
    if reports:
        bundle = {**reports[0]['research_input'], 'decision_at': now_kst().isoformat(),
                  'stocks': [stock for r in reports for stock in r['research_input']['stocks']]}
        report = build_research_report(bundle)
    write_private_json(directory / 'analysis-coverage.json', {
        'status': 'COMPLETE', 'expected_codes': expected, 'resolved_codes': expected,
        'batches': len(groups), 'omitted_candidates': 0, 'reused_batches': len(reused)})
    return response, report


async def prepare_morning(root, directory, *, testing=False, runtime=None):
    broker_options = {"runtime": runtime} if runtime is not None else {}
    started = now_kst()
    # A timed-out job can finish after midnight while retaining its original
    # information cutoff and briefing date.
    day = directory.parent.name if re.fullmatch(r"\d{4}-\d{2}-\d{2}", directory.parent.name) else started.date().isoformat()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private_json(directory / "state.json", {"status": "COLLECTING", "started_at": started.isoformat()})
    checkpoint = load_checkpoint(directory, day)
    stage = checkpoint['stage'] if checkpoint else None
    def load(name):
        return read_json(directory / name, 200_000_000)
    if checkpoint:
        cutoff = instant(checkpoint['information_cutoff'])
        if cutoff > started:
            raise ValueError('CHECKPOINT_FUTURE_CUTOFF')
        universe, window, scan, news = (load(n) for n in
            ('universe.json', 'analysis-window.json', 'discovery.json', 'news.json'))
    else:
        pending_cutoff = None
        pending = directory.parent / "preparation-pending.json"
        if pending.exists() and not (directory.parent / "ready.json").exists():
            saved = read_json(pending)
            if saved.get("information_cutoff"):
                pending_cutoff = instant(saved["information_cutoff"])
                if pending_cutoff.date().isoformat() != day or pending_cutoff > now_kst():
                    raise ValueError("PREPARATION_CUTOFF_INVALID")
        if day != started.date().isoformat() and pending_cutoff is None:
            raise ValueError("OLD_PREPARATION_CUTOFF_MISSING")
        calendar = await market_calendar(date.fromisoformat(day), **broker_options)
        write_private_json(directory / "calendar.json", calendar)
        regular = (calendar["today"].get("integrated") or {}).get("regularMarket")
        if not regular:
            return ready_artifact(day, (pending_cutoff or started).isoformat(), f"## 🇰🇷 국내주식 브리핑 · {day}\n\n"
                                  "오늘은 국내 증시 휴장일입니다. 종목 추천은 쉬어갑니다.\n\n-# 실거래 꺼짐", state="HOLIDAY")
        universe = await collect_universe(**broker_options)
        write_private_json(directory / "universe.json", universe)
        cutoff = pending_cutoff or now_kst()
        window = analysis_window(calendar, cutoff)
        write_private_json(directory / "analysis-window.json", window)
        scan = await collect_discovery(root, universe, cutoff, directory, window=window)
        news = await collect_news(root, window)
        for article in news["articles"]:
            article["company_codes"] = company_mentions(article, universe)
        write_private_json(directory / "news.json", news)
        write_private_json(directory / 'discovery.json', scan)
        save_checkpoint(directory, 'SOURCES', cutoff.isoformat())
    fresh = filings_in_window(scan, window)
    period = f"{window['start_date']}~{cutoff.strftime('%m/%d %H:%M')} KST"
    if not fresh and not news["articles"]:
        return ready_artifact(day, cutoff.isoformat(), "## 🇰🇷 국내주식 브리핑\n\n"
                              "새로 확인된 공시·뉴스 원문이 없어 오늘의 후보 선정을 보류합니다.")
    write_private_json(directory / "state.json", {"status": "ANALYZING", "stage": "SOURCE_SCREENING",
                       "started_at": started.isoformat(), "information_cutoff": cutoff.isoformat()})
    if stage in ('SELECTED', 'DETAILS'):
        reviews, selection = load('source-reviews.json')['reviews'], load('selection.json')
    else:
        reviews, records = await screen_all(fresh, news["articles"], universe, directory)
        selection = await select_audited(reviews, records, directory)
        save_checkpoint(directory, 'SELECTED', cutoff.isoformat())
    codes = selection["codes"]
    if not codes:
        write_private_json(directory / "candidate-decisions.json", {"candidates": selection["candidates"]})
        return screening_notice(day, cutoff.isoformat(),
            f"공시 제목 {len(fresh)}건·뉴스 본문 {len(news['articles'])}건 검토. 추가 원문 조사 후보 없음.",
            selection["candidates"])
    if stage == 'DETAILS':
        packets, prices = load('company-evidence.json')['packets'], load('prices.json')
    else:
        write_private_json(directory / "state.json", {"status": "COLLECTING", "stage": "COMPANY_ORIGINALS",
            "started_at": started.isoformat(), "information_cutoff": cutoff.isoformat()})
        packets = await enrich_originals(root, {**scan, "screening_receipts": selection["filing_receipts"]},
                                        codes, cutoff, directory)
        write_private_json(directory / "state.json", {"status": "COLLECTING", "stage": "PRICES",
            "started_at": started.isoformat(), "information_cutoff": cutoff.isoformat()})
        prices = await collect_candidate_prices(codes, universe, **broker_options)
        write_private_json(directory / "prices.json", prices)
        metrics = {r["code"]: r["metrics"] for r in prices["all_rows"]}
        entry_plans = {r["code"]: r["entry_plan"] for r in prices["all_rows"]}
        names = {s["code"]: s["name"] for s in universe["stocks"]}
        attach_company_news(packets, news, reviews)
        for packet in packets:
            packet["name"] = names[packet["code"]]
            packet["metrics"] = metrics[packet["code"]]
            packet["entry_plan"] = entry_plans[packet["code"]]
            packet["news_coverage"] = news["limitations"]
            packet["news_collection_failures"] = [
                {"publisher": s["publisher"], "status": s["status"], "original_failures": s.get("original_failures", 0)}
                for s in news["sources"] if s["status"] != "FETCHED" or s.get("original_failures")]
            packet["news_omitted"] = 0
        write_private_json(directory / "company-evidence.json", {"packets": packets})
        save_checkpoint(directory, 'DETAILS', cutoff.isoformat())
    write_private_json(directory / "state.json", {"status": "ANALYZING", "stage": "COMPANY_ANALYSIS", "started_at": started.isoformat(),
                                                  "information_cutoff": cutoff.isoformat()})
    summary = (f"검토 기간 {period} · 주말·공휴일 포함. "
               f"양 시장 목록 {len(universe['stocks']):,}개 · 기간 내 공시 {len(fresh)}건 확인 · "
               f"뉴스·정책 원문 {len(news['articles'])}건 수집 · 원문·가격 검토 {len(codes)}종목. "
               "공개 피드·저장 자료 범위이며 모든 기사 수집을 보장하지 않음. "
               f"이번 조회 출처 실패 {sum(s['status'] != 'FETCHED' for s in news['sources'])}곳, "
               f"본문 실패 {sum(s.get('original_failures', 0) for s in news['sources'])}건. "
               f"뉴스 본문 {len(news['articles'])}건 전부 분할 검토 · 입력 한도 누락 0건. "
               f"수집 한도 제외 {news['omitted_due_to_limit']}건 · 상세조사 대기 {selection['deferred_count']}종목. "
               f"기업 연결 등 판단 보류 {sum(r['decision'] == 'UNRESOLVED' for r in reviews)}건. "
               "관찰 별점은 원문·재무·가격·위험으로 자동 산정. 조건부 진입·손절은 OHLC 기반 시험 계획이며 가치평가·성과 검증은 별도.")
    response, report = await analyze_all_candidates(packets, prices, universe, directory,
                                                   cutoff=cutoff.isoformat(), summary=summary)
    write_private_json(directory / "analysis.json", response)
    decisions = {r["code"]: {"stage": "BRIEFING", "reason": r["conclusion"]} for r in response["stocks"]}
    decisions.update({r["code"]: {"stage": "DETAIL_EXCLUDED", "reason": r["reason"]} for r in response["excluded"]})
    if report:
        visible = {r['code'] for r in [*report['recommended'], *report['observations']]}
        for row in report['all_rows']:
            if not recommendation_allowed(row['rating']):
                decisions[row['code']] = {'stage': 'DETAIL_EXCLUDED',
                    'reason': '추천 목록 제외: 별 3개 미만 또는 별점 미정.'}
            elif row['code'] not in visible:
                decisions[row['code']] = {'stage': 'DETAIL_NOT_TOP10',
                    'reason': f"전체 후보의 동일 기준 점수·위험 비교 후 최종 10개 밖. "
                              f"총점 {row.get('score', '미정')}/100. {row['analysis']['conclusion']}"}
    candidate_decisions = [{**r, **decisions.get(r["code"], {})} for r in selection["candidates"]]
    write_private_json(directory / "candidate-decisions.json", {"candidates": candidate_decisions})
    if report is None:
        return screening_notice(day, cutoff.isoformat(), summary, candidate_decisions)
    report["research_input"]["screening_decisions"] = [
        {k: r[k] for k in ("code", "name", "stage", "reason")} for r in candidate_decisions]
    report = build_research_report(report["research_input"])
    content = render_research_report(report, today=day)
    if testing:
        content = "**자동 분석·전송 연결 시험 · 정규 아침 브리핑 아님**\n\n" + content
    return ready_artifact(day, cutoff.isoformat(), content, report=report)


async def timed_prepare(root, directory, *, testing=False, runtime=None):
    try:
        # Each attempt is bounded by the service timeout; validated checkpoints
        # let later attempts finish the same research instead of discarding it.
        return await asyncio.wait_for(prepare_morning(root, directory, testing=testing,
            **({"runtime": runtime} if runtime is not None else {})), timeout=1700)
    except Exception as exc:
        prior = read_json(directory / "state.json") if (directory / "state.json").exists() else {}
        write_private_json(directory / "state.json", {"status": "FAILED", "failed_at": now_kst().isoformat(),
            **error_details(exc), "stage": prior.get("stage", prior.get("status")),
            "error_code": "PREPARATION_BUDGET_EXCEEDED" if isinstance(exc, TimeoutError) else error_details(exc)["error_code"],
            "reason": "수집·인증·사용량·분석·검증 중 하나를 완료하지 못했습니다. 과거 자료를 오늘 추천으로 발송하지 않습니다."})
        if not testing:
            record_failure(directory.parent, exc, at=now_kst())
            exc.briefing_recorded = True
        raise
