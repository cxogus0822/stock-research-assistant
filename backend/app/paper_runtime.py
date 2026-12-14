"""One-writer persistent PAPER lifecycle. No CLI or service activation.

The caller supplies an engine factory and may explicitly borrow a read-only shared
broker session. CLEAN requires the engine and client/session cleanup to finish.
Crashed/failed ledgers require review, never automatic adoption, funding, or repair.
"""

import asyncio
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
from contextlib import AsyncExitStack, closing, contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

from backend.app.paper_profile import (
    PaperProfileError,
    _noise_boot_binding,
    _settings,
    canonical,
    create_boot_audit,
    create_noise_boot_audit,
    create_noise_profile,
    create_profile,
    load_profile,
    noise_profile_metadata,
    profile_database_path,
    require_runtime_supported,
    settings_for_profile,
    validate_ledger,
    validate_noise_ledger,
    validate_source_hashes,
)
from backend.app.portfolio import initial_state
from backend.app.storage import Store

HEALTH_KEYS = frozenset({
    "heartbeat", "last_tick", "quotes", "ws_status", "toss_status", "last_block",
    "microstructure", "paper_price_risk", "price_validation", "market_journal",
})
RUNTIME_KEYS = frozenset({
    "schema_version", "profile_id", "profile_sha256", "phase", "active_boot_id",
    "fatal_code", "initialized_at", "last_started_at", "last_clean_stop_at",
})
FATAL_CODES = frozenset({"PAPER_WORKER_FAILED", "PAPER_WORKER_CANCELLED"})
TABLES = {"state", "records", "commands", "worker_health", "order_record_history"}
TRIGGERS = {"order_history_no_update", "order_history_no_delete", "order_history_no_replace"}
CLIENT_CLOSE_TIMEOUT = 5.0
NOISE_LIFECYCLE_SEALS = "noise_rollover_lifecycles"


class PaperRuntimeError(PaperProfileError):
    """Public fixed error code without account or transport details."""


def _fail(code):
    raise PaperRuntimeError(code)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _time(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError
        return parsed
    except (AttributeError, TypeError, ValueError):
        _fail("PAPER_RUNTIME_TIME_INVALID")



def _normalized_noise_options(options):
    keys = {"inputs_base", "inputs_id", "history_base", "actions_base"}
    if (type(options) is not dict or set(options) != keys
            or type(options["inputs_id"]) is not str
            or re.fullmatch(r"[a-f0-9]{64}", options["inputs_id"]) is None):
        _fail("PAPER_NOISE_OPTIONS_REQUIRED")
    try:
        result = {key: Path(options[key]).absolute() for key in keys if key != "inputs_id"}
    except (ValueError, TypeError):
        _fail("PAPER_NOISE_OPTIONS_REQUIRED")
    result["inputs_id"] = options["inputs_id"]
    return result


def _runtime_options(profile, options):
    if profile.get("schema_version") != 2:
        require_runtime_supported(profile)
        if options is not None:
            _fail("PAPER_NOISE_PROFILE_REQUIRED")
        return None
    noise_profile_metadata(profile)
    if options is None:
        require_runtime_supported(profile)  # The generic path remains closed.
    return _normalized_noise_options(options)


def _noise_binding(state):
    return {"inputs_archive_id": state["noise_runtime"]["inputs_archive_id"],
            "context_sha256": state["noise_runtime"]["context_sha256"],
            "day": state["noise_area"]["day"]}


def _noise_boot(state):
    value = {**_noise_binding(state),
             "action_checkpoint": state["noise_runtime"]["action_checkpoint"]}
    if "closed_sessions" in state["noise_runtime"]:
        value["closed_sessions"] = state["noise_runtime"]["closed_sessions"]
    return _noise_boot_binding(value)


def _validate_noise_boot_records(profile, lifecycle, records, catalog):
    if profile["schema_version"] != 2:
        return
    contexts = catalog["contexts"]
    closes = catalog["close_records"]
    for event_id, value in lifecycle.items():
        saved = _noise_boot_binding(value["noise_boot"])
        binding = {key: saved[key] for key in ("inputs_archive_id", "context_sha256", "day")}
        matches = [(index, context) for index, context in enumerate(contexts)
                   if context["binding"] == binding]
        if len(matches) != 1:
            _fail("PAPER_NOISE_BOOT_BINDING_INVALID")
        index, context = matches[0]
        if context["closed_at"] is not None:
            if value.get("phase") == "FATAL":
                _fail("PAPER_NOISE_BOOT_CLOSE_MISSING")
            if value.get("phase") == "ACTIVE":
                clean = lifecycle.get(event_id.removesuffix(":active") + ":clean")
                if clean is None or clean.get("phase") != "CLEAN":
                    _fail("PAPER_NOISE_BOOT_CLOSE_MISSING")
        point = saved["action_checkpoint"]
        nodes = context["action_records"][:point["count"]]
        started = _time(value["last_started_at"] or value["initialized_at"])
        stopped = _time(value["last_clean_stop_at"]) if value["last_clean_stop_at"] else started
        if (len(nodes) != point["count"] or nodes[-1]["id"] != point["head"]
                or any(_time(node["evaluated_at"]) > started for node in nodes)
                or context["closed_at"] is not None
                and max(started, stopped) > _time(context["closed_at"])):
            _fail("PAPER_NOISE_BOOT_BINDING_INVALID")
        if index == 0:
            if "closed_sessions" in saved:
                _fail("PAPER_NOISE_BOOT_BINDING_INVALID")
        elif (saved.get("closed_sessions") != {"head": closes[index - 1]["id"], "count": index}
                or started < _time(closes[index - 1]["sealed_at"])):
            _fail("PAPER_NOISE_BOOT_BINDING_INVALID")

def _validate_noise_lifecycle_seals(lifecycle, records, catalog):
    """A rollover pins all preceding lifecycle rows, including entire old boots."""
    seals = records.get(NOISE_LIFECYCLE_SEALS, {})
    if set(seals) != {close["id"] for close in catalog["close_records"]}:
        _fail("PAPER_NOISE_LIFECYCLE_SEAL_INVALID")
    for key, saved in seals.items():
        if (type(saved) is not dict or set(saved) != {"id", "version", "event_ids", "sha256"}
                or saved["id"] != key or saved["version"] != "noise-lifecycle-seal-v1"
                or type(saved["event_ids"]) is not list or not saved["event_ids"]
                or any(type(event) is not str for event in saved["event_ids"])):
            _fail("PAPER_NOISE_LIFECYCLE_SEAL_INVALID")
        keys = saved["event_ids"]
        if keys != sorted(set(keys)) or not set(keys).issubset(lifecycle):
            _fail("PAPER_NOISE_LIFECYCLE_SEAL_INVALID")
        digest = hashlib.sha256(canonical({event: lifecycle[event] for event in keys}).encode()).hexdigest()
        if digest != saved["sha256"]:
            _fail("PAPER_NOISE_LIFECYCLE_SEAL_INVALID")


def _json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _fail("PAPER_LEDGER_JSON_INVALID")
            result[key] = value
        return result

    def invalid(_):
        _fail("PAPER_LEDGER_JSON_INVALID")

    try:
        value = json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)
        if not isinstance(value, dict):
            raise ValueError
        canonical(value)
        return value
    except (ValueError, TypeError, ArithmeticError):
        _fail("PAPER_LEDGER_JSON_INVALID")


