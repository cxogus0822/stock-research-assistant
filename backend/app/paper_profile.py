"""Immutable PAPER experiment identity and restart checks; no broker or Store access."""

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from backend.app.config import Settings
from backend.app.strategies import STRATEGIES

ROOT = Path(__file__).resolve().parents[2]
SOURCE_FILES = (
    "backend/app/paper_profile.py", "backend/app/engine.py", "backend/app/portfolio.py",
    "backend/app/execution.py", "backend/app/strategies.py", "backend/app/risk.py",
    "backend/app/entry_history.py", "backend/app/paper_price_risk.py", "backend/app/microstructure.py",
    "backend/app/paper_broker_transport.py", "backend/app/config.py", "backend/app/domain.py",
    "backend/app/market.py", "backend/app/orders.py", "backend/app/storage.py",
    "backend/app/toss.py", "backend/app/price_validation.py", "backend/app/runtime_history_repair.py",
    "backend/app/directional.py", "backend/app/market_capture.py", "requirements-lock.txt",
    "backend/app/broker_coordination.py",
    "backend/app/broker_http.py",
    "backend/app/broker_stream.py",
    "backend/app/broker_runtime.py",
    "backend/app/broker_guard.py",
    "backend/app/paper_runtime.py",
)
# Schema 1's list is deliberately unchanged. Noise execution uses its dedicated
# raw-evidence preflight and persistent lifecycle; generic entry points stay closed.
NOISE_SOURCE_FILES = SOURCE_FILES + (
    "backend/app/sourced_strategies.py", "backend/app/runtime_noise_area.py",
    "backend/app/paper_noise_area.py", "backend/app/paper_noise_context.py",
    "backend/app/paper_noise_inputs.py", "backend/app/paper_noise_actions_gate.py",
    "backend/app/paper_noise_session.py", "backend/app/paper_noise_engine.py",
    "backend/app/noise_toss_parser.py", "backend/app/noise_toss_history.py",
    "backend/app/noise_toss_archive.py", "backend/app/noise_actions_archive.py",
    "backend/app/noise_target_actions.py", "backend/app/noise_actions_collection.py",
    "backend/app/noise_evidence_archive.py",
    "backend/app/noise_yahoo_parser.py",
    "backend/app/noise_input_collection.py", "backend/app/paper_noise_process.py",
    "backend/app/paper_noise_capture.py", "backend/app/broker_process.py",
    "backend/app/research_runs.py", "backend/app/market_journal.py", "scripts/noise_paper.py",
    "backend/app/noise_runtime_observations.py",
    "backend/app/paper_reference_fx.py", "backend/app/paper_noise_campaign.py",
    "scripts/noise_paper_campaign.py",
)
NOISE_UNAVAILABLE = "PAPER_NOISE_ENGINE_NOT_IMPLEMENTED"
LIVE_KEYS = {"schema_version", "paper_profile_id", "armed", "available", "paused", "phase", "orders", "heartbeat"}
PROFILE_KEYS = {"schema_version", "profile_id", "created_at", "mode", "reference_krw", "reference_fx",
                "fx_as_of", "fx_source", "initial_usd", "conversion_rounding", "symbol", "strategy",
                "settings", "code_sha256", "sha256"}


class PaperProfileError(ValueError):
    """Stable public error codes, without account or credential content."""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _fail(code="PAPER_LEDGER_INCONSISTENT"):
    raise PaperProfileError(code)


def _aware(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            _fail("PAPER_PROFILE_TIMEZONE_REQUIRED")
        return parsed
    except (ValueError, TypeError, AttributeError):
        _fail("PAPER_PROFILE_TIMEZONE_REQUIRED")


def _profile_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value):
        _fail("INVALID_PAPER_PROFILE_ID")


def _directory(base, profile_id):
    _profile_id(profile_id)
    base = Path(base).resolve()
    directory = base / profile_id
    if directory.resolve() != directory or not directory.resolve().is_relative_to(base):
        _fail("PAPER_PROFILE_PATH_INVALID")
    return directory


