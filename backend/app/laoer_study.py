"""Fixed, isolated comparisons of long-horizon research implementations."""

from datetime import date, timedelta

from backend.app.long_horizon import SOURCES, Hold, InfiniteV4, ValueRebalancing, complete_days, simulate

CASES = {
    "v4_20": ("무한매수 V4.0 · 20분할", lambda: InfiniteV4(20)),
    "v4_40": ("무한매수 V4.0 · 40분할", lambda: InfiniteV4(40)),
    "vr_advanced": ("VR 실력공식 · 연구 근사", lambda: ValueRebalancing()),
    "hold90": ("90% 매수 후 보유 · 비교 기준", lambda: Hold()),
    "cash": ("현금 대기", lambda: Hold(0)),
}

NOTES = [
    "무한매수법은 저자 V4.0 일반·리버스 원문과 2026-08-02 소진 기준 수정을 확인했습니다. 체결은 아래 가정에 따른 근사입니다.",
    "VR은 저자 공개 영상 1분 2초에서 실력공식과 변수 정의를 직접 대조했습니다. 2026년 7기 안내도 기존 VR 기준을 따릅니다. 최신 공개 자료 기준이며 체결·초기 자금 설정은 연구 가정입니다.",
    "VR 연구식: 다음 V = V + 현금/G + (주식평가액−V)/(2√G). 초기 주식 목표 90%, G=10, ±15% 밴드, 14일 주기, 회차 시작 현금의 50%까지만 추가 매수. 추가 입금 없음. 설정은 연구 가정입니다.",
    "VR 원전 대상은 TQQQ이며 SOXL 적용은 별도 실험입니다. V는 주식 목표 평가액이고, 매매는 밴드 안쪽까지만 조정합니다.",
    "두 종목은 각각 같은 자금으로 독립 시험합니다. 수익을 합산하거나 실제 환전·주문하지 않습니다. 달러 손익이며 환전 비용·환율 변동·세금·이자는 제외합니다.",
    "첫날은 이전 종가 확보에만 사용합니다. 매매는 다음 거래일부터 시작하며 매일 주문은 이전 종가 시점 정보로만 정합니다.",
    "정규장 1분 종가로 지정가를 엄격히 통과할 때 체결합니다. LOC/MOC는 마지막 1분 종가로 근사합니다. 실제 종가 경매·시간외 체결·주문 지연은 재현하지 못합니다.",
    "V4 원전 지정가 매도는 시간외에도 유효하지만 이 자료에는 시간외 시세가 없습니다. 하단 주문은 정수 주식·센트 가격·수수료 여유·최대 100단계로 근사합니다. 일부만 체결된 종가 주문은 결과 산출을 중단합니다.",
    "주식을 장 마감 뒤에도 보유합니다. 단타의 20% 비중 제한·당일 청산·고정 손절을 적용하지 않습니다. 급락과 현금 소진 손실을 피한다는 보장은 없습니다.",
    "20거래일 미만의 매매 결과로 장기 전략의 우열을 결정하지 않습니다. 이미 검토한 데이터이며 독립적인 새 검증이 아닙니다. 운영 전략은 자동 변경하지 않습니다.",
]


def compare_laoer(bars, config, include_details=False):
    days = {s: complete_days(bars, s) for s in ("SOXL", "TQQQ")}
    dates = [d for d, _ in days["SOXL"]]
    if dates != [d for d, _ in days["TQQQ"]]:
        raise ValueError("SYMBOL_SESSIONS_MUST_MATCH")
    if len(dates) < 3:
        raise ValueError("AT_LEAST_THREE_COMPLETE_SESSIONS_REQUIRED")
    periods = {"full": list(range(len(dates)))}
    # Last completed calendar week strictly before the final date's Monday.
    last = date.fromisoformat(dates[-1])
    monday = last - timedelta(days=last.weekday())
    week = [i for i, d in enumerate(dates) if monday - timedelta(days=7) <= date.fromisoformat(d) < monday]
    if week and week[0] > 0:
        periods["week"] = [week[0] - 1, *week]
    rows, details = [], {}
    stress = config.model_copy(update={"buy_commission": config.buy_commission * 2,
                                       "sell_commission": config.sell_commission * 2, "slippage_bps": 5})
    for period, indices in periods.items():
        for symbol in days:
            xs = [days[symbol][i] for i in indices]
            for key, (label, factory) in CASES.items():
                result = simulate(xs, config, symbol, factory())
                stressed = simulate(xs, stress, symbol, factory())
                row = {k: v for k, v in result.items() if k not in ("curve", "fills", "states")}
                row.update(id=key, label=label, period=period, stress_net_pnl=stressed["net_pnl"],
                           blocked_days=sum(bool(x["block"]) for x in result["states"]),
                           last_block=result["states"][-1]["block"])
                rows.append(row)
                if include_details:
                    details[f"{period}-{symbol}-{key}"] = result
    study = {"checked_at": "2026-09-22", "capital_usd": config.initial_capital,
             "versions": {"infinite": "V4.0 + 2026-08-02 수정", "vr": "VR 실력공식 · 원식 확인 / 체결 근사"},
             "periods": {p: {"warmup": dates[ix[0]], "start": dates[ix[1]], "end": dates[ix[-1]],
                              "sessions": len(ix) - 1} for p, ix in periods.items()},
             "rows": rows, "notes": NOTES, "sources": SOURCES,
             "costs": {k: getattr(config, k) for k in ("buy_commission", "sell_commission", "sec_fee",
                       "other_fees_per_share", "other_fees_cap", "slippage_bps", "spread_bps", "participation_rate")},
             "warning": "장기 전략의 작동 확인용입니다. 높은 수익률만으로 운용 후보를 선정하지 않습니다."}
    result = {"source": "imported", "laoer_comparison": study}
    if include_details:
        result["details"] = details
    return result
