"""Repair snapshots and their bars/audit commit together without revising durable prices."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.app.storage import Store

T = "2026-08-03T13:31:00+00:00"
KEY = "SOXL:" + T


def bar(**changes):
    return {
        "symbol": "SOXL",
        "time": T,
        "open": 100,
        "high": 102,
        "low": 99,
        "close": 101,
        "volume": 1000,
        "source": "original",
        **changes,
    }


@pytest.fixture
def db():
    value = Store("sqlite:///:memory:")
    yield value
    value.engine.dispose()


def test_equal_db_only_bar_repairs_snapshot_but_preserves_original_payload(db):
    original = bar(time="2026-08-03T09:31:00-04:00", extra_metadata="retained")
    db.record("bars", KEY, original)
    with db.engine.begin() as connection:
        original_bytes = connection.execute(text("SELECT payload FROM records WHERE kind='bars'")).scalar()
        connection.execute(
            text(
                "CREATE TRIGGER no_bar_rewrite BEFORE UPDATE ON records "
                "WHEN OLD.kind='bars' BEGIN SELECT RAISE(ABORT,'UNEXPECTED_BAR_UPDATE'); END"
            )
        )
    incoming = bar(symbol="soxl", open="100.0", source="repair-label")
    db.save(
        {"heartbeat": T, "history": [incoming]},
        [("bars", KEY, incoming), ("history_repairs", "repair-one", {"status": "APPLIED"})],
        strict_bars=True,
    )
    assert db.load()["history"] == [incoming]
    assert db.records("bars") == [original]
    assert db.records("history_repairs") == [{"status": "APPLIED"}]
    with db.engine.connect() as connection:
        assert (
            connection.execute(text("SELECT payload FROM records WHERE kind='bars'")).scalar()
            == original_bytes
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"symbol": "TQQQ"},
        {"time": "2026-08-03T13:32:00+00:00"},
        {"open": 100.5},
        {"high": 103},
        {"low": 98},
        {"close": 101.5},
        {"volume": 999},
    ],
)
def test_durable_price_conflict_rolls_back_state_new_bars_audit_and_health(db, changes):
    state = {"heartbeat": T, "marker": "old"}
    db.save(state, [("bars", KEY, bar())])
    db.touch(
        {
            "heartbeat": "2026-08-03T13:31:01+00:00",
            "last_tick": T,
            "quotes": {},
            "ws_status": "CONNECTED",
            "toss_status": "CONNECTED",
            "last_block": None,
        }
    )
    previous = db.load()
    new_time = "2026-08-03T13:30:00+00:00"
    with pytest.raises(ValueError, match="^HISTORY_REVISION_CONFLICT$"):
        db.save(
            {"heartbeat": "2026-08-03T13:31:02+00:00", "marker": "new"},
            [
                ("bars", "SOXL:" + new_time, bar(time=new_time)),
                ("history_repairs", "repair-failed", {"status": "APPLIED"}),
                ("bars", KEY, bar(**changes)),
            ],
            strict_bars=True,
        )
    assert db.load() == previous
    assert db.records("bars") == [bar()]
    assert not db.records("history_repairs")


@pytest.mark.parametrize("changes", [{"close": float("nan")}, {"open": True}, {"time": "invalid"}])
def test_invalid_repair_payload_never_commits_even_if_key_is_new(db, changes):
    db.save({"heartbeat": T, "marker": "old"})
    with pytest.raises(ValueError, match="^HISTORY_REVISION_CONFLICT$"):
        db.save({"heartbeat": T, "marker": "new"}, [("bars", KEY, bar(**changes))], strict_bars=True)
    assert db.load()["marker"] == "old" and not db.records("bars")


def test_audit_failure_rolls_back_new_bar_and_snapshot(db):
    db.save({"heartbeat": T, "marker": "old"})
    with db.engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TRIGGER reject_repair BEFORE INSERT ON records "
                "WHEN NEW.kind='history_repairs' BEGIN SELECT RAISE(ABORT,'TEST_REPAIR_FAILURE'); END"
            )
        )
    with pytest.raises(IntegrityError, match="TEST_REPAIR_FAILURE"):
        db.save(
            {"heartbeat": T, "marker": "new"},
            [
                ("bars", KEY, bar()),
                ("history_repairs", "repair-one", {"status": "APPLIED"}),
            ],
            strict_bars=True,
        )
    assert db.load()["marker"] == "old"
    assert not db.records("bars") and not db.records("history_repairs")


def test_regular_saves_keep_existing_upsert_behavior(db):
    db.save({"heartbeat": T}, [("bars", KEY, bar())])
    db.save({"heartbeat": T}, [("bars", KEY, bar(close=101.5))])
    assert db.records("bars") == [bar(close=101.5)]


def test_concurrent_strict_repairs_cannot_overwrite_each_others_new_bar(tmp_path):
    url = "sqlite:///" + str(tmp_path / "repair-writers.db")
    first, second = Store(url), Store(url)
    barrier = Barrier(2)

    def repair(db, label, price):
        barrier.wait(timeout=5)
        try:
            db.save(
                {"heartbeat": T, "winner": label},
                [
                    ("bars", KEY, bar(close=price)),
                    ("history_repairs", label, {"id": label}),
                ],
                strict_bars=True,
            )
            return label, "APPLIED"
        except ValueError as error:
            assert str(error) == "HISTORY_REVISION_CONFLICT"
            return label, "CONFLICT"

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(repair, first, "first", 101)
            b = pool.submit(repair, second, "second", 101.5)
            outcomes = dict([a.result(timeout=5), b.result(timeout=5)])
        assert sorted(outcomes.values()) == ["APPLIED", "CONFLICT"]
        winner = next(label for label, status in outcomes.items() if status == "APPLIED")
        assert first.load()["winner"] == winner
        assert first.records("history_repairs") == [{"id": winner}]
        assert first.records("bars") == [bar(close=101 if winner == "first" else 101.5)]
    finally:
        first.engine.dispose()
        second.engine.dispose()