def _sources(source_paths=None, *, schema_version=1):
    if type(schema_version) is not int or schema_version not in (1, 2):
        _fail("PAPER_PROFILE_INVALID")
    files = SOURCE_FILES if schema_version == 1 else NOISE_SOURCE_FILES
    paths = source_paths if source_paths is not None else {name: ROOT / name for name in files}
    if not isinstance(paths, dict) or not paths:
        _fail("PAPER_PROFILE_SOURCES_REQUIRED")
    for name in paths:
        if (not isinstance(name, str) or not Path(name).parts
                or Path(name).is_absolute() or ".." in Path(name).parts):
            _fail("PAPER_PROFILE_SOURCE_PATH_INVALID")
    return {name: Path(path) for name, path in paths.items()}


def source_hashes(source_paths=None, *, schema_version=1):
    return {name: hashlib.sha256(path.read_bytes()).hexdigest()
            for name, path in _sources(source_paths, schema_version=schema_version).items()}


def reference_capital(reference_fx):
    try:
        if isinstance(reference_fx, bool):
            _fail("INVALID_REFERENCE_FX")
        fx = Decimal(str(reference_fx))
        if not fx.is_finite() or fx <= 0:
            _fail("INVALID_REFERENCE_FX")
        usd = (Decimal("1000000") / fx).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
        if usd <= 0 or not math.isfinite(float(usd)):
            _fail("INVALID_REFERENCE_CAPITAL")
        return fx, usd
    except PaperProfileError:
        raise
    except (InvalidOperation, ValueError, OverflowError):
        _fail("INVALID_REFERENCE_FX")


def _settings(public, *, credentials=None, database=None):
    values = {name: field.get_default(call_default_factory=True) for name, field in Settings.model_fields.items()}
    expected = set(Settings(_env_file=None, **values).public())
    if not isinstance(public, dict) or set(public) != expected:
        _fail("PAPER_PROFILE_SETTINGS_INVALID")
    values.update(public)
    if credentials is not None:
        for key in ("toss_client_id", "toss_client_secret", "toss_account_seq"):
            values[key] = getattr(credentials, key)
    values["database_url"] = "sqlite:///" + str(database) if database is not None else "sqlite:///:memory:"
    try:
        settings = Settings(_env_file=None, **values)
    except ValueError:
        _fail("PAPER_PROFILE_SETTINGS_INVALID")
    if (settings.data_source != "toss" or not settings.dry_run or settings.allow_kill_liquidation
            or canonical(settings.public()) != canonical(public)):
        _fail("PAPER_PROFILE_SETTINGS_INVALID")
    return settings


def _noise_metadata():
    return dict(schema_version=1, execution_version="noise-area-paper-v1",
                input_policy_version="noise-paper-inputs-v2",
                action_policy="soxl-current-day-provider-observed-v1", input_interval_minutes=1)


def _validate_profile(profile):
    if not isinstance(profile, dict):
        _fail("PAPER_PROFILE_INVALID")
    schema = profile.get("schema_version")
    keys = PROFILE_KEYS | {"noise_area"} if schema == 2 else PROFILE_KEYS
    if set(profile) != keys:
        _fail("PAPER_PROFILE_INVALID")
    body = {key: value for key, value in profile.items() if key != "sha256"}
    if hashlib.sha256(canonical(body).encode()).hexdigest() != profile["sha256"]:
        _fail("PAPER_PROFILE_HASH_MISMATCH")
    _profile_id(profile["profile_id"])
    _aware(profile["created_at"])
    _aware(profile["fx_as_of"])
    _, usd = reference_capital(profile["reference_fx"])
    if (type(schema) is not int or schema not in (1, 2)
            or profile["mode"] != "PERSISTENT_PAPER"
            or profile["reference_krw"] != "1000000" or profile["initial_usd"] != str(usd)
            or profile["conversion_rounding"] != "USD_CENT_FLOOR" or profile["symbol"] != "SOXL"
            or (profile["strategy"] not in STRATEGIES if schema == 1 else profile["strategy"] != "noise_area")
            or not isinstance(profile["fx_source"], str) or not profile["fx_source"].strip()):
        _fail("PAPER_PROFILE_INVALID")
    hashes = profile["code_sha256"]
    if (not isinstance(hashes, dict) or not hashes
            or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
                   for value in hashes.values())):
        _fail("PAPER_PROFILE_INVALID")
    settings = _settings(profile["settings"])
    if Decimal(str(settings.initial_capital)) != usd:
        _fail("PAPER_PROFILE_CAPITAL_CHANGED")
    if schema == 2:
        if (canonical(profile["noise_area"]) != canonical(_noise_metadata())
                or settings.symbols != ("SOXL",) or settings.paper_execution_mode != "MARKET"
                or (settings.max_position_pct, settings.max_risk_per_trade, settings.max_daily_loss)
                != (.20, .005, .02)):
            _fail("PAPER_NOISE_PROFILE_INVALID")


