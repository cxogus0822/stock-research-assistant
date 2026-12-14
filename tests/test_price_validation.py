"""Offline safety regressions for same-vendor, separate-channel jump recovery."""

from datetime import timedelta

import pytest

import backend.app.engine as engine_module
from backend.app.config import Settings
from backend.app.domain import Bar, iso, timestamp
from backend.app.engine import TradingEngine
from backend.app.price_validation import PriceValidation
from backend.app.storage import Store

T = timestamp("2026-08-03T14:00:05+00:00")
END = timestamp("2026-08-03T14:01:00+00:00")
NOW = END + timedelta(seconds=2)


def candle(end=END, price=110, source="toss_rest", volume=1000, symbol="SOXL"):
    return Bar(symbol, iso(end), price, price + 0.1, price - 0.1, price, volume, source)


def book(now=NOW, price=110):
    return {"bid": price - 0.01, "ask": price + 0.01, "quote_time": iso(now)}


def quarantine():
    guard = PriceValidation({})
    assert not guard.allow("SOXL", 110, T, 100, T - timedelta(seconds=1), T, book(T))
    return guard


def eligible(guard):
    guard.observe_rest([candle()], END + timedelta(seconds=1), NOW)


def recover(guard, quote=None, now=NOW, observed_at=None, price=110):
    return guard.allow(
        "SOXL",
        price,
        observed_at or now,
        100,
        T - timedelta(seconds=1),
        now,
        book(now) if quote is None else quote,
    )


def test_repeated_ticks_and_fresh_books_do_not_rebase_quarantine():
    guard = quarantine()
    for step in range(1, 120):
        later = T + timedelta(seconds=step)
        assert not recover(guard, now=later)
    state = guard.states["SOXL"]
    assert state["status"] == "QUARANTINED" and state["baseline_price"] == 100
    assert state["first_seen"] == iso(T)
    assert len(guard.events) == 1  # No log flood for repeated frames.


def test_new_fresh_rest_bar_then_book_and_trade_recovers_with_evidence():
    guard = quarantine()
    eligible(guard)
    assert recover(guard)
    state = guard.states["SOXL"]
    assert state["status"] == "RECOVERED"
    assert state["reference_end"] == iso(END)
    assert state["confirmation"] == "TOSS_REST_AND_WS_SAME_VENDOR"
    assert [x["status"] for x in guard.events] == ["QUARANTINED", "RECOVERED"]


def test_unadjusted_reference_requires_explicit_path_and_preserves_source():
    guard = quarantine()
    bar = candle(source="toss_rest_unadjusted")
    guard.observe_rest([bar], END + timedelta(seconds=1), NOW)
    assert not recover(guard)
    guard.observe_unadjusted_rest([candle()], END + timedelta(seconds=1), NOW)
    assert not recover(guard)
    guard.observe_unadjusted_rest([bar], END + timedelta(seconds=1), NOW)
    assert recover(guard)
    assert guard.references["SOXL"]["bar"].source == "toss_rest_unadjusted"


def test_unadjusted_reference_keeps_original_receipt_age():
    guard = quarantine()
    now = END + timedelta(seconds=21)
    guard.observe_unadjusted_rest([candle(source="toss_rest_unadjusted")], END, now)
    assert not recover(guard, now=now)


@pytest.mark.parametrize(
    "bar,received",
    [
        (candle(end=T.replace(second=0)), NOW),  # Complete but predates candidate.
        (candle(end=END + timedelta(minutes=1)), NOW),  # Incomplete future minute.
        (candle(end=END + timedelta(microseconds=1)), NOW),  # Not a minute end.
        (candle(end=END - timedelta(minutes=5)), NOW),  # Stale candle.
        (candle(source="provisional_ticks"), NOW),
        (candle(source="imported"), NOW),
        (candle(volume=0), NOW),
        (candle(price=100), NOW),  # Reference does not agree with candidate.
        (candle(symbol="TQQQ"), NOW),  # Another symbol cannot corroborate SOXL.
        (candle(), NOW - timedelta(seconds=30)),  # Receipt predates the candle end.
        (candle(), NOW + timedelta(seconds=1)),  # Future receipt.
        (Bar("SOXL", iso(END), 110, 109, 110, 110, 1000, "toss_rest"), NOW),
        (candle(price=float("nan")), NOW),
    ],
)
def test_unusable_rest_observation_never_unlocks(bar, received):
    guard = quarantine()
    guard.observe_rest([bar], received, NOW)
    assert not recover(guard)
    assert guard.quarantined("SOXL")


@pytest.mark.parametrize(
    "quote",
    [
        {},
        {**book(), "quote_time": iso(NOW - timedelta(seconds=3))},
        {**book(), "quote_time": iso(NOW + timedelta(microseconds=1))},
        {**book(), "quote_time": iso(END - timedelta(seconds=1))},
        {**book(), "bid": 111},  # Crossed.
        {**book(), "ask": 109.99},  # Locked.
        {**book(), "bid": 109, "ask": 111},  # Too wide to corroborate.
        book(price=100),
        {**book(), "bid": float("nan")},
        {**book(), "ask": "110"},
    ],
)
def test_missing_stale_future_or_disagreeing_book_never_unlocks(quote):
    guard = quarantine()
    eligible(guard)
    assert not recover(guard, quote)


