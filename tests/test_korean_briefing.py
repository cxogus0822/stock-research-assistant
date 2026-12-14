import json
from datetime import date, timedelta

import pytest

from backend.app.korean_briefing import assess_snapshot, evaluate_file, prepare_channel_draft


def snapshot(count=61):
    days = []
    day = date(2026, 9, 28)
    while len(days) < max(61, count):
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    days.reverse()
    bars = [{"date": day.isoformat(), "close": i + 100} for i, day in enumerate(days[-count:])]
    return {"schema_version": 1, "source": {"name": "검증용 자료", "url": "https://example.org/daily"},
            "captured_at": "2026-09-28T19:00:00+09:00", "price_basis": "adjusted",
            "instruments": [{"code": "005930", "name": "검증 종목", "bars": bars}]}


def test_uses_completed_closes_and_keeps_rating_on_hold():
    source = snapshot()
    source["instruments"][0]["bars"].append({"date": "2026-09-29", "close": 999999})
    result = assess_snapshot(source, as_of="2026-09-29")
    row = result["instruments"][0]
    assert row["close"] == 160
    assert row["sma20"] == 150.5
    assert row["sma60"] == 130.5
    assert row["sma20_one_day_rising"] and row["sma60_one_day_rising"]
    assert row["sma20_above_sma60"]
    assert row["rating"] is None and result["overall_status"] == "평가 보류"
    assert len(result["message_preview"]) <= 200


def test_insufficient_or_old_data_does_not_get_technical_signal():
    short = assess_snapshot(snapshot(60), as_of="2026-09-29")["instruments"][0]
    assert short["technical_status"] == "자료 부족 또는 오래됨"
    old = assess_snapshot(snapshot(), as_of="2026-10-10")["instruments"][0]
    assert old["technical_status"] == "자료 부족 또는 오래됨"


def test_intermediate_momentum_is_research_only_and_requires_full_history():
    source = snapshot(253)
    result = assess_snapshot(source, as_of="2026-09-29")
    row = result["instruments"][0]
    assert row["intermediate_12_to_6m_return_pct"] == round((226 / 100 - 1) * 100, 2)
    assert result["post_move_diagnostic"] == ["005930"]
    assert result["pre_move_candidates"] == []
    assert row["rating"] is None and result["overall_status"] == "평가 보류"
    assert assess_snapshot(snapshot(252), as_of="2026-09-29")["post_move_diagnostic"] == []


def test_recent_negative_lead_holds_technical_watchlist_without_claiming_verification():
    source = snapshot(253)
    source["events"] = [{"code": "005930", "tone": "negative", "title": "검토할 공시",
                         "url": "https://dart.fss.or.kr/example", "published_at": "2026-09-28T18:00:00+09:00"}]
    result = assess_snapshot(source, as_of="2026-09-29")
    assert result["post_move_diagnostic"] == []
    assert result["instruments"][0]["recent_negative_lead"] is True
    assert result["instruments"][0]["event_leads"][0]["verification"] == "원문 내용 미확인"
    assert result["instruments"][0]["rating"] is None


def test_old_positive_lead_does_not_become_new_catalyst():
    source = snapshot(253)
    source["events"] = [{"code": "005930", "tone": "positive", "title": "과거 기사",
                         "url": "https://example.org/old", "published_at": "2026-09-01T12:00:00+09:00"}]
    event = assess_snapshot(source, as_of="2026-09-29")["instruments"][0]["event_leads"][0]
    assert event["recent"] is False


def test_future_or_unsourced_event_fails_closed():
    source = snapshot()
    source["events"] = [{"code": "005930", "tone": "positive", "title": "기사",
                         "url": "https://example.org/new", "published_at": "2026-09-30T00:00:00+09:00"}]
    with pytest.raises(ValueError, match="INVALID_EVENT"):
        assess_snapshot(source, as_of="2026-09-29")


@pytest.mark.parametrize("change,error", [
    (lambda s: s["instruments"][0]["bars"].append(s["instruments"][0]["bars"][0].copy()), "DUPLICATE_SESSION"),
    (lambda s: s["instruments"][0]["bars"][0].update(close="NaN"), "INVALID_CLOSE"),
    (lambda s: s["instruments"][0]["bars"][0].update(price_basis="unadjusted"), "MIXED_PRICE_BASIS"),
    (lambda s: s.update(captured_at="2026-09-30T00:00:00+09:00"), "FUTURE_CAPTURE"),
    (lambda s: s["source"].update(url="http://example.org/daily"), "SOURCE_REQUIRED"),
])
def test_bad_input_fails_closed(change, error):
    source = snapshot()
    change(source)
    with pytest.raises(ValueError, match=error):
        assess_snapshot(source, as_of="2026-09-29")


def test_file_hash_matches_source_bytes(tmp_path):
    path = tmp_path / "daily.json"
    path.write_text(json.dumps(snapshot(), ensure_ascii=False), encoding="utf-8")
    result = evaluate_file(path, as_of="2026-09-29")
    import hashlib
    assert result["input_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_channel_drafts_are_unsent_and_never_rate_unverified_input():
    report = assess_snapshot(snapshot(), as_of="2026-09-29")
    for channel, limit in (("kakao", 200), ("discord", 2000)):
        draft = prepare_channel_draft(report, channel)
        assert draft["status"] == "DRAFT_ONLY"
        assert draft["character_count"] <= limit
        assert "평가 보류" in draft["content"] or "보류합니다" in draft["content"]
        assert "005930" not in draft["content"]
    report["instruments"][0]["rating"] = 5
    with pytest.raises(ValueError, match="RATING_REQUIRES_REVIEW"):
        prepare_channel_draft(report, "discord")


def test_after_morning_capture_cannot_be_used_as_morning_evidence():
    source = snapshot(253)
    source["captured_at"] = "2026-09-29T11:00:00+09:00"
    report = assess_snapshot(source, as_of="2026-09-29")
    assert report["available_by_decision_at"] is False
    assert "08:30 이후" in prepare_channel_draft(report, "discord")["content"]
    assert report["pre_move_candidates"] == []


def test_late_ranking_excludes_snapshot_even_if_capture_is_early():
    source = snapshot()
    source["ranking_at"] = "2026-09-29T09:00:00+09:00"
    report = assess_snapshot(source, as_of="2026-09-29")
    assert report["available_by_decision_at"] is False