def require_runtime_supported(profile):
    """Generic entry points remain unavailable for dedicated Noise profiles."""
    _validate_profile(profile)
    if profile["schema_version"] == 2:
        _fail(NOISE_UNAVAILABLE)


def profile_fingerprint(profile):
    """Return the validated permanent identity; per-day input references are absent."""
    _validate_profile(profile)
    return profile["sha256"]


def noise_profile_metadata(profile):
    """Copy stable execution/input policy metadata without granting execution."""
    _validate_profile(profile)
    if profile["schema_version"] != 2:
        _fail("PAPER_NOISE_PROFILE_REQUIRED")
    return json.loads(canonical(profile["noise_area"]))


def _write_new(path, value):
    with path.open("x", encoding="utf-8") as output:
        output.write(canonical(value) + "\n")
    path.chmod(0o600)


def create_profile(base, profile_id, *, reference_fx, fx_as_of, fx_source, strategy, settings,
                   source_paths=None):
    """Initialize once. Existing profiles are never overwritten, funded again, or migrated."""
    if strategy not in STRATEGIES or not isinstance(settings, Settings):
        _fail("PAPER_PROFILE_STRATEGY_INVALID")
    fx, usd = reference_capital(reference_fx)
    _aware(fx_as_of)
    if not isinstance(fx_source, str) or not fx_source.strip():
        _fail("REFERENCE_METADATA_REQUIRED")
    public = settings.public()
    public.update(data_source="toss", dry_run=True, initial_capital=float(usd), allow_kill_liquidation=False)
    _settings(public)
    body = dict(schema_version=1, profile_id=profile_id, created_at=datetime.now(timezone.utc).isoformat(),
                mode="PERSISTENT_PAPER", reference_krw="1000000", reference_fx=str(fx), fx_as_of=fx_as_of,
                fx_source=fx_source, initial_usd=str(usd), conversion_rounding="USD_CENT_FLOOR",
                symbol="SOXL", strategy=strategy, settings=public, code_sha256=source_hashes(source_paths))
    profile = {**body, "sha256": hashlib.sha256(canonical(body).encode()).hexdigest()}
    _validate_profile(profile)
    directory = _directory(base, profile_id)
    try:
        directory.mkdir(parents=True, mode=0o700, exist_ok=False)
        _write_new(directory / "profile.json", profile)
    except FileExistsError:
        _fail("PAPER_PROFILE_ALREADY_EXISTS")
    return profile


def create_noise_profile(base, profile_id, *, reference_fx, fx_as_of, fx_source, settings,
                         source_paths=None):
    """Create schema-2 metadata once; this neither funds a ledger nor enables Noise.

    Daily context IDs, action observations and source timestamps belong to the
    future separate day ledger, never this permanent capital/profile identity.
    """
    if not isinstance(settings, Settings):
        _fail("PAPER_PROFILE_SETTINGS_INVALID")
    fx, usd = reference_capital(reference_fx)
    _aware(fx_as_of)
    if not isinstance(fx_source, str) or not fx_source.strip():
        _fail("REFERENCE_METADATA_REQUIRED")
    public = settings.public()
    public.update(data_source="toss", dry_run=True, initial_capital=float(usd), allow_kill_liquidation=False,
                  symbols=["SOXL"], paper_execution_mode="MARKET", max_position_pct=.20,
                  max_risk_per_trade=.005, max_daily_loss=.02)
    _settings(public)
    body = dict(schema_version=2, profile_id=profile_id, created_at=datetime.now(timezone.utc).isoformat(),
                mode="PERSISTENT_PAPER", reference_krw="1000000", reference_fx=str(fx), fx_as_of=fx_as_of,
                fx_source=fx_source, initial_usd=str(usd), conversion_rounding="USD_CENT_FLOOR",
                symbol="SOXL", strategy="noise_area", settings=public,
                code_sha256=source_hashes(source_paths, schema_version=2), noise_area=_noise_metadata())
    profile = {**body, "sha256": hashlib.sha256(canonical(body).encode()).hexdigest()}
    _validate_profile(profile)
    directory = _directory(base, profile_id)
    try:
        directory.mkdir(parents=True, mode=0o700, exist_ok=False)
        _write_new(directory / "profile.json", profile)
    except FileExistsError:
        _fail("PAPER_PROFILE_ALREADY_EXISTS")
    return profile


