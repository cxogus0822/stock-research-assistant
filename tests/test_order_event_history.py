import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from backend.app.storage import ORDER_RECORD_KINDS, Store


def order(status="SUBMITTED", **changes):
    return {"id": "order-1", "symbol": "SOXL", "status": status, "filled": 0, **changes}


def canonical_hash(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


@pytest.mark.parametrize("kind", sorted(ORDER_RECORD_KINDS))
def test_durable_revisions_keep_changes_and_return_to_previous_state(store, kind):
    initial = order()
    partial = order("PARTIALLY_FILLED", filled=1)
    store.record(kind, "key", initial)
    # Dict insertion order is not an order revision.
    store.record(kind, "key", dict(reversed(list(initial.items()))))
    store.record_many([(kind, "key", partial), (kind, "key", initial)])
    history = store.order_history(kind, "key")
    assert [r["revision"] for r in history] == [1, 2, 3]
    assert [r["snapshot"] for r in history] == [initial, partial, initial]
    assert [r["source"] for r in history] == ["observation"] * 3
    assert history[0]["previous_record_sha256"] is None
    for previous, following in zip(history, history[1:]):
        assert following["previous_record_sha256"] == previous["record_sha256"]
    for revision in history:
        assert revision["snapshot_sha256"] == canonical_hash(revision["snapshot"])
        assert datetime.fromisoformat(revision["observed_at"]).tzinfo == timezone.utc
    assert store.records(kind) == [initial]


def test_restart_preserves_revision_numbers_and_observations(tmp_path):
    url = "sqlite:///" + str(tmp_path / "restart.db")
    first = Store(url)
    first.record("orders", "key", order())
    original = first.order_history("orders", "key")
    first.engine.dispose()
    second = Store(url)
    second.record("orders", "key", order())
    assert second.order_history("orders", "key") == original
    second.record("orders", "key", order("CANCELLED"))
    assert [r["revision"] for r in second.order_history("orders", "key")] == [1, 2]


def test_legacy_migration_records_only_current_baseline_once(tmp_path):
    url = "sqlite:///" + str(tmp_path / "legacy.db")
    legacy = create_engine(url)
    with legacy.begin() as c:
        c.execute(text("CREATE TABLE records (kind TEXT,id TEXT,payload TEXT,PRIMARY KEY(kind,id))"))
        for kind in (*sorted(ORDER_RECORD_KINDS), "live_state", "bars"):
            c.execute(
                text("INSERT INTO records VALUES(:kind,'key',:payload)"),
                {"kind": kind, "payload": json.dumps(order("FILLED", filled=3, created="2020-01-01"))},
            )
    legacy.dispose()
    before = datetime.now(timezone.utc)
    migrated = Store(url)
    for kind in ORDER_RECORD_KINDS:
        history = migrated.order_history(kind, "key")
        assert len(history) == 1
        assert history[0]["source"] == "baseline"
        assert history[0]["snapshot"]["status"] == "FILLED"
        assert datetime.fromisoformat(history[0]["observed_at"]) >= before
    original = migrated.order_history("orders", "key")
    migrated.engine.dispose()
    reopened = Store(url)
    assert reopened.order_history("orders", "key") == original
    reopened.record("orders", "key", order("FILLED", filled=3, created="2020-01-01"))
    assert reopened.order_history("orders", "key") == original
    reopened.record("orders", "key", order("FILLED", filled=3, commission=0.2))
    assert reopened.order_history("orders", "key")[1]["source"] == "observation"
    with reopened.engine.connect() as c:
        assert (
            set(c.execute(text("SELECT DISTINCT kind FROM order_record_history")).scalars())
            == ORDER_RECORD_KINDS
        )


def test_legacy_row_inserted_after_open_gets_baseline_before_replacement(store):
    with store.engine.begin() as c:
        c.execute(
            text("INSERT INTO records VALUES('orders','key',:payload)"),
            {"payload": json.dumps(order("SUBMITTING"))},
        )
    store.record("orders", "key", order("UNKNOWN"))
    history = store.order_history("orders", "key")
    assert [r["source"] for r in history] == ["baseline", "observation"]
    assert [r["snapshot"]["status"] for r in history] == ["SUBMITTING", "UNKNOWN"]


def test_state_command_and_history_roll_back_together(store):
    old_state = {"heartbeat": "2026-09-23T00:00:00+00:00", "version": 1}
    store.save(old_state, [("orders", "key", order())])
    store.enqueue("command", {"action": "pause"})
    original = store.order_history("orders", "key")
    # Force a failure after the new state and order revision have been written.
    with store.engine.begin() as c:
        c.execute(
            text(
                "CREATE TRIGGER reject_command BEFORE UPDATE ON commands BEGIN "
                "SELECT RAISE(ABORT,'TEST_COMMAND_FAILURE'); END"
            )
        )
    with pytest.raises(IntegrityError, match="TEST_COMMAND_FAILURE"):
        store.save(
            {**old_state, "version": 2},
            [("orders", "key", order("CANCELLED"))],
            ("command", "APPLIED", "OK"),
        )
    assert store.load() == old_state
    assert store.records("orders") == [order()]
    assert store.order_history("orders", "key") == original
    assert store.command("command")["status"] == "PENDING"


def test_record_many_rolls_back_ledger_and_all_revisions_on_bad_record(store):
    store.record_many([("live_state", "main", {"version": 1}), ("live_orders", "key", order())])
    original = store.order_history("live_orders", "key")
    with pytest.raises(ValueError):
        store.record_many(
            [
                ("live_state", "main", {"version": 2}),
                ("live_orders", "key", order("FILLED", filled=3)),
                ("live_orders", "bad", order(quantity=float("nan"))),
            ]
        )
    assert store.records("live_state") == [{"version": 1}]
    assert store.order_history("live_orders", "key") == original
    assert store.order_history("live_orders", "bad") == []


def test_journal_failure_cannot_commit_latest_record(store):
    store.record("orders", "key", order())
    with store.engine.begin() as c:
        c.execute(
            text(
                "CREATE TRIGGER reject_revision BEFORE INSERT ON order_record_history "
                "WHEN NEW.revision=2 BEGIN SELECT RAISE(ABORT,'TEST_AUDIT_FAILURE'); END"
            )
        )
    with pytest.raises(IntegrityError, match="TEST_AUDIT_FAILURE"):
        store.record("orders", "key", order("FILLED", filled=3))
    assert store.records("orders") == [order()]
    assert len(store.order_history("orders", "key")) == 1


def test_excludes_secrets_arbitrary_text_and_non_order_state(store):
    value = order(
        token="secret-value",
        account_seq="secret-value",
        error="secret-value",
        reason=["secret-value"],
        metadata={"password": "secret-value"},
        strategy={"secret": "secret-value"},
    )
    store.record_many(
        [
            ("orders", "key", value),
            ("live_state", "main", {"token": "secret-value", "orders": [value]}),
            ("system_events", "event", {"message": "secret-value"}),
        ]
    )
    first = store.order_history("orders", "key")[0]
    assert first["snapshot"] == order()
    assert first["record_sha256"] == canonical_hash(value)
    assert "secret-value" not in json.dumps(first)
    # Excluded contextual changes remain visible as a distinct record revision,
    # without copying the content into the new journal.
    store.record("orders", "key", {**value, "error": "another-secret"})
    second = store.order_history("orders", "key")[1]
    assert second["snapshot"] == first["snapshot"]
    assert second["record_sha256"] != first["record_sha256"]
    with store.engine.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM order_record_history")).scalar() == 2


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE order_record_history SET source='baseline'",
        "DELETE FROM order_record_history",
        "INSERT OR REPLACE INTO order_record_history SELECT * FROM order_record_history",
    ],
)
def test_sqlite_rejects_accidental_history_rewrite(store, statement):
    store.record("orders", "key", order())
    original = store.order_history("orders", "key")
    with pytest.raises(IntegrityError, match="ORDER_HISTORY_APPEND_ONLY"):
        with store.engine.begin() as c:
            c.execute(text(statement))
    assert store.order_history("orders", "key") == original


