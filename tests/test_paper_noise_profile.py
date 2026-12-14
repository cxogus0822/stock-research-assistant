"""Noise profile identity only; no authenticated feed, engine activation or ledger funding."""
import hashlib
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from backend.app import paper_profile as profile
from backend.app import paper_runtime as runtime
from tests.test_paper_profile import settings


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 10, 26, 14, 0, tzinfo=timezone.utc)


@pytest.fixture
def source_paths(tmp_path):
    source = tmp_path / "strategy.py"
    source.write_bytes(b"STRATEGY_VERSION = 1\n")
    return {"strategy.py": source}


@pytest.fixture
def noise(tmp_path, source_paths):
    base = tmp_path / "profiles"
    value = profile.create_noise_profile(base, "noise-profile", reference_fx="1352.95",
        fx_as_of="2026-10-26T08:00:00+09:00", fx_source="Synthetic reference assumption",
        settings=settings(), source_paths=source_paths)
    return base, value, source_paths


def rehash(value):
    value["sha256"] = hashlib.sha256(profile.canonical({k: v for k, v in value.items() if k != "sha256"}).encode()).hexdigest()
    return value


def test_schema1_exact_identity_and_settings_remain_unchanged(tmp_path, source_paths, monkeypatch):
    monkeypatch.setattr(profile, "datetime", FixedClock)
    value = profile.create_profile(tmp_path / "profiles", "stable-profile", reference_fx="1352.95",
        fx_as_of="2026-10-26T08:00:00+09:00", fx_source="Synthetic reference assumption",
        strategy="multifactor", settings=settings(), source_paths=source_paths)
    assert value["sha256"] == "1224b569f7585454335073daaf71f10adf18d7ce905e84ae778b4be400f24e93"
    assert set(value) == profile.PROFILE_KEYS and value["schema_version"] == 1
    assert value["settings"]["symbols"] == ["SOXL", "QQQ", "SMH", "NVDA", "AMD", "AVGO"]
    assert profile.profile_fingerprint(value) == value["sha256"]
    profile.require_runtime_supported(value)


def test_noise_creation_freezes_caps_and_single_symbol_without_funding_or_mutating_settings(tmp_path, source_paths):
    requested = settings(max_position_pct=.8, max_risk_per_trade=.05, max_daily_loss=.3,
                         paper_execution_mode="LIMIT_PASSIVE", allow_kill_liquidation=True,
                         toss_client_id="fake-id", toss_client_secret="fake-secret", toss_account_seq="fake-account")
    before = requested.model_dump()
    base = tmp_path / "profiles"
    value = profile.create_noise_profile(base, "noise-profile", reference_fx="1352.95",
        fx_as_of="2026-10-26T08:00:00+09:00", fx_source="Synthetic reference assumption",
        settings=requested, source_paths=source_paths)
    assert requested.model_dump() == before
    assert value["schema_version"] == 2 and value["strategy"] == "noise_area"
    assert value["initial_usd"] == "739.12" and value["reference_krw"] == "1000000"
    assert set(value) == profile.PROFILE_KEYS | {"noise_area"}
    assert value["settings"]["symbols"] == ["SOXL"]
    assert value["settings"]["paper_execution_mode"] == "MARKET"
    assert (value["settings"]["max_position_pct"], value["settings"]["max_risk_per_trade"],
            value["settings"]["max_daily_loss"]) == (.20, .005, .02)
    assert value["settings"]["dry_run"] is True and value["settings"]["data_source"] == "toss"
    assert value["settings"]["allow_kill_liquidation"] is False
    assert not any(secret in profile.canonical(value) for secret in ("fake-id", "fake-secret", "fake-account"))
    assert list((base / "noise-profile").iterdir()) == [base / "noise-profile" / "profile.json"]


def test_profile_metadata_is_copied_and_has_no_per_day_source_or_context_binding(noise):
    base, value, sources = noise
    expected = dict(schema_version=1, execution_version="noise-area-paper-v1",
        input_policy_version="noise-paper-inputs-v2", action_policy="soxl-current-day-provider-observed-v1",
        input_interval_minutes=1)
    assert profile.noise_profile_metadata(value) == expected
    fingerprint = profile.profile_fingerprint(value)
    copied = profile.noise_profile_metadata(value)
    copied["context_sha256"] = "0" * 64
    copied["input_interval_minutes"] = 5
    assert profile.noise_profile_metadata(value) == expected
    assert profile.load_profile(base, value["profile_id"], source_paths=sources) == value
    assert profile.profile_fingerprint(value) == fingerprint


def test_same_profile_cannot_be_recreated_or_recapitalized(noise):
    base, value, sources = noise
    before = (base / value["profile_id"] / "profile.json").read_bytes()
    with pytest.raises(profile.PaperProfileError, match="PAPER_PROFILE_ALREADY_EXISTS"):
        profile.create_noise_profile(base, value["profile_id"], reference_fx="1000",
            fx_as_of=value["fx_as_of"], fx_source="changed", settings=settings(), source_paths=sources)
    assert (base / value["profile_id"] / "profile.json").read_bytes() == before
    assert not profile.profile_database_path(base, value).exists()


@pytest.mark.parametrize("field,value", [("strategy", "multifactor"), ("symbol", "TQQQ"),
    ("schema_version", True), ("context_sha256", "0" * 64), ("day", "2026-10-27"),
    ("actions_archive_id", "0" * 64)])