def load_profile(base, profile_id, *, source_paths=None):
    directory = _directory(base, profile_id)
    profile = json.loads((directory / "profile.json").read_text(encoding="utf-8"))
    _validate_profile(profile)
    if profile["profile_id"] != profile_id:
        _fail("PAPER_PROFILE_ID_MISMATCH")
    validate_source_hashes(profile, source_paths=source_paths)
    return profile


def validate_source_hashes(profile, *, source_paths=None):
    _validate_profile(profile)
    if source_hashes(source_paths, schema_version=profile["schema_version"]) != profile["code_sha256"]:
        _fail("PAPER_PROFILE_SOURCE_CHANGED")


def profile_database_path(base, profile):
    _validate_profile(profile)
    path = _directory(base, profile["profile_id"]) / "paper.db"
    if path.is_symlink() or path.resolve() != path:
        _fail("PAPER_PROFILE_PATH_INVALID")
    return path


def settings_for_profile(base, profile, credential_settings):
    """All risk/cost inputs come from the profile; only credentials come from the caller."""
    return _settings(profile["settings"], credentials=credential_settings,
                     database=profile_database_path(base, profile))


def _noise_boot_binding(value):
    keys = {"inputs_archive_id", "context_sha256", "day", "action_checkpoint"}
    if type(value) is not dict or set(value) not in (keys, keys | {"closed_sessions"}):
        _fail("PAPER_NOISE_BOOT_BINDING_INVALID")
    for key in ("inputs_archive_id", "context_sha256"):
        if type(value[key]) is not str or re.fullmatch(r"[a-f0-9]{64}", value[key]) is None:
            _fail("PAPER_NOISE_BOOT_BINDING_INVALID")
    try:
        day = datetime.fromisoformat(value["day"])
        if type(value["day"]) is not str or day.date().isoformat() != value["day"]:
            raise ValueError
    except (ValueError, TypeError):
        _fail("PAPER_NOISE_BOOT_BINDING_INVALID")
    point = value["action_checkpoint"]
    if (type(point) is not dict or set(point) != {"context_sha256", "head", "count"}
            or point["context_sha256"] != value["context_sha256"]
            or type(point["head"]) is not str or re.fullmatch(r"[a-f0-9]{64}", point["head"]) is None
            or type(point["count"]) is not int or not 1 <= point["count"] <= 512):
        _fail("PAPER_NOISE_BOOT_BINDING_INVALID")
    if "closed_sessions" in value:
        closed = value["closed_sessions"]
        if (type(closed) is not dict or set(closed) != {"head", "count"}
                or type(closed["count"]) is not int or not 1 <= closed["count"] <= 512
                or type(closed["head"]) is not str
                or re.fullmatch(r"[a-f0-9]{64}", closed["head"]) is None):
            _fail("PAPER_NOISE_BOOT_BINDING_INVALID")
    return json.loads(canonical(value))