def test_read_pagination_and_kind_key_isolation(store):
    for status in ("SUBMITTED", "PARTIALLY_FILLED", "FILLED"):
        store.record("orders", "key", order(status))
    store.record("live_orders", "key", order("UNKNOWN"))
    store.record("orders", "other", order("CANCELLED"))
    assert [r["revision"] for r in store.order_history("orders", "key", 0, 2)] == [1, 2]
    assert [r["revision"] for r in store.order_history("orders", "key", 2, 2)] == [3]
    assert store.order_history("orders", "missing") == []
    assert store.order_history("live_orders", "key")[0]["snapshot"]["status"] == "UNKNOWN"
    with pytest.raises(ValueError, match="NOT_AN_ORDER_RECORD_KIND"):
        store.order_history("live_state", "main")
    for after, limit in ((-1, 1), (0, 0), (0, 1001), (True, 1), (0, 1.1)):
        with pytest.raises(ValueError, match="INVALID_HISTORY_PAGE"):
            store.order_history("orders", "key", after, limit)


def test_multiple_store_writers_get_serial_revisions(tmp_path):
    url = "sqlite:///" + str(tmp_path / "writers.db")
    first, second = Store(url), Store(url)
    first.record("orders", "key", order())
    barrier = Barrier(2)

    def write(db, status):
        barrier.wait(timeout=5)
        db.record("orders", "key", order(status))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write, first, "UNKNOWN"), pool.submit(write, second, "CANCEL_PENDING")]
        for future in futures:
            future.result(timeout=10)
    history = first.order_history("orders", "key")
    assert [r["revision"] for r in history] == [1, 2, 3]
    assert {r["snapshot"]["status"] for r in history[1:]} == {"UNKNOWN", "CANCEL_PENDING"}
    assert first.records("orders") == [history[-1]["snapshot"]]
    assert history[2]["previous_record_sha256"] == history[1]["record_sha256"]