def test_stale_receipt_cannot_become_fresh_by_delayed_queue_processing():
    guard = quarantine()
    guard.observe_rest([candle()], END, END + timedelta(seconds=21))
    assert not recover(guard, now=END + timedelta(seconds=21))


def test_expired_reference_and_future_trade_cannot_unlock():
    guard = quarantine()
    eligible(guard)
    assert not recover(guard, observed_at=NOW + timedelta(seconds=1))
    assert not recover(guard, now=NOW + timedelta(seconds=30))


def test_out_of_order_candidate_cannot_unlock():
    guard = quarantine()
    assert not recover(guard, now=NOW + timedelta(seconds=1))
    eligible(guard)
    assert not recover(guard, now=NOW, observed_at=NOW)


def test_older_rest_response_does_not_replace_newer_reference():
    guard = quarantine()
    eligible(guard)
    later_end = END + timedelta(minutes=1)
    guard.observe_rest([candle(later_end, price=112)], later_end, later_end)
    guard.observe_rest([candle()], later_end + timedelta(seconds=1), later_end + timedelta(seconds=1))
    assert guard.references["SOXL"]["bar"].time == iso(later_end)


def test_return_to_old_baseline_and_next_day_preserve_existing_acceptance():
    guard = quarantine()
    assert guard.allow("SOXL", 100.01, NOW, 100, T, NOW, {})
    assert guard.states["SOXL"]["status"] == "CLEARED"
    tomorrow = T + timedelta(days=1)
    assert guard.allow("SOXL", 130, tomorrow, 100, T, tomorrow, {})


def test_restart_retains_quarantine_but_discards_cached_reference_permission():
    guard = quarantine()
    eligible(guard)
    restored = PriceValidation(guard.states.copy())
    assert restored.quarantined("SOXL")
    assert not recover(restored)


def test_rest_jump_cannot_validate_itself_then_advances_after_ws_recovery():
    guard = quarantine()
    eligible(guard)
    q = {**book(), "price": 110, "time": iso(NOW)}
    assert not guard.allow("SOXL", 110, END, 100, T, NOW, q, kind="bar")
    assert recover(guard)
    assert guard.allow("SOXL", 110, END, 100, T, NOW, q, kind="bar")


def test_bar_after_reference_rollover_requires_new_accepted_trade():
    guard = quarantine()
    eligible(guard)
    assert recover(guard)
    next_end = END + timedelta(minutes=1)
    later = next_end + timedelta(seconds=1)
    guard.observe_rest([candle(next_end)], later, later)
    old_q = {**book(later), "price": 110, "time": iso(NOW)}
    assert not guard.allow("SOXL", 110, next_end, 100, T, later, old_q, kind="bar")
    q = {**book(later), "price": 110, "time": iso(later)}
    assert guard.allow("SOXL", 110, next_end, 100, T, later, q, kind="bar")


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setattr(engine_module, "TossClient", lambda config: None)
    result = TradingEngine(Settings(_env_file=None, data_source="toss"), Store("sqlite:///:memory:"))
    result.s.update(ws_status="CONNECTED", reconciled=True, day="2026-08-03", running=True, paused=False)
    result.s["broker_account"] = {
        "calendar": {
            "today": {
                "date": "2026-08-03",
                "regularMarket": {
                    "startTime": "2026-08-03T13:30:00+00:00",
                    "endTime": "2026-08-03T20:00:00+00:00",
                },
            }
        }
    }
    result.s["quotes"]["SOXL"] = {"price": 100, "time": iso(T - timedelta(seconds=1))}
    result.s["last_tick"] = iso(T - timedelta(seconds=1))
    return result


def send_book(engine, now, price=110):
    engine.ws_message(
        {
            "topic": "orderbook:us:SOXL",
            "data": {
                "timestamp": iso(now),
                "bids": [{"price": price - 0.01, "volume": 1000}],
                "asks": [{"price": price + 0.01, "volume": 1000}],
            },
        }
    )


def send_trade(engine, now, price=110):
    engine.ws_message(
        {
            "topic": "trade:us:SOXL",
            "data": {
                "price": price,
                "volume": 1000,
                "timestamp": iso(now),
            },
        }
    )