def test_rehashed_profile_cannot_change_strategy_or_embed_a_daily_identity(noise, field, value):
    _, current, _ = noise
    current = rehash({**deepcopy(current), field: value})
    with pytest.raises(profile.PaperProfileError):
        profile.profile_fingerprint(current)


@pytest.mark.parametrize("key,value", [("schema_version", True), ("execution_version", "unreviewed"),
    ("input_policy_version", "other"), ("action_policy", "unreviewed"),
    ("input_interval_minutes", True), ("input_interval_minutes", 5), ("context_sha256", "0" * 64)])
def test_rehashed_noise_metadata_rejects_wrong_literal_versions_and_day_bindings(noise, key, value):
    _, current, _ = noise
    current = deepcopy(current)
    current["noise_area"][key] = value
    with pytest.raises(profile.PaperProfileError):
        profile.profile_fingerprint(rehash(current))


@pytest.mark.parametrize("key,value", [("symbols", ["SOXL", "QQQ"]), ("symbols", ["TQQQ"]),
    ("paper_execution_mode", "LIMIT_PASSIVE"), ("max_position_pct", .21),
    ("max_risk_per_trade", .006), ("max_daily_loss", .03), ("allow_kill_liquidation", True)])
def test_rehashed_noise_settings_cannot_relax_reviewed_execution_caps(noise, key, value):
    _, current, _ = noise
    current = deepcopy(current)
    current["settings"][key] = value
    with pytest.raises(profile.PaperProfileError):
        profile.profile_fingerprint(rehash(current))


def test_only_credential_inputs_can_change_when_restoring_noise_settings(noise):
    base, value, _ = noise
    restored = profile.settings_for_profile(base, value, settings(initial_capital=99999,
        max_position_pct=.8, toss_client_id="new-id", toss_client_secret="new-secret"))
    assert restored.public() == value["settings"]
    assert restored.toss_client_secret.get_secret_value() == "new-secret"
    assert not profile.profile_database_path(base, value).exists()


def test_schema2_default_source_set_is_separate_and_includes_raw_evidence_controller_and_gate():
    legacy = profile._sources()
    noise = profile._sources(schema_version=2)
    assert set(legacy) == set(profile.SOURCE_FILES)
    assert set(noise) == set(profile.NOISE_SOURCE_FILES)
    assert "backend/app/paper_noise_area.py" not in legacy
    assert {"backend/app/paper_noise_area.py", "backend/app/paper_noise_actions_gate.py",
            "backend/app/paper_noise_context.py", "backend/app/paper_noise_inputs.py",
            "backend/app/noise_actions_archive.py", "backend/app/noise_toss_archive.py",
            "backend/app/sourced_strategies.py"} <= set(noise)


def test_source_change_refuses_schema2_reload(noise):
    base, value, sources = noise
    sources["strategy.py"].write_text("CHANGED\n")
    with pytest.raises(profile.PaperProfileError, match="PAPER_PROFILE_SOURCE_CHANGED"):
        profile.load_profile(base, value["profile_id"], source_paths=sources)


@pytest.mark.parametrize("operation", ["boot", "ledger", "read", "open"])
def test_schema2_activation_refuses_before_store_ledger_reads_or_boot_publication(noise, monkeypatch, operation):
    base, value, sources = noise
    def forbidden(*args, **kwargs):
        pytest.fail("Noise metadata must not reach generic Store or ledger machinery")
    monkeypatch.setattr(runtime, "Store", forbidden)
    if operation == "open":
        monkeypatch.setattr(runtime, "read_existing_ledger", forbidden)
    with pytest.raises(profile.PaperProfileError, match="PAPER_NOISE_ENGINE_NOT_IMPLEMENTED"):
        if operation == "boot":
            profile.create_boot_audit(base, value, source_paths=sources)
        elif operation == "ledger":
            profile.validate_ledger(value, None, allow_new=True)
        elif operation == "read":
            runtime.read_existing_ledger(base / "does-not-exist", value)
        else:
            with runtime.open_profile(base, value["profile_id"], credential_settings=settings(), source_paths=sources):
                pytest.fail("unsupported profile opened")
    assert not (base / value["profile_id"] / "paper.db").exists()
    assert not (base / value["profile_id"] / "boots").exists()


def test_generic_initializer_rejects_noise_before_creating_any_files(tmp_path, source_paths, monkeypatch):
    base = tmp_path / "not-created"
    monkeypatch.setattr(runtime, "Store", lambda *a, **k: pytest.fail("Store must not be reached"))
    with pytest.raises(profile.PaperProfileError, match="PAPER_NOISE_ENGINE_NOT_IMPLEMENTED"):
        runtime.initialize_profile(base, "noise-profile", reference_fx="1352.95",
            fx_as_of="2026-10-26T08:00:00+09:00", fx_source="Synthetic", strategy="noise_area",
            settings=settings(), source_paths=source_paths)
    assert not base.exists()


async def test_direct_session_run_rejects_noise_before_factory_or_runtime_session(noise):
    base, value, sources = noise
    session = runtime.PaperSession(base, value, profile.settings_for_profile(base, value, settings()),
                                   base / "unused.db", object(), sources)
    with pytest.raises(profile.PaperProfileError, match="PAPER_NOISE_ENGINE_NOT_IMPLEMENTED"):
        await session.run(lambda *a, **k: pytest.fail("Engine factory must not be reached"), broker_runtime=object())
    assert not session._used
    assert not (base / value["profile_id"] / "boots").exists()
