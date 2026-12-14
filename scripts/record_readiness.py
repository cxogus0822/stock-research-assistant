"""Record verified test evidence and a non-sensitive local runtime snapshot."""

import argparse
import json
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

from backend.app.domain import iso, utcnow
from backend.app.forward_validation import digest

PROJECT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junit", type=Path, required=True)
    parser.add_argument("--automation-status", choices=("ACTIVE", "PAUSED", "NOT_CONFIGURED"))
    args = parser.parse_args()
    root = PROJECT / "data/research-forward"
    path = root / "engineering.json"
    result = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    evidence = args.junit.read_bytes()
    cases = list(ET.fromstring(evidence).iter("testcase"))
    failures = [c for c in cases if any(c.find(k) is not None for k in ("failure", "error"))]
    skipped = [c for c in cases if c.find("skipped") is not None]
    if failures:
        raise ValueError("TESTS_FAILED_NO_GREEN_STATUS")
    if not cases or len(cases) == len(skipped):
        raise ValueError("NO_PASSED_TEST_EVIDENCE")
    result.update(
        tests_passed=len(cases) - len(skipped),
        test_failures=len(failures),
        verified_at=iso(datetime.fromtimestamp(args.junit.stat().st_mtime, timezone.utc)),
        evidence=str(args.junit),
        evidence_sha256=digest(evidence),
        checks=[
            "모의매매 전용 경로의 실거래 실행자·주문 전송 차단, 다른 장부로 시작 거부",
            "실제 모의 체결 호가·수수료·체결 뒤 자산으로 매수 수량 재제한",
            "잔량 없는 호가 무효화, 실제 체결 없는 연결 관찰과 운용 성과 구분",
            "평가 시점·코드·프로토콜·원본 고정, 최종 판단 한 번만 보존",
            "부분 체결·재시작·재연결·만료 합성 검사에서 잔여 수량·현금·수수료 보존",
            "신호 연구의 원본·선택·결과·CSV 보존, 이전 시각의 분봉에 미래 준비값 사용 차단",
            "같은 시세 복사본에서 도착 순서·직전 호가 시간 조건·중복 프레임 검사",
            "네트워크·계좌·운영 DB와 분리한 가상 1주 청산, 이후 체결만 허용하는 순서 검사",
            "복사본·고정 가정·코드·결과를 보존하고 검증 성공 후에만 최신 진단 공개",
            "실제 도착한 시세 메시지를 별도 기록, 대기열·저장 실패가 시세 처리에 전파되지 않음",
            "시세 기록의 종료 시각·용량 한도·개인 주문 제외·파일 연쇄 검증 확인",
            "현금 우선 비교도 실행별 원본·선택·결과를 보존, 기존 결과와 수치 일치 확인",
            "누락된 실제 분봉만 원자적으로 복구, 과거 신호·주문 재실행 방지, 기존 시세 충돌 거부",
            "분봉 복구 후 새 완료 봉까지 전략 판단 대기, 청산 전송 직전 재확인, 보호 청산 유지",
            "분봉 페이지 조회 횟수·재시도 간격 제한, 중복 충돌·커서 순환 중단",
            "웹·엔진 동시 시작의 DB 잠금 경합 복구, 지속 잠금·파일 손상은 실패로 구분",
            "당일 분봉 누락 시 신규 매수와 대기 매수 제한, 보호 매도는 계속 처리",
            "수신 체결가에서 모의 손절·추적 청산 의도 보존, 이후 유효한 체결에서만 실행",
            "가격 급변 격리와 새 REST 분봉·후속 호가·체결을 통한 복구 조건 검증",
            "연구 실행별 원본·코드·결과 보존과 성공한 실행의 무결성 확인",
            "주문 없이 읽기 전용 시세 관찰 기록·수신 시각·누락 표본 보존",
            "강제 종료 뒤 재시작해도 모의매매 자동 재개 차단·부분 체결과 청산 의도 보존",
            "형식이 잘못된 호가 수신 시 이전 호가 무효화·대기 매수 취소",
            "주문 변경 이력 보존·동일 저장 중복 제외·실패 시 상태와 이력 함께 취소",
            "오래된 호가·잘못된 호가로 모의 체결하지 않음",
            "새 시세가 없어도 주문 만료와 마감 청산 필요 여부 확인",
            "연결 중단·재시작 후 청산 의도를 보존",
            "비동기 작업이 실패하면 신규 진입 중지와 실패 상태 표시",
            "장중 손절 접촉·시가 갭·부분 체결 연구 모드 검증",
            "원본 시세와 수신 시각 보관, 사전등록·코드 변경 감지 검증",
            "원문·요청·수신 기록의 해시와 재계산 결과 대조, 확인되지 않은 가격 기준의 전략 실행 차단",
            "토스 비수정주가 원문 보존과 분봉 종료 시각·미완성 일봉 제외를 가짜 API로 검증",
            "토스 페이지 연결·중복 원본 충돌·달력별 전체 봉 확인과 원문 보관본 재계산 검증",
            "공개 기업행사 당일 목록·발행사 분배금의 종목 구분·캐시 시각을 원문에서 검증",
            "당일 기업행사 교차 대조·유효기한·원본 재파싱과 비인증 공개 수집 오류 차단",
            "비수정주가 14개 완료 세션·직전 일봉·당일 행사 원본을 불변 입력에 연결하고 재로딩 시 재계산",
            "만료된 과거 입력의 장부 검증과 현재 진입 허용을 구분하고 갱신 실패·당일 사건 변경 후 진입 차단",
            "알림 준비·디스코드 수동 기능에 명시적 공유 인증 객체를 전달하며 기존 기본 경로 유지",
            "NoiseArea 전용 100만원 프로필 설정 고정과 명시적 원본·읽기 전용 클라이언트 없는 실행 차단",
            "실 SQLite에서 원본 입력·행사·분봉·모의 체결 원자 저장, 보호 SELL 재시작 및 저장 오류 전체 rollback",
            "별도 Noise 시세 소비자에서 원본 분봉·후속 체결만 처리하고 기존 adjusted/replay 경로 차단",
            "최초 모의 자금·근거·수명 기록을 함께 저장하고 작업·클라이언트 종료 및 최종 검증 후 CLEAN 기록",
            "명시적 공유 인증 CLI·발송 분기 분리와 Discord 작업 정리 후 소유권 종료 검증",
            "CLEAN 사이 거래일 전환에서 자금·체결·이전 원본·부팅 기록 보존과 과거 신호 재사용 차단",
            "반복 종료 신호의 정리 보호·로컬 guardian 소유권 준비 검사·미설치 서비스 설정 검증",
            "원문 수집·당일 입력·초기화·전환·PAPER 실행 CLI의 명시적 공유 연결 및 실패 시 정리 검증",
            "종료 신호 뒤 생산 작업·저장 스레드의 완전 정리와 BUY 취소·보호 SELL 잔량 보존",
            "Noise 정규장 시세 기록의 종료·파일 봉인 재검증과 관측 누락·용량 초과 구분",
            "지속 수집의 반환 원문·수신 기록·archive ID 보존, 한도 사전 예약과 반복 취소 후 정리 검증",
        ],
        remaining=[
            "사전등록한 새 120거래일 관찰과 고정 종료 시점 평가, 기존 기간은 진단용으로 보존",
            "공유 인증 전환 이후 장중 시세와 기존 알림 준비의 동시 운용 관측",
            "확보한 토스 원본과 장중 당일 행사 입력에서 지속 PAPER 장부까지 운영 연결",
            "capture 반환 전 HTTP/JSON 실패 본문과 종료 후 독립 원문 재검증의 보관 한계 검토",
            "초기 100만원 기준 단일 모의 장부로 최소 10거래일 연속 운용 확인",
            "합성 부분 체결 검사를 넘어 실제 시세의 다수 수량·전체 전략·연속 모의 운용 확인",
            "실제 장중 누락·재연결에서 분봉 복구와 새 분봉 이후 판단 재개 관찰",
            "장기 1분 자료 확보와 다른 연구 명령의 실행별 보존 확장",
        ],
    )
    try:
        with urlopen("http://127.0.0.1:8000/api/state", timeout=4) as response:
            state = json.load(response)
        result["runtime"] = {
            k: state.get(k)
            for k in (
                "engine_online",
                "worker_status",
                "source",
                "last_block",
                "paused",
                "ws_status",
                "toss_status",
                "reconciled",
                "last_tick",
                "tick_age",
            )
        }
        result["runtime"]["live_armed"] = state.get("live", {}).get("armed")
        journal = state.get("market_journal") or {}
        result["runtime"]["market_journal"] = {
            key: journal.get(key)
            for key in (
                "status",
                "reason",
                "started_at",
                "deadline",
                "last_received_at",
                "events",
                "messages",
                "statuses",
                "rejected",
                "bytes",
                "max_bytes",
                "sealed",
                "market_feed_complete",
                "execution_verified",
                "callback_capture",
            )
        }
        result["runtime"]["observed_at"] = iso(utcnow())
        known = [
            x["message"]
            for x in state.get("logs", [])
            if x.get("category") == "ERROR"
            and str(x.get("message", "")).startswith(("AUTH_HTTP_", "API_HTTP_"))
        ]
        connected = state.get("ws_status") == "CONNECTED" and state.get("reconciled") is True
        if known and not connected:
            result["runtime"]["broker_error"] = known[-1]
            result["remaining"].insert(0, "토스 시세 연결 오류 확인: " + known[-1])
    except Exception:
        result["runtime"] = dict(
            engine_online=None, source="toss", live_armed=None, status="UNAVAILABLE",
            observed_at=iso(utcnow()), last_block="로컬 API 연결 확인 필요"
        )
    if args.automation_status:
        result["automation"] = dict(
            id="soxl-tqqq",
            status=args.automation_status,
            verified_at=iso(utcnow()),
        )
    automation = result.get("automation") or {}
    # Preserve the last tool-verified status when refreshing test/runtime evidence.
    # A paused schedule must never inherit the old six-hour display text.
    if automation.get("status") == "PAUSED":
        automation.update(mode="manual", schedule="이전 Codex 예약은 마지막 확인 당시 중지 · 공개 자료 수집 타이머와 별개")
    elif automation.get("status") == "ACTIVE":
        automation.update(mode="scheduled", schedule="6시간마다 이 대화에서 계속 진행")
    elif automation.get("status") == "NOT_CONFIGURED":
        automation.update(mode="manual", schedule="자동 예약 없음 · 작업 요청 시 진행")
    if automation:
        result["automation"] = automation
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps({k: result[k] for k in ("tests_passed", "test_failures", "runtime")}, ensure_ascii=False)
    )


if __name__ == "__main__":
    main()