def test_engine_blocks_entries_and_persists_candidate_until_confirmed(engine, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    send_book(engine, T)
    order = engine.p.order("BUY", 1, 110, iso(T - timedelta(seconds=1)), ["test"])
    send_trade(engine, T)
    assert order["status"] == "CANCELLED" and not engine.s["fills"]
    assert engine.s["quotes"]["SOXL"]["price"] == 100
    assert engine.db.load()["price_validation"]["SOXL"]["status"] == "QUARANTINED"
    engine.price_validation.observe_rest([candle()], END + timedelta(seconds=1), NOW)
    monkeypatch.setattr(engine_module, "utcnow", lambda: NOW)
    send_book(engine, NOW)
    send_trade(engine, NOW)
    assert engine.s["quotes"]["SOXL"]["price"] == 110
    assert engine.db.load()["price_validation"]["SOXL"]["status"] == "RECOVERED"
    assert order["status"] == "CANCELLED" and not engine.s["fills"]


def test_ingested_source_label_without_poll_receipt_cannot_unlock(engine, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    send_trade(engine, T)
    monkeypatch.setattr(engine_module, "utcnow", lambda: NOW)
    engine.ingest([candle()])
    send_book(engine, NOW)
    send_trade(engine, NOW)
    assert engine.s["quotes"]["SOXL"]["price"] == 100


def test_engine_bar_history_resumes_only_after_confirmed_ws_trade(engine, monkeypatch):
    engine.history["SOXL"].append(candle(T - timedelta(seconds=5), price=100))
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    send_trade(engine, T)
    engine.price_validation.observe_rest([candle()], END + timedelta(seconds=1), NOW)
    monkeypatch.setattr(engine_module, "utcnow", lambda: NOW)
    engine.ingest([candle()])
    assert len(engine.history["SOXL"]) == 1
    send_book(engine, NOW)
    send_trade(engine, NOW)
    engine.ingest([candle()])
    assert len(engine.history["SOXL"]) == 2
    assert engine.history["SOXL"][-1].close == 110


def test_old_return_to_baseline_cannot_clear_later_quarantine():
    guard = quarantine()
    assert not recover(guard, now=NOW)
    assert not guard.allow("SOXL", 100, T + timedelta(seconds=1), 100, T, NOW, {})
    assert guard.quarantined("SOXL")


@pytest.mark.parametrize("price", [0, -1, float("nan"), None, "110"])
def test_invalid_accepted_trade_cannot_unlock_bar(price):
    guard = quarantine()
    eligible(guard)
    assert recover(guard)
    q = {**book(), "price": price, "time": iso(NOW)}
    assert not guard.allow("SOXL", 110, END, 100, T, NOW, q, kind="bar")


def test_new_jump_drops_old_confirmation_metadata():
    guard = quarantine()
    eligible(guard)
    assert recover(guard)
    later = NOW + timedelta(seconds=1)
    assert not guard.allow("SOXL", 130, later, 110, NOW, later, book(later, 130))
    assert guard.quarantined("SOXL")
    assert "reference_end" not in guard.states["SOXL"]


def test_bar_origin_quarantine_pins_older_baseline_until_real_confirmation():
    guard = PriceValidation({})
    bar_end = T - timedelta(seconds=5)
    assert not guard.allow(
        "SOXL",
        110,
        bar_end,
        100,
        bar_end - timedelta(minutes=1),
        T,
        {**book(T), "price": 110, "time": iso(T)},
        kind="bar",
    )
    later = T + timedelta(seconds=1)
    # WS had reached 110 in small steps before the REST history noticed the gap.
    assert not guard.allow("SOXL", 110, later, 110, T, later, book(later))
    assert guard.quarantined("SOXL")
    eligible(guard)
    assert guard.allow("SOXL", 110, NOW, 110, later, NOW, book())
    assert guard.states["SOXL"]["status"] == "RECOVERED"


def test_heartbeat_preserves_quarantine_watermark_against_delayed_restart_reversion(engine, monkeypatch):
    monkeypatch.setattr(engine_module, "utcnow", lambda: T)
    send_trade(engine, T, 110)  # First transition is persisted immediately.
    later = T + timedelta(seconds=10)
    monkeypatch.setattr(engine_module, "utcnow", lambda: later)
    send_trade(engine, later, 111)  # Same quarantine, newer candidate only.
    from sqlalchemy import text

    with engine.db.engine.connect() as connection:
        snapshot_before = connection.execute(text("SELECT payload FROM state WHERE id=1")).scalar()
    engine.s["heartbeat"] = iso(later + timedelta(seconds=1))
    engine.db.touch(engine.s)
    with engine.db.engine.connect() as connection:
        assert connection.execute(text("SELECT payload FROM state WHERE id=1")).scalar() == snapshot_before
    monkeypatch.setattr(engine_module, "utcnow", lambda: later + timedelta(seconds=1))
    restored = TradingEngine(engine.c, engine.db)
    assert restored.s["price_validation"]["SOXL"]["candidate_time"] == iso(later)
    assert not restored.s["running"] and restored.s["paused"]
    send_trade(restored, T + timedelta(seconds=5), 100)
    assert restored.price_validation.quarantined("SOXL")
    assert restored.s["quotes"]["SOXL"]["time"] == iso(T - timedelta(seconds=1))
    assert not restored.s["fills"]