def _create_boot_audit(base, profile, *, source_paths, noise_binding=None):
    validate_source_hashes(profile, source_paths=source_paths)
    directory = _directory(base, profile["profile_id"]) / "boots" / uuid4().hex
    directory.mkdir(parents=True, mode=0o700, exist_ok=False)
    for name, source in _sources(source_paths, schema_version=profile["schema_version"]).items():
        raw = source.read_bytes()
        if hashlib.sha256(raw).hexdigest() != profile["code_sha256"][name]:
            _fail("PAPER_PROFILE_SOURCE_CHANGED")
        target = directory / "code" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            output.write(raw)
        target.chmod(0o600)
    value = {"schema_version": profile["schema_version"], "profile_id": profile["profile_id"],
        "profile_sha256": profile["sha256"], "started_at": datetime.now(timezone.utc).isoformat(),
        "code_sha256": profile["code_sha256"], "capital_reinitialized": False}
    if noise_binding is not None:
        value["noise_binding"] = noise_binding
    _write_new(directory / "boot.json", value)
    return directory


def create_boot_audit(base, profile, *, source_paths=None):
    """Record a generic boot without touching the shared PAPER ledger."""
    require_runtime_supported(profile)
    return _create_boot_audit(base, profile, source_paths=source_paths)


def create_noise_boot_audit(base, profile, *, noise_binding, source_paths=None):
    """Dedicated verified Noise caller records its per-boot input observation."""
    noise_profile_metadata(profile)
    binding = _noise_boot_binding(noise_binding)
    return _create_boot_audit(base, profile, source_paths=source_paths, noise_binding=binding)


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        _fail()
    return Decimal(str(value))


def _close(actual, expected):
    if abs(_number(actual) - expected) > Decimal("0.000001"):
        _fail()


def _indexed(rows):
    if not isinstance(rows, (list, tuple)) or any(not isinstance(row, dict) for row in rows):
        _fail()
    if any(not isinstance(row.get("id"), str) or not row["id"] for row in rows):
        _fail()
    result = {row["id"]: row for row in rows}
    if len(result) != len(rows):
        _fail()
    return result


def _validate_accounting(profile, state, *, live_states=(), live_orders=(), broker_intents=(), live_reviews=(),
                    paper_orders=None, paper_fills=None, paper_trades=None, allow_new=False):
    """Shared accounting proof; only the reviewed public validators call this."""
    if live_orders or broker_intents or live_reviews or len(live_states) > 1:
        _fail("PAPER_ONLY_REQUIRES_SEPARATE_LEDGER")
    for live in live_states:
        if (not isinstance(live, dict) or set(live) != LIVE_KEYS
                or type(live["schema_version"]) is not int or live["schema_version"] != 1
                or live["paper_profile_id"] != profile["profile_id"] or live["armed"] is not False
                or live["available"] is not False or live["paused"] is not True
                or live["phase"] != "PAPER_ONLY" or live["orders"] != []):
            _fail("PAPER_ONLY_REQUIRES_SEPARATE_LEDGER")
        _aware(live["heartbeat"])
    if state is None:
        if allow_new and not any((paper_orders, paper_fills, paper_trades)):
            return
        _fail("PAPER_LEDGER_MISSING")
    try:
        if (state["source"] != "toss" or state["mode"] != "DRY RUN"
                or state.get("paper_profile_id") != profile["profile_id"]
                or state["strategy"] != profile["strategy"]
                or state.get("execution_mode", profile["settings"]["paper_execution_mode"])
                != profile["settings"]["paper_execution_mode"]
                or canonical(state["config"]) != canonical(profile["settings"])
                or _number(state["initial_capital"]) != Decimal(profile["initial_usd"])):
            _fail("PAPER_LEDGER_PROFILE_MISMATCH")
        orders, fills, trades = (_indexed(state[key]) for key in ("orders", "fills", "trades"))
        for saved, current in ((paper_orders, orders), (paper_fills, fills), (paper_trades, trades)):
            if saved is not None and canonical(_indexed(saved)) != canonical(current):
                _fail("PAPER_LEDGER_RECORD_MISMATCH")
        quantities = {order_id: 0 for order_id in orders}
        cash, fees = Decimal(profile["initial_usd"]), Decimal(0)
        quantity, average, entry_fees = 0, Decimal(0), Decimal(0)
        realized, entry_time, sell_ids = Decimal(0), None, set()
        for fill in state["fills"]:
            order = orders[fill["order_id"]]
            count, price, fee = fill["quantity"], _number(fill["price"]), _number(fill["fees"])
            if (type(count) is not int or count <= 0 or price <= 0 or fee < 0
                    or fill["symbol"] != "SOXL" or fill["side"] != order["side"]
                    or _aware(fill["time"]) <= _aware(order["created"])):
                _fail()
            quantities[fill["order_id"]] += count
            fees += fee
            if fill["side"] == "BUY":
                if quantity == 0:
                    entry_time = fill["time"]
                average = (average * quantity + price * count) / (quantity + count)
                quantity += count
                entry_fees += fee
                cash -= count * price + fee
            elif fill["side"] == "SELL" and count <= quantity:
                allocated = entry_fees * count / quantity
                net = (price - average) * count - allocated - fee
                realized += net
                sell_ids.add(fill["id"])
                trade = trades[fill["id"]]
                if trade["quantity"] != count or trade["symbol"] != "SOXL":
                    _fail()
                _close(trade["net_pnl"], net)
                _close(trade["fees"], allocated + fee)
                cash += count * price - fee
                quantity -= count
                entry_fees -= allocated
                if quantity == 0:
                    average, entry_fees, entry_time = Decimal(0), Decimal(0), None
            else:
                _fail()
            if cash < Decimal("-0.000001"):
                _fail()
        if set(trades) != sell_ids:
            _fail()
        for order_id, order in orders.items():
            if (order.get("mode") != "PAPER" or order.get("symbol") != "SOXL"
                    or order["side"] not in ("BUY", "SELL") or type(order["quantity"]) is not int
                    or order["quantity"] <= 0 or type(order["filled"]) is not int
                    or not 0 <= order["filled"] <= order["quantity"]
                    or order["filled"] != quantities[order_id]):
                _fail()
        position = state["position"]
        if (type(position["quantity"]) is not int or position["quantity"] != quantity
                or position["entry_time"] != entry_time):
            _fail()
        for actual, expected in ((state["cash"], cash), (state["fees"], fees), (state["realized"], realized),
                (position["average_price"], average), (position["entry_fees"], entry_fees)):
            _close(actual, expected)
    except PaperProfileError:
        raise
    except (KeyError, TypeError, ValueError, ArithmeticError):
        _fail()


