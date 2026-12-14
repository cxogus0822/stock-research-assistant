"""Real SQLite startup contention; no production database or brokerage access."""

import json
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import DatabaseError, OperationalError

import backend.app.storage as storage
from backend.app.storage import Store

HOLDER = """
import sqlite3,sys
connection=sqlite3.connect(sys.argv[1], timeout=0)
connection.execute('BEGIN EXCLUSIVE')
print('LOCKED', flush=True)
sys.stdin.readline()
connection.rollback()
connection.close()
"""


def seed_legacy(path):
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE records(kind TEXT,id TEXT,payload TEXT,PRIMARY KEY(kind,id))")
        connection.execute(
            "INSERT INTO records VALUES('orders','one',?)",
            (json.dumps({"id": "one", "side": "BUY", "status": "SUBMITTED", "quantity": 1, "filled": 0}),),
        )


def holder(path):
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", HOLDER, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    # A bounded handshake proves the other process owns the lock before startup.
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(process.stdout.readline).result(timeout=5).strip() == "LOCKED"
    return process


def release(process):
    if process.poll() is None:
        process.stdin.write("release\n")
        process.stdin.flush()
    process.communicate(timeout=5)
    assert process.returncode == 0


def observe_contention(monkeypatch):
    seen = Event()
    errors = []
    actual_create = storage.create_engine

    def create(*args, **kwargs):
        engine = actual_create(*args, **kwargs)

        def failed(context):
            code = getattr(context.original_exception, "sqlite_errorcode", None)
            if isinstance(code, int) and code & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                errors.append(context.statement)
                seen.set()

        event.listen(engine, "handle_error", failed)
        return engine

    monkeypatch.setattr(storage, "create_engine", create)
    return seen, errors


def test_wal_startup_recovers_from_an_exclusive_lock_in_another_process(tmp_path, monkeypatch):
    path = tmp_path / "locked-startup.db"
    seed_legacy(path)
    process = holder(path)
    seen, errors = observe_contention(monkeypatch)
    db = None
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(Store, "sqlite:///" + str(path))
            try:
                assert seen.wait(timeout=3), "The test must observe actual SQLite contention"
                assert any("journal_mode" in (statement or "") for statement in errors)
            finally:
                release(process)
            db = future.result(timeout=8)
        baseline = db.order_history("orders", "one")
        assert len(baseline) == 1 and baseline[0]["source"] == "baseline"
        assert baseline[0]["snapshot"]["status"] == "SUBMITTED"
        with db.engine.connect() as connection:
            assert connection.execute(text("PRAGMA journal_mode")).scalar() == "wal"
            assert connection.execute(text("PRAGMA busy_timeout")).scalar() == 30000
        db.record("orders", "one", {**db.records("orders")[0], "status": "CANCELLED"})
        assert [row["revision"] for row in db.order_history("orders", "one")] == [1, 2]
    finally:
        if process.poll() is None:
            release(process)
        if db is not None:
            db.engine.dispose()


def test_persistent_wal_lock_has_a_bounded_retry_budget(tmp_path, monkeypatch):
    path = tmp_path / "permanently-locked.db"
    seed_legacy(path)
    process = holder(path)
    _, errors = observe_contention(monkeypatch)
    monkeypatch.setattr(storage, "SQLITE_WAL_RETRY_SECONDS", 0.12)
    started = time.monotonic()
    try:
        with pytest.raises(OperationalError) as caught:
            Store("sqlite:///" + str(path))
        assert getattr(caught.value.orig, "sqlite_errorcode", 0) & 0xFF in {
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        }
        assert len(errors) >= 2
        # Generous wall-time bound also catches leaking the normal 30-second busy timeout.
        assert time.monotonic() - started < 3
    finally:
        release(process)
    # Failed attempts must not partly migrate or append duplicate baseline rows.
    with sqlite3.connect(path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == {"records"}
        assert connection.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 1


def test_non_contention_database_error_is_preserved_without_retry(tmp_path, monkeypatch):
    path = tmp_path / "corrupt.db"
    path.write_bytes(b"This is deliberately not a SQLite database" * 100)
    waits = []
    monkeypatch.setattr(storage.time, "sleep", lambda seconds: waits.append(seconds))
    with pytest.raises(DatabaseError) as caught:
        Store("sqlite:///" + str(path))
    assert getattr(caught.value.orig, "sqlite_errorcode", None) == sqlite3.SQLITE_NOTADB
    assert waits == []