@pytest.mark.parametrize("attempt", range(3))
def test_concurrent_legacy_initializers_share_one_baseline(tmp_path, attempt):
    url = "sqlite:///" + str(tmp_path / f"legacy-startup-{attempt}.db")
    legacy = create_engine(url)
    with legacy.begin() as c:
        c.execute(text("CREATE TABLE records (kind TEXT,id TEXT,payload TEXT,PRIMARY KEY(kind,id))"))
        for kind in sorted(ORDER_RECORD_KINDS):
            c.execute(
                text("INSERT INTO records VALUES(:kind,'key',:payload)"),
                {"kind": kind, "payload": json.dumps(order("SUBMITTED"))},
            )
    legacy.dispose()
    barrier = Barrier(2)

    def initialize():
        barrier.wait(timeout=5)
        return Store(url)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(initialize), pool.submit(initialize)]
        first, second = [future.result(timeout=10) for future in futures]
    try:
        for kind in ORDER_RECORD_KINDS:
            baseline = first.order_history(kind, "key")
            assert baseline == second.order_history(kind, "key")
            assert len(baseline) == 1
            assert baseline[0]["revision"] == 1
            assert baseline[0]["source"] == "baseline"
            assert baseline[0]["snapshot"] == order("SUBMITTED")
            second.record(kind, "key", order("UNKNOWN"))
            revisions = first.order_history(kind, "key")
            assert [r["revision"] for r in revisions] == [1, 2]
            assert revisions[1]["previous_record_sha256"] == baseline[0]["record_sha256"]
            assert revisions[1]["source"] == "observation"
    finally:
        first.engine.dispose()
        second.engine.dispose()