def validate_ledger(profile, state, *, live_states=(), live_orders=(), broker_intents=(), live_reviews=(),
                    paper_orders=None, paper_fills=None, paper_trades=None, allow_new=False):
    """Generic ledger validation keeps dedicated Noise execution unavailable."""
    require_runtime_supported(profile)
    return _validate_accounting(profile, state, live_states=live_states, live_orders=live_orders,
        broker_intents=broker_intents, live_reviews=live_reviews, paper_orders=paper_orders,
        paper_fills=paper_fills, paper_trades=paper_trades, allow_new=allow_new)


def validate_noise_ledger(profile, state, *, binding, live_states=(), live_orders=(),
                          broker_intents=(), live_reviews=(), paper_orders=None,
                          paper_fills=None, paper_trades=None):
    """Accounting proof after the dedicated raw/Noise snapshot preflight.

    binding must be the result of validate_noise_bundle on these same rows.
    This helper is not a replacement for its raw archive and strategy proof.
    """
    noise_profile_metadata(profile)
    if (type(binding) is not dict or set(binding) != {"inputs_archive_id", "context_sha256", "day"}
            or type(state) is not dict or type(state.get("noise_runtime")) is not dict
            or type(state.get("noise_area")) is not dict
            or binding["inputs_archive_id"] != state["noise_runtime"].get("inputs_archive_id")
            or binding["context_sha256"] != state["noise_runtime"].get("context_sha256")
            or binding["context_sha256"] != state["noise_area"].get("context_sha256")
            or binding["day"] != state["noise_area"].get("day")
            or state.get("enabled_strategies") != ["noise_area"]
            or state.get("directional_migrated") is not True):
        _fail("PAPER_NOISE_BINDING_REQUIRED")
    _noise_boot_binding({**binding, "action_checkpoint": state["noise_runtime"]["action_checkpoint"]})
    _validate_accounting(profile, state, live_states=live_states, live_orders=live_orders,
        broker_intents=broker_intents, live_reviews=live_reviews, paper_orders=paper_orders,
        paper_fills=paper_fills, paper_trades=paper_trades, allow_new=False)
