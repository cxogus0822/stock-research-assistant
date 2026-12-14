"""Single engine writer, transactional snapshots + append-only audit tables, SQLite WAL."""

import hashlib
import json
import sqlite3
import time
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from backend.app.domain import Bar, iso, timestamp, utcnow

SQLITE_WAL_RETRY_SECONDS = 5.0
SQLITE_WAL_RETRY_INTERVAL = 0.05

# Only order records observed at existing durable call sites are journaled.
ORDER_RECORD_KINDS = frozenset({"orders", "live_orders", "broker_intents"})
# Deliberately omit arbitrary error/reason text, broker responses, credentials,
# and unrelated state. The full canonical record hash still detects their changes.
ORDER_AUDIT_FIELDS = frozenset(
    {
        "id",
        "client_order_id",
        "broker_order_id",
        "symbol",
        "side",
        "quantity",
        "filled",
        "filled_amount",
        "average_fill",
        "status",
        "broker_status",
        "type",
        "limit_price",
        "requested_price",
        "created",
        "strategy",
        "noise_context_sha256",
        "noise_initial_stop",
        "noise_attempted_at",
        "noise_attempt_received_at",
        "mode",
        "fees",
        "slippage",
        "commission",
        "tax",
        "filled_at",
        "session_boot",
        "cancel_attempted",
        "cancel_order_id",
        "cancel_final",
        "first_fill_observed_at",
        "fill_observation_delay_ms",
        "broker_response_ms",
        "execution_mode",
        "root_id",
        "signal_created",
        "refresh_count",
        "replaces",
    }
)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _digest(payload):
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _bar_identity(value):
    """Compare normalized market facts; extra metadata never authorizes a revision."""
    try:
        symbol = value["symbol"]
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError
        fields = []
        for key in ("open", "high", "low", "close", "volume"):
            if isinstance(value[key], bool):
                raise ValueError
            fields.append(float(value[key]))
        bar = Bar(symbol.strip().upper(), iso(timestamp(value["time"])), *fields)
        bar.validate()
        return (bar.symbol, bar.time, bar.open, bar.high, bar.low, bar.close, bar.volume)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise ValueError("HISTORY_REVISION_CONFLICT") from None