def _private_file(path, *, nonempty=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        _fail("PAPER_LEDGER_MISSING")
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
            or (nonempty and info.st_size == 0)):
        _fail("PAPER_RUNTIME_FILE_INVALID")
    return info


def _private_directory(path):
    try:
        info = path.lstat()
    except OSError:
        _fail("PAPER_RUNTIME_DIRECTORY_INVALID")
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        _fail("PAPER_RUNTIME_DIRECTORY_INVALID")


@contextmanager
def profile_writer_lock(base, profile_id):
    """Retain a stable inode across process exits. Never truncate or unlink it."""
    if not isinstance(profile_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", profile_id):
        _fail("INVALID_PAPER_PROFILE_ID")
    base = Path(base).resolve()
    lock_directory = base / ".locks"
    lock_directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    _private_directory(lock_directory)
    directory_fd = os.open(lock_directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    fd = None
    try:
        try:
            fd = os.open(profile_id + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=directory_fd)
        except OSError:
            _fail("PAPER_RUNTIME_LOCK_INVALID")
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            _fail("PAPER_RUNTIME_LOCK_INVALID")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _fail("PAPER_PROFILE_ALREADY_RUNNING")
        yield
    finally:
        if fd is not None:
            os.close(fd)
        os.close(directory_fd)


def _validate_runtime(runtime, profile):
    expected = RUNTIME_KEYS | {"noise_boot"} if profile["schema_version"] == 2 else RUNTIME_KEYS
    if (not isinstance(runtime, dict) or set(runtime) != expected
            or type(runtime["schema_version"]) is not int or runtime["schema_version"] != 1
            or runtime["profile_id"] != profile["profile_id"]
            or runtime["profile_sha256"] != profile["sha256"]
            or runtime["phase"] not in {"CLEAN", "ACTIVE", "FATAL"}):
        _fail("PAPER_RUNTIME_INVALID")
    if profile["schema_version"] == 2:
        _noise_boot_binding(runtime["noise_boot"])
    initialized = _time(runtime["initialized_at"])
    started, stopped = runtime["last_started_at"], runtime["last_clean_stop_at"]
    if started is not None and _time(started) < initialized:
        _fail("PAPER_RUNTIME_INVALID")
    if stopped is not None and (started is None or _time(stopped) < initialized):
        _fail("PAPER_RUNTIME_INVALID")
    if runtime["phase"] == "CLEAN":
        if (runtime["active_boot_id"] is not None or runtime["fatal_code"] is not None
                or (started is None) != (stopped is None)
                or (started is not None and _time(stopped) < _time(started))):
            _fail("PAPER_RUNTIME_INVALID")
    else:
        if (not isinstance(runtime["active_boot_id"], str)
                or not re.fullmatch(r"[a-f0-9]{32}", runtime["active_boot_id"]) or started is None):
            _fail("PAPER_RUNTIME_INVALID")
        if runtime["phase"] == "ACTIVE" and runtime["fatal_code"] is not None:
            _fail("PAPER_RUNTIME_INVALID")
        if runtime["phase"] == "FATAL" and runtime["fatal_code"] not in FATAL_CODES:
            _fail("PAPER_RUNTIME_INVALID")


def _history_check(connection, orders):
    previous = {}
    for kind, key, revision, prior, digest, snap_hash, snapshot, version in connection.execute(
        "SELECT kind,record_id,revision,previous_record_sha256,record_sha256,"
        "snapshot_sha256,snapshot,schema_version FROM order_record_history "
        "ORDER BY kind,record_id,revision"
    ):
        if kind != "orders":
            _fail("PAPER_ONLY_REQUIRES_SEPARATE_LEDGER")
        if (key not in orders or type(revision) is not int or version != 1
                or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or hashlib.sha256(snapshot.encode()).hexdigest() != snap_hash):
            _fail("PAPER_ORDER_HISTORY_INVALID")
        _json(snapshot)
        old_revision, old_digest = previous.get(key, (0, None))
        if revision != old_revision + 1 or prior != old_digest:
            _fail("PAPER_ORDER_HISTORY_INVALID")
        previous[key] = revision, digest
    if set(previous) != set(orders):
        _fail("PAPER_ORDER_HISTORY_INVALID")
    for key, order in orders.items():
        if previous[key][1] != hashlib.sha256(canonical(order).encode()).hexdigest():
            _fail("PAPER_ORDER_HISTORY_INVALID")


def _validate_boot_archives(directory, profile, lifecycle):
    """A durable boot must retain its original code, even when current code matches."""
    boots = {}
    for event_id, value in lifecycle.items():
        if event_id == "initialized":
            continue
        match = re.fullmatch(r"([a-f0-9]{32}):(active|clean|fatal)", event_id)
        if not match or value["phase"] != match[2].upper():
            _fail("PAPER_RUNTIME_AUDIT_INVALID")
        boot_id, phase = match.groups()
        if phase != "clean" and value["active_boot_id"] != boot_id:
            _fail("PAPER_RUNTIME_AUDIT_INVALID")
        boots.setdefault(boot_id, {})[phase] = value
    for boot_id, phases in boots.items():
        if "active" not in phases or ("clean" in phases and "fatal" in phases):
            _fail("PAPER_RUNTIME_AUDIT_INVALID")
        active = phases["active"]
        if any(value["last_started_at"] != active["last_started_at"]
               or value["initialized_at"] != active["initialized_at"] for value in phases.values()):
            _fail("PAPER_RUNTIME_AUDIT_INVALID")
        boot = directory / "boots" / boot_id
        if boot.resolve() != boot:
            _fail("PAPER_BOOT_ARCHIVE_INVALID")
        _private_directory(boot)
        metadata = boot / "boot.json"
        _private_file(metadata, nonempty=True)
        saved = _json(metadata.read_text(encoding="utf-8"))
        expected = {"schema_version": profile["schema_version"], "profile_id": profile["profile_id"],
                    "profile_sha256": profile["sha256"], "code_sha256": profile["code_sha256"],
                    "capital_reinitialized": False, "started_at": saved.get("started_at")}
        if profile["schema_version"] == 2:
            expected["noise_binding"] = active["noise_boot"]
            if any(canonical(value["noise_boot"]) != canonical(active["noise_boot"])
                   for value in phases.values()):
                _fail("PAPER_NOISE_BOOT_BINDING_INVALID")
        if canonical(saved) != canonical(expected) or _time(saved["started_at"]) > _time(active["last_started_at"]):
            _fail("PAPER_BOOT_ARCHIVE_INVALID")
        for name, digest in profile["code_sha256"].items():
            source = boot / "code" / name
            if source.resolve() != source or not source.is_relative_to(boot):
                _fail("PAPER_BOOT_ARCHIVE_INVALID")
            _private_file(source, nonempty=False)
            if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
                _fail("PAPER_BOOT_ARCHIVE_INVALID")


def _read_ledger(path, profile, *, reject_pending, noise_options=None, as_of=None,
                 include_records=False):
    noise_options = _runtime_options(profile, noise_options)
    cutoff = _time(as_of.isoformat() if isinstance(as_of, datetime) else as_of or _now())
    path = Path(path)
    _private_directory(path.parent)
    before = _private_file(path, nonempty=True)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            _private_file(sidecar)
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("BEGIN")
            if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                _fail("PAPER_LEDGER_CORRUPT")
            objects = connection.execute("SELECT type,name FROM sqlite_master").fetchall()
            if (not TABLES.issubset({name for kind, name in objects if kind == "table"})
                    or not TRIGGERS.issubset({name for kind, name in objects if kind == "trigger"})):
                _fail("PAPER_LEDGER_SCHEMA_INVALID")
            rows = connection.execute("SELECT id,payload FROM state").fetchall()
            if len(rows) != 1 or rows[0][0] != 1:
                _fail("PAPER_LEDGER_MISSING")
            state = _json(rows[0][1])
            health = connection.execute("SELECT id,payload FROM worker_health").fetchall()
            if len(health) > 1 or (health and health[0][0] != 1):
                _fail("PAPER_HEALTH_INVALID")
            _time(state["heartbeat"])
            if health:
                update = _json(health[0][1])
                allowed_health = HEALTH_KEYS | {"noise_status"} if noise_options is not None else HEALTH_KEYS
                if not set(update).issubset(allowed_health) or "heartbeat" not in update:
                    _fail("PAPER_HEALTH_INVALID")
                chronological = _time(update["heartbeat"]) >= _time(state["heartbeat"])
                lexical = update["heartbeat"] >= state["heartbeat"]
                # Store.load uses a string comparison. Never let it load a different snapshot.
                if chronological != lexical:
                    _fail("PAPER_HEALTH_TIME_ORDER_INVALID")
                if chronological:
                    state.update(update)
            records = {}
            for kind, key, payload in connection.execute("SELECT kind,id,payload FROM records"):
                value = _json(payload)
                records.setdefault(kind, {})[key] = value
                if kind in {"orders", "fills", "trades"} and value.get("id") != key:
                    _fail("PAPER_LEDGER_RECORD_ID_MISMATCH")
            for kind, key in (("positions", "SOXL"), ("live_state", "main"), ("paper_runtime", "main")):
                if set(records.get(kind, {})) != {key}:
                    _fail("PAPER_LEDGER_RECORD_MISSING")
            runtime = records["paper_runtime"]["main"]
            _validate_runtime(runtime, profile)
            if (canonical(state.get("paper_runtime")) != canonical(runtime)
                    or canonical(state["position"]) != canonical(records["positions"]["SOXL"])):
                _fail("PAPER_LEDGER_RECORD_MISMATCH")
            lifecycle = records.get("paper_lifecycle", {})
            initial = lifecycle.get("initialized")
            if (not initial or initial.get("phase") != "CLEAN"
                    or initial.get("last_started_at") is not None
                    or initial.get("last_clean_stop_at") is not None
                    or initial.get("initialized_at") != runtime["initialized_at"]):
                _fail("PAPER_RUNTIME_AUDIT_MISSING")
            for value in lifecycle.values():
                _validate_runtime(value, profile)
            if runtime not in lifecycle.values():
                _fail("PAPER_RUNTIME_AUDIT_MISSING")
            binding = None
            validator, extra = validate_ledger, {"allow_new": False}
            if noise_options is not None:
                from backend.app.paper_noise_session import validate_noise_catalog
                catalog = validate_noise_catalog(state, _settings(profile["settings"]),
                                                 records, noise_options, cutoff)
                binding = catalog["binding"]
                validator, extra = validate_noise_ledger, {"binding": binding}
                _validate_noise_boot_records(profile, lifecycle, records, catalog)
                _validate_noise_lifecycle_seals(lifecycle, records, catalog)
            _validate_boot_archives(path.parent, profile, lifecycle)
            validator(
                profile, state, live_states=list(records["live_state"].values()),
                live_orders=list(records.get("live_orders", {}).values()),
                broker_intents=list(records.get("broker_intents", {}).values()),
                live_reviews=list(records.get("live_reviews", {}).values()),
                paper_orders=list(records.get("orders", {}).values()),
                paper_fills=list(records.get("fills", {}).values()),
                paper_trades=list(records.get("trades", {}).values()), **extra,
            )
            _history_check(connection, records.get("orders", {}))
            if reject_pending and connection.execute(
                "SELECT 1 FROM commands WHERE status='PENDING' LIMIT 1"
            ).fetchone():
                _fail("PAPER_PENDING_COMMANDS_REQUIRE_REVIEW")
        after = _private_file(path, nonempty=True)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            _fail("PAPER_LEDGER_REPLACED")
        return (state, records) if include_records else state
    except PaperProfileError:
        raise
    except (sqlite3.Error, KeyError, TypeError, ValueError, ArithmeticError, OSError, AttributeError):
        _fail("PAPER_LEDGER_INVALID")


def read_existing_ledger(path, profile, *, noise_options=None, as_of=None):
    """Read a consistent existing SQLite snapshot. Never create, migrate or repair it."""
    return _read_ledger(path, profile, reject_pending=True, noise_options=noise_options, as_of=as_of)


def read_noise_profile_state(base, profile_id, *, inputs_base, history_base, actions_base,
                             source_paths=None, as_of=None):
    """Discover a Noise input ID, then fully verify the existing locked ledger.

    The first SQLite read supplies only an untrusted candidate archive ID. The
    returned state comes exclusively from the complete raw/ledger validator.
    This does not authorize execution, adopt an unclean boot, or open a Store;
    callers must validate again under the execution lifecycle's writer lock.
    """
    with profile_writer_lock(base, profile_id):
        profile = load_profile(base, profile_id, source_paths=source_paths)
        noise_profile_metadata(profile)
        path = profile_database_path(base, profile)

        def file_identity():
            _private_directory(path.parent)
            directory = path.parent.lstat()
            identities = {"directory": (directory.st_dev, directory.st_ino)}
            info = _private_file(path, nonempty=True)
            identities["database"] = (info.st_dev, info.st_ino)
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = Path(str(path) + suffix)
                if sidecar.exists() or sidecar.is_symlink():
                    info = _private_file(sidecar)
                    identities[suffix] = (info.st_dev, info.st_ino)
            return identities

        def verify_identity(expected):
            observed = file_identity()
            # SQLite may create private WAL/SHM sidecars even for mode=ro. Pin
            # newly observed inodes too, while rejecting replacement/removal.
            if any(observed.get(key) != value for key, value in expected.items()):
                _fail("PAPER_LEDGER_REPLACED")
            return observed

        try:
            before = file_identity()
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as connection:
                connection.execute("PRAGMA query_only=ON")
                connection.execute("PRAGMA trusted_schema=OFF")
                connection.execute("BEGIN")
                rows = connection.execute("SELECT id,payload FROM state").fetchall()
                if len(rows) != 1 or rows[0][0] != 1:
                    _fail("PAPER_LEDGER_MISSING")
                candidate = _json(rows[0][1])["noise_runtime"]["inputs_archive_id"]
            options = _normalized_noise_options(dict(inputs_base=inputs_base, inputs_id=candidate,
                history_base=history_base, actions_base=actions_base))
            before = verify_identity(before)
            state = read_existing_ledger(path, profile, noise_options=options, as_of=as_of)
            verify_identity(before)
            if state["noise_runtime"]["inputs_archive_id"] != candidate:
                _fail("PAPER_NOISE_BINDING_REQUIRED")
            return state
        except PaperProfileError:
            raise
        except (sqlite3.Error, KeyError, TypeError, ValueError, ArithmeticError, OSError, AttributeError):
            _fail("PAPER_LEDGER_INVALID")


def _require_clean(state):
    phase = state["paper_runtime"]["phase"]
    if phase != "CLEAN":
        _fail("PAPER_UNCLEAN_SHUTDOWN" if phase == "ACTIVE" else "PAPER_FATAL_REQUIRES_REVIEW")
    if (state.get("running") is not False or state.get("paused") is not True
            or state.get("ws_status") != "DISCONNECTED" or state.get("reconciled") is not False
            or state.get("worker_status") not in {"INITIALIZED", "STOPPED"}):
        _fail("PAPER_CLEAN_STATE_INVALID")


def _save_transition(store, state, runtime, event_id):
    state = deepcopy(state)
    state["paper_runtime"] = deepcopy(runtime)
    state["heartbeat"] = _now()
    store.save(state, records=[
        ("positions", "SOXL", state["position"]),
        ("paper_runtime", "main", runtime),
        ("paper_lifecycle", event_id, runtime),
    ])
    return state


def initialize_profile(base, profile_id, *, reference_fx, fx_as_of, fx_source, strategy,
                       settings, source_paths=None):
    """One funding transaction in a new exclusive profile. Partial failures stay closed."""
    if strategy == "noise_area":
        _fail("PAPER_NOISE_ENGINE_NOT_IMPLEMENTED")
    with profile_writer_lock(base, profile_id):
        profile = create_profile(base, profile_id, reference_fx=reference_fx, fx_as_of=fx_as_of,
            fx_source=fx_source, strategy=strategy, settings=settings, source_paths=source_paths)
        config = settings_for_profile(base, profile, settings)
        path = profile_database_path(base, profile)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.close(fd)
        store = Store(config.database_url)
        try:
            state = initial_state(config)
            now = _now()
            state.update(paper_profile_id=profile_id, strategy=strategy, running=False, paused=True,
                         worker_status="INITIALIZED", history=[], paper_exit_intent=None,
                         execution_mode=config.paper_execution_mode)
            runtime = dict(schema_version=1, profile_id=profile_id, profile_sha256=profile["sha256"],
                phase="CLEAN", active_boot_id=None, fatal_code=None, initialized_at=now,
                last_started_at=None, last_clean_stop_at=None)
            state["paper_runtime"] = runtime
            marker = dict(schema_version=1, paper_profile_id=profile_id, armed=False, available=False,
                          paused=True, phase="PAPER_ONLY", orders=[], heartbeat=now)
            store.save(state, records=[
                ("positions", "SOXL", state["position"]), ("live_state", "main", marker),
                ("paper_runtime", "main", runtime), ("paper_lifecycle", "initialized", runtime),
            ])
        finally:
            store.engine.dispose()
        _require_clean(read_existing_ledger(path, profile))
        return profile


def initialize_noise_profile(base, profile_id, *, reference_fx, fx_as_of, fx_source,
                             settings, noise_options, source_paths=None, as_of=None):
    """Dedicated first funding: raw preflight precedes one atomic ledger save."""
    from backend.app.paper_noise_inputs import load_inputs
    from backend.app.paper_noise_session import prepare_noise_initial_state, validate_noise_catalog

    options = _normalized_noise_options(noise_options)
    cutoff = _time(as_of.isoformat() if isinstance(as_of, datetime) else as_of or _now())
    # No profile directory, lock or mutable database is opened for invalid input.
    load_inputs(options["inputs_base"], options["inputs_id"],
                history_base=options["history_base"], actions_base=options["actions_base"], as_of=cutoff)
    with profile_writer_lock(base, profile_id):
        profile = create_noise_profile(base, profile_id, reference_fx=reference_fx, fx_as_of=fx_as_of,
            fx_source=fx_source, settings=settings, source_paths=source_paths)
        config = settings_for_profile(base, profile, settings)
        path = profile_database_path(base, profile)
        state = initial_state(config)
        state.update(paper_profile_id=profile_id, strategy="noise_area", running=False, paused=True,
                     worker_status="INITIALIZED", history=[], paper_exit_intent=None,
                     execution_mode="MARKET", enabled_strategies=["noise_area"], directional_migrated=True)
        state, records = prepare_noise_initial_state(state, config, options, cutoff)
        rows = {}
        for kind, key, value in records:
            if key in rows.setdefault(kind, {}):
                _fail("PAPER_LEDGER_RECORD_ID_MISMATCH")
            rows[kind][key] = value
        catalog = validate_noise_catalog(state, config, rows, options, cutoff)
        binding = catalog["binding"]
        now = _now()
        runtime = dict(schema_version=1, profile_id=profile_id, profile_sha256=profile["sha256"],
            phase="CLEAN", active_boot_id=None, fatal_code=None, initialized_at=now,
            last_started_at=None, last_clean_stop_at=None, noise_boot=_noise_boot(state))
        state["paper_runtime"] = runtime
        marker = dict(schema_version=1, paper_profile_id=profile_id, armed=False, available=False,
                      paused=True, phase="PAPER_ONLY", orders=[], heartbeat=now)
        validate_noise_ledger(profile, state, binding=binding, live_states=[marker],
                              paper_orders=[], paper_fills=[], paper_trades=[])
        records.extend([("live_state", "main", marker), ("paper_runtime", "main", runtime),
                        ("paper_lifecycle", "initialized", runtime)])
        _validate_runtime(runtime, profile)
        _validate_noise_boot_records(profile, {"initialized": runtime}, rows, catalog)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.close(fd)
        store = Store(config.database_url)
        try:
            store.save(state, records=records, strict_bars=True)
        finally:
            store.engine.dispose()
        _require_clean(read_existing_ledger(path, profile, noise_options=options, as_of=cutoff))
        return profile


def rollover_noise_profile(base, profile_id, *, credential_settings, noise_options,
                           next_inputs_id, as_of, source_paths=None):
    """Advance a CLEAN, flat account without funding or broker access.

    All old raw data, account records and boot archives remain authoritative.
    The previous CLEAN lifecycle event describes its original boot; only the
    next ACTIVE boot will bind to the new context. This API never starts it.
    """
    from backend.app.paper_noise_session import prepare_noise_rollover, validate_noise_catalog

    options = _normalized_noise_options(noise_options)
    next_options = _normalized_noise_options({**options, "inputs_id": next_inputs_id})
    cutoff = _time(as_of.isoformat() if isinstance(as_of, datetime) else as_of).astimezone(timezone.utc)
    with profile_writer_lock(base, profile_id):
        profile = load_profile(base, profile_id, source_paths=source_paths)
        _runtime_options(profile, options)
        path = profile_database_path(base, profile)
        state, rows = _read_ledger(path, profile, reject_pending=True,
                                  noise_options=options, as_of=cutoff, include_records=True)
        _require_clean(state)
        runtime = state["paper_runtime"]
        if cutoff < max(_time(state["heartbeat"]), _time(runtime["initialized_at"]),
                        _time(runtime["last_clean_stop_at"] or runtime["initialized_at"])):
            _fail("PAPER_NOISE_ROLLOVER_TIME_INVALID")
        config = settings_for_profile(base, profile, credential_settings)
        candidate, additions, binding = prepare_noise_rollover(
            state, config, rows, options, next_inputs_id=next_inputs_id, as_of=cutoff)
        candidate["heartbeat"] = cutoff.isoformat()
        merged = deepcopy(rows)
        seen = set()
        allowed = {"noise_input_bindings", "noise_action_observations", "noise_prefix_observations",
                   "noise_session_closes", "orders", "fills", "trades", "positions", "bars"}
        for kind, key, value in additions:
            if kind not in allowed or (kind, key) in seen:
                _fail("PAPER_NOISE_ROLLOVER_RECORD_INVALID")
            seen.add((kind, key))
            previous = merged.setdefault(kind, {}).get(key)
            if previous is not None and canonical(previous) != canonical(value):
                _fail("PAPER_NOISE_ROLLOVER_RECORD_INVALID")
            merged[kind][key] = deepcopy(value)
        catalog = validate_noise_catalog(candidate, config, merged, next_options, cutoff)
        if (catalog["binding"] != binding or candidate.get("paper_runtime") != runtime
                or catalog["closed_sessions"]["count"] != state["noise_runtime"].get(
                    "closed_sessions", {"count": 0})["count"] + 1):
            _fail("PAPER_NOISE_ROLLOVER_BINDING_INVALID")
        _require_clean(candidate)
        close_id = catalog["closed_sessions"]["head"]
        lifecycle_seal = dict(id=close_id, version="noise-lifecycle-seal-v1",
            event_ids=sorted(rows["paper_lifecycle"]),
            sha256=hashlib.sha256(canonical(rows["paper_lifecycle"]).encode()).hexdigest())
        if close_id in merged.get(NOISE_LIFECYCLE_SEALS, {}):
            _fail("PAPER_NOISE_LIFECYCLE_SEAL_INVALID")
        merged.setdefault(NOISE_LIFECYCLE_SEALS, {})[close_id] = lifecycle_seal
        additions.append((NOISE_LIFECYCLE_SEALS, close_id, lifecycle_seal))
        _validate_noise_boot_records(profile, merged["paper_lifecycle"], merged, catalog)
        _validate_noise_lifecycle_seals(merged["paper_lifecycle"], merged, catalog)
        validate_noise_ledger(profile, candidate, binding=binding,
            live_states=list(merged["live_state"].values()),
            live_orders=list(merged.get("live_orders", {}).values()),
            broker_intents=list(merged.get("broker_intents", {}).values()),
            live_reviews=list(merged.get("live_reviews", {}).values()),
            paper_orders=list(merged.get("orders", {}).values()),
            paper_fills=list(merged.get("fills", {}).values()),
            paper_trades=list(merged.get("trades", {}).values()))
        validate_source_hashes(profile, source_paths=source_paths)
        # The first mutable handle follows complete raw/account/lifecycle proof.
        store = Store(config.database_url)
        try:
            fresh_state, fresh_rows = _read_ledger(path, profile, reject_pending=True,
                noise_options=options, as_of=cutoff, include_records=True)
            if (canonical(fresh_state) != canonical(state) or canonical(fresh_rows) != canonical(rows)
                    or canonical(store.load()) != canonical(state)):
                _fail("PAPER_NOISE_ROLLOVER_DRIFT")
            store.save(candidate, records=additions, strict_bars=True)
        finally:
            store.engine.dispose()
        saved = read_existing_ledger(path, profile, noise_options=next_options, as_of=cutoff)
        if canonical(saved) != canonical(candidate):
            _fail("PAPER_NOISE_ROLLOVER_SAVE_MISMATCH")
        return {"binding": deepcopy(binding), "noise_options": deepcopy(next_options)}


class PaperSession:
    """Own one Store and engine run while open_profile holds the writer lock."""

    def __init__(self, base, profile, config, path, store, source_paths, *, noise_options=None):
        self.base, self.profile, self.config = base, profile, config
        self.path, self.store, self.source_paths = path, store, source_paths
        self._noise_options = None if noise_options is None else _normalized_noise_options(noise_options)
        self._used = False
        self._closed = False
        try:
            self._owner_task = asyncio.current_task()
        except RuntimeError:
            self._owner_task = None

    async def run(self, engine_factory, *, broker_runtime=None, broker_transport=None):
        """Own engine execution; a supplied runtime owns its borrowed client's close.

        There is deliberately no production default factory or service launcher. The
        application must separately finish broker coexistence before using real feeds.
        """
        options = _runtime_options(self.profile, self._noise_options)
        from backend.app.broker_runtime import BrokerRuntime
        from backend.app.engine import TradingEngine
        from backend.app.paper_broker_transport import PaperBrokerTransport

        if self._closed or self._used:
            _fail("PAPER_SESSION_NOT_AVAILABLE")
        if self._owner_task is None or asyncio.current_task() is not self._owner_task:
            _fail("PAPER_SESSION_OWNER_REQUIRED")
        if (broker_runtime is not None and not isinstance(broker_runtime, BrokerRuntime)
                or broker_transport is not None and broker_runtime is None
                or options is not None and broker_runtime is None):
            _fail("PAPER_BROKER_RUNTIME_REQUIRED")
        self._used = True
        engine = None
        active = False
        boot_id = None
        try:
            validate_source_hashes(self.profile, source_paths=self.source_paths)
            state = read_existing_ledger(self.path, self.profile, noise_options=options)
            _require_clean(state)
            expected_noise = _noise_binding(state) if options is not None else None
            boot_noise = _noise_boot(state) if options is not None else None
            audit = (create_noise_boot_audit(self.base, self.profile, source_paths=self.source_paths,
                                            noise_binding=boot_noise) if options is not None else
                     create_boot_audit(self.base, self.profile, source_paths=self.source_paths))
            boot_id = audit.name
            runtime = {**state["paper_runtime"], "phase": "ACTIVE", "active_boot_id": boot_id,
                       "last_started_at": _now()}
            if options is not None:
                runtime["noise_boot"] = boot_noise
            _save_transition(self.store, state, runtime, boot_id + ":active")
            active = True
            async with AsyncExitStack() as stack:
                kwargs = {"paper_only": True, "paper_profile_id": self.profile["profile_id"]}
                if options is not None:
                    kwargs["noise_options"] = deepcopy(options)
                if broker_runtime is not None:
                    borrowed = await stack.enter_async_context(broker_runtime.session(
                        self.config, priority="background", read_only=True,
                        transport=PaperBrokerTransport(broker_transport)))
                    kwargs["broker_client"] = borrowed
                engine = engine_factory(self.config, self.store, **kwargs)
                if (not isinstance(engine, TradingEngine) or engine.db is not self.store
                        or engine.paper_only is not True
                        or engine.s.get("paper_profile_id") != self.profile["profile_id"]
                        or canonical(engine.c.public()) != canonical(self.profile["settings"])
                        or broker_runtime is not None and (
                            engine.client is not borrowed
                            or getattr(engine, "_borrowed_client", False) is not True)):
                    _fail("PAPER_ENGINE_IDENTITY_INVALID")
                if options is not None:
                    from backend.app.paper_noise_session import NoisePaperSession
                    aggregate = getattr(engine, "noise", None)
                    if (type(aggregate) is not NoisePaperSession or aggregate.p is not engine.p
                            or aggregate.s is not engine.s or aggregate.store is not self.store
                            or getattr(engine, "noise_binding", None) != expected_noise):
                        _fail("PAPER_NOISE_ENGINE_IDENTITY_INVALID")
                await engine.run()
                if broker_runtime is None and engine.client is not None:
                    # Legacy factories own their client. The shared path instead
                    # lets runtime observe the first close, including any failure.
                    await asyncio.wait_for(engine.client.close(), CLIENT_CLOSE_TIMEOUT)
            # The shared session must have exited before publishing CLEAN.
            validate_source_hashes(self.profile, source_paths=self.source_paths)
            state = read_existing_ledger(self.path, self.profile, noise_options=options)
            runtime = state["paper_runtime"]
            if (runtime["phase"] != "ACTIVE" or runtime["active_boot_id"] != boot_id
                    or state.get("worker_status") != "STOPPED" or state.get("running") is not False
                    or state.get("ws_status") != "DISCONNECTED" or state.get("reconciled") is not False):
                _fail("PAPER_STOP_NOT_CONFIRMED")
            state["paused"] = True
            runtime = {**runtime, "phase": "CLEAN", "active_boot_id": None, "last_clean_stop_at": _now()}
            _save_transition(self.store, state, runtime, boot_id + ":clean")
        except BaseException as error:
            if (broker_runtime is None and engine is not None
                    and isinstance(engine, TradingEngine) and engine.client is not None):
                try:
                    await asyncio.wait_for(engine.client.close(), CLIENT_CLOSE_TIMEOUT)
                except BaseException:
                    pass
            if active:
                # Use only the last durable account state, never the engine's possibly
                # uncommitted fills. If this fails, ACTIVE remains and forbids restart.
                try:
                    state = _read_ledger(self.path, self.profile, reject_pending=False, noise_options=options)
                    runtime = state["paper_runtime"]
                    if runtime["phase"] == "ACTIVE" and runtime["active_boot_id"] == boot_id:
                        code = ("PAPER_WORKER_CANCELLED" if isinstance(error, asyncio.CancelledError)
                                else "PAPER_WORKER_FAILED")
                        runtime = {**runtime, "phase": "FATAL", "fatal_code": code}
                        state.update(running=False, paused=True, reconciled=False, ws_status="DISCONNECTED")
                        _save_transition(self.store, state, runtime, boot_id + ":fatal")
                except BaseException:
                    pass
            if isinstance(error, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            if not active and isinstance(error, PaperProfileError):
                raise
            raise PaperRuntimeError("PAPER_WORKER_FAILED") from None


@contextmanager
def open_profile(base, profile_id, *, credential_settings, source_paths=None, noise_options=None, as_of=None):
    """Lock -> immutable identity -> readonly ledger validation -> mutable Store.

    Use within the same task that awaits session.run(). The context must not exit
    while an independently spawned run task is still active.
    """
    with profile_writer_lock(base, profile_id):
        profile = load_profile(base, profile_id, source_paths=source_paths)
        options = _runtime_options(profile, noise_options)
        path = profile_database_path(base, profile)
        _require_clean(read_existing_ledger(path, profile, noise_options=options, as_of=as_of))
        config = settings_for_profile(base, profile, credential_settings)
        store = Store(config.database_url)
        session = PaperSession(base, profile, config, path, store, source_paths, noise_options=options)
        try:
            # Detect a load/merge discrepancy before any engine is constructed.
            if canonical(store.load()) != canonical(read_existing_ledger(path, profile, noise_options=options, as_of=as_of)):
                _fail("PAPER_STORE_LOAD_MISMATCH")
            yield session
        finally:
            session._closed = True
            store.engine.dispose()