class Store:
    def __init__(self, url: str):
        if url.startswith("sqlite:///"):
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(url, connect_args={"timeout": 30} if url.startswith("sqlite") else {})
        if url.startswith("sqlite"):
            self._configure_sqlite()
        with self.engine.begin() as c:
            c.execute(
                text("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
            )
            c.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS commands (id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL, result TEXT, created TEXT NOT NULL)"
                )
            )
            c.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS records (kind TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(kind,id))"
                )
            )
            c.execute(text("CREATE INDEX IF NOT EXISTS records_kind ON records(kind)"))
            c.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS worker_health (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
                )
            )
            c.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS order_record_history ("
                    "kind TEXT NOT NULL, record_id TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>0), "
                    "observed_at TEXT NOT NULL, source TEXT NOT NULL "
                    "CHECK(source IN ('baseline','observation')), previous_record_sha256 TEXT, "
                    "record_sha256 TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL, snapshot TEXT NOT NULL, "
                    "schema_version INTEGER NOT NULL, PRIMARY KEY(kind,record_id,revision))"
                )
            )
            if url.startswith("sqlite"):
                # Local accidental-change protection, not a tamper-proof ledger:
                # a database owner can drop these triggers or replace the file.
                for operation in ("UPDATE", "DELETE"):
                    c.execute(
                        text(
                            f"CREATE TRIGGER IF NOT EXISTS order_history_no_{operation.lower()} "
                            f"BEFORE {operation} ON order_record_history BEGIN "
                            "SELECT RAISE(ABORT,'ORDER_HISTORY_APPEND_ONLY'); END"
                        )
                    )
                c.execute(
                    text(
                        "CREATE TRIGGER IF NOT EXISTS order_history_no_replace "
                        "BEFORE INSERT ON order_record_history WHEN EXISTS ("
                        "SELECT 1 FROM order_record_history WHERE kind=NEW.kind "
                        "AND record_id=NEW.record_id AND revision=NEW.revision) BEGIN "
                        "SELECT RAISE(ABORT,'ORDER_HISTORY_APPEND_ONLY'); END"
                    )
                )
            self._lock_records(c)
            for kind in sorted(ORDER_RECORD_KINDS):
                rows = c.execute(
                    text(
                        "SELECT r.id,r.payload FROM records r WHERE r.kind=:kind AND NOT EXISTS ("
                        "SELECT 1 FROM order_record_history h WHERE h.kind=r.kind AND h.record_id=r.id)"
                    ),
                    {"kind": kind},
                ).all()
                for key, payload in rows:
                    self._append_order_revision(c, kind, key, json.loads(payload), "baseline")

    def _configure_sqlite(self):
        # API and worker can start in different processes. Changing DELETE to
        # WAL needs a lock upgrade that can fail immediately despite timeout=30.
        # Retry only native SQLite contention, outside the schema transaction.
        deadline = time.monotonic() + SQLITE_WAL_RETRY_SECONDS
        while True:
            try:
                with self.engine.connect() as connection:
                    try:
                        connection.exec_driver_sql("PRAGMA busy_timeout=0")
                        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
                        connection.exec_driver_sql("PRAGMA synchronous=FULL")
                        connection.exec_driver_sql("PRAGMA busy_timeout=30000")
                        connection.commit()
                    except BaseException:
                        connection.rollback()
                        # Reopen instead of retrying a failed lock upgrade on
                        # the same connection or leaking its zero busy timeout.
                        connection.invalidate()
                        raise
                return
            except OperationalError as error:
                code = getattr(error.orig, "sqlite_errorcode", None)
                retryable = (
                    isinstance(error.orig, sqlite3.OperationalError)
                    and isinstance(code, int)
                    and (code & 0xFF) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
                )
                remaining = deadline - time.monotonic()
                if not retryable or remaining <= 0:
                    raise
                time.sleep(min(SQLITE_WAL_RETRY_INTERVAL, remaining))

    @staticmethod
    def _lock_records(c):
        # Acquire SQLite's writer reservation before reading old revisions. This
        # also covers multiple Store instances and first-time migration races.
        c.execute(text("UPDATE records SET payload=payload WHERE 0"))

    @staticmethod
    def _append_order_revision(c, kind, key, value, source):
        previous = c.execute(
            text(
                "SELECT revision,record_sha256 FROM order_record_history "
                "WHERE kind=:kind AND record_id=:key ORDER BY revision DESC LIMIT 1"
            ),
            {"kind": kind, "key": key},
        ).first()
        record_hash = _digest(_canonical(value))
        if previous and previous.record_sha256 == record_hash:
            return
        # Known order fields are scalars. Unexpected nested values are omitted
        # rather than copying an embedded account/response/configuration object.
        snapshot = _canonical(
            {k: v for k, v in value.items() if k in ORDER_AUDIT_FIELDS and not isinstance(v, (dict, list))}
        )
        c.execute(
            text(
                "INSERT INTO order_record_history "
                "(kind,record_id,revision,observed_at,source,previous_record_sha256,record_sha256,"
                "snapshot_sha256,snapshot,schema_version) VALUES "
                "(:kind,:key,:revision,:observed,:source,:previous,:record_hash,:snapshot_hash,:snapshot,1)"
            ),
            {
                "kind": kind,
                "key": key,
                "revision": previous.revision + 1 if previous else 1,
                "observed": iso(utcnow()),
                "source": source,
                "previous": previous.record_sha256 if previous else None,
                "record_hash": record_hash,
                "snapshot_hash": _digest(snapshot),
                "snapshot": snapshot,
            },
        )

    def _write_records(self, c, records, *, strict_bars=False):
        self._lock_records(c)
        for kind, key, value in records:
            if strict_bars and kind == "bars":
                incoming = _bar_identity(value)
                old = c.execute(
                    text("SELECT payload FROM records WHERE kind='bars' AND id=:key"), {"key": key}
                ).scalar()
                if old is not None:
                    try:
                        previous = _bar_identity(json.loads(old))
                    except (TypeError, ValueError):
                        raise ValueError("HISTORY_REVISION_CONFLICT") from None
                    if previous != incoming:
                        raise ValueError("HISTORY_REVISION_CONFLICT")
                    # A crash can leave this row durable before the history snapshot.
                    # Keep its original payload/source while repairing the snapshot.
                    continue
            payload = json.dumps(value, allow_nan=False)
            if kind in ORDER_RECORD_KINDS:
                # Baseline even rows inserted by an older application after this
                # Store was opened. Never invent unobserved earlier transitions.
                old = c.execute(
                    text("SELECT payload FROM records WHERE kind=:k AND id=:i"), {"k": kind, "i": key}
                ).scalar()
                has_history = c.execute(
                    text("SELECT 1 FROM order_record_history WHERE kind=:k AND record_id=:i LIMIT 1"),
                    {"k": kind, "i": key},
                ).scalar()
                if old and not has_history:
                    self._append_order_revision(c, kind, key, json.loads(old), "baseline")
                self._append_order_revision(c, kind, key, value, "observation")
            c.execute(
                text(
                    "INSERT INTO records(kind,id,payload) VALUES(:k,:i,:p) "
                    "ON CONFLICT(kind,id) DO UPDATE SET payload=:p"
                ),
                {"k": kind, "i": key, "p": payload},
            )

    def load(self) -> dict | None:
        with self.engine.connect() as c:
            v = c.execute(text("SELECT payload FROM state WHERE id=1")).scalar()
            health = c.execute(text("SELECT payload FROM worker_health WHERE id=1")).scalar()
        if not v:
            return None
        state = json.loads(v)
        if health:
            live = json.loads(health)
            if live["heartbeat"] >= state["heartbeat"]:
                state.update(live)
        return state

    def touch(self, state: dict):
        # Quotes + heartbeat change much more frequently than durable account state.
        keys = ("heartbeat", "last_tick", "quotes", "ws_status", "toss_status", "last_block")
        payload = {k: state[k] for k in keys}
        payload["microstructure"] = state.get("microstructure", {})
        # Price-risk peaks/intents are saved immediately; the latest ordering
        # watermark also follows heartbeat-only updates without rewriting ledgers.
        payload["paper_price_risk"] = state.get("paper_price_risk")
        # Repeated quarantined candidates advance their ordering watermark
        # without creating a new audit transition. Preserve it across restart.
        payload["price_validation"] = state.get("price_validation", {})
        payload["market_journal"] = state.get("market_journal", {})
        if "noise_status" in state:
            payload["noise_status"] = state["noise_status"]
        with self.engine.begin() as c:
            c.execute(
                text("INSERT INTO worker_health VALUES(1,:p) ON CONFLICT(id) DO UPDATE SET payload=:p"),
                {"p": json.dumps(payload, allow_nan=False)},
            )

    def save(
        self,
        state: dict,
        records: list[tuple[str, str, dict]] = (),
        command: tuple | None = None,
        *,
        strict_bars: bool = False,
    ):
        with self.engine.begin() as c:
            c.execute(
                text("INSERT INTO state(id,payload) VALUES(1,:v) ON CONFLICT(id) DO UPDATE SET payload=:v"),
                {"v": json.dumps(state, allow_nan=False)},
            )
            c.execute(text("DELETE FROM worker_health WHERE id=1"))
            self._write_records(c, records, strict_bars=strict_bars)
            if command:
                c.execute(
                    text("UPDATE commands SET status=:s,result=:r WHERE id=:i"),
                    {"i": command[0], "s": command[1], "r": command[2]},
                )

    def record(self, kind: str, key: str, value: dict):
        self.record_many([(kind, key, value)])

    def record_many(self, records):
        """Commit a live ledger and its order records together."""
        with self.engine.begin() as c:
            self._write_records(c, records)

    def order_history(self, kind: str, key: str, after_revision: int = 0, limit: int = 100) -> list[dict]:
        """Read persisted observations, not broker event times or all in-memory transitions.

        Baselines are the latest state found during migration, never a fabricated
        order creation. ``record_sha256`` hashes the complete canonical record;
        ``snapshot`` contains only the reviewed scalar lifecycle fields above.
        Page forward using the last returned revision. No network/broker access.
        """
        if kind not in ORDER_RECORD_KINDS:
            raise ValueError("NOT_AN_ORDER_RECORD_KIND")
        if (
            type(after_revision) is not int
            or after_revision < 0
            or type(limit) is not int
            or not 1 <= limit <= 1000
        ):
            raise ValueError("INVALID_HISTORY_PAGE")
        with self.engine.connect() as c:
            rows = c.execute(
                text(
                    "SELECT * FROM order_record_history WHERE kind=:kind AND record_id=:key "
                    "AND revision>:after ORDER BY revision LIMIT :limit"
                ),
                {"kind": kind, "key": key, "after": after_revision, "limit": limit},
            ).mappings()
            return [{**r, "snapshot": json.loads(r["snapshot"])} for r in rows]

    def acknowledge(self, key, status, result):
        with self.engine.begin() as c:
            c.execute(
                text("UPDATE commands SET status=:s,result=:r WHERE id=:i"),
                {"i": key, "s": status, "r": result},
            )

    def records(self, kind: str) -> list[dict]:
        with self.engine.connect() as c:
            rows = c.execute(
                text("SELECT payload FROM records WHERE kind=:k ORDER BY id"), {"k": kind}
            ).scalars()
            return [json.loads(r) for r in rows]

    def enqueue(self, key: str, payload: dict):
        with self.engine.begin() as c:
            old = c.execute(text("SELECT payload FROM commands WHERE id=:i"), {"i": key}).scalar()
            if old and json.loads(old) != payload:
                raise ValueError("IDEMPOTENCY_CONFLICT")
            if old:
                return
            c.execute(
                text("INSERT INTO commands VALUES(:i,:p,'PENDING',NULL,:t)"),
                {"i": key, "p": json.dumps(payload), "t": iso(utcnow())},
            )

    def pending(self) -> list[dict]:
        with self.engine.connect() as c:
            rows = c.execute(
                text("SELECT * FROM commands WHERE status='PENDING' ORDER BY created")
            ).mappings()
            return [{**r, "payload": json.loads(r["payload"])} for r in rows]

    def command(self, key: str) -> dict | None:
        with self.engine.connect() as c:
            r = (
                c.execute(text("SELECT id,status,result FROM commands WHERE id=:i"), {"i": key})
                .mappings()
                .first()
            )
            return dict(r) if r else None
