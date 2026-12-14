"""Profile/restart accounting using synthetic fills and temporary files only."""

import json
from copy import deepcopy
from decimal import Decimal

import pytest

from backend.app.config import Settings
from backend.app.domain import Bar
from backend.app.paper_profile import (
    PaperProfileError,
    canonical,
    create_boot_audit,
    create_profile,
    load_profile,
    profile_database_path,
    reference_capital,
    settings_for_profile,
    validate_ledger,
)
from backend.app.portfolio import PaperPortfolio


def settings(**overrides):
    values = {name: field.get_default(call_default_factory=True)
              for name, field in Settings.model_fields.items()}
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture
def experiment(tmp_path):
    source = tmp_path / "strategy.py"
    source.write_text("STRATEGY_VERSION = 1\n")
    paths = {"strategy.py": source}
    base = tmp_path / "profiles"
    profile = create_profile(base, "soxl-1000000-v1", reference_fx="1352.95",
        fx_as_of="2026-10-26T08:00:00+09:00", fx_source="Synthetic reference assumption",
        strategy="multifactor", settings=settings(), source_paths=paths)
    return base, profile, paths


def partial_portfolio(experiment):
    base, profile, _ = experiment
    p = PaperPortfolio(settings_for_profile(base, profile, settings()), observe_directional=False)
    p.s.update(paper_profile_id=profile["profile_id"], strategy=profile["strategy"])
    order = p.order("BUY", 3, 42, "2026-10-26T14:00:00+00:00", ["test"], mode="MARKET")
    for second, volume in ((1, 100), (2, 200)):
        bar = Bar("SOXL", f"2026-10-26T14:00:{second:02d}+00:00", 42, 42, 42, 42, volume, "toss_tick")
        p.execute_pending(bar, bid=41.99, ask=42.01)
    assert order["filled"] == 3
    exit_order = p.order("SELL", 3, 42, "2026-10-26T14:00:02+00:00", ["test"], mode="MARKET")
    p.execute_pending(Bar("SOXL", "2026-10-26T14:00:03+00:00", 42, 42, 42, 42, 100, "toss_tick"),
                      bid=41.99, ask=42.01)
    assert exit_order["status"] == "PARTIALLY_FILLED"
    p.s["paper_exit_intent"] = {"reason": "STOP_LOSS_ON_TRADE", "created": "2026-10-26T14:00:02+00:00"}
    p.s.update(kill_level=2, paused=True)
    return p


def marker(profile):
    return dict(schema_version=1, paper_profile_id=profile["profile_id"], armed=False,
                available=False, paused=True, phase="PAPER_ONLY", orders=[],
                heartbeat="2026-10-26T14:00:03+00:00")


@pytest.mark.parametrize("value", [True, "0", "-1", "NaN", "Infinity", "bad", "1e999"])
def test_invalid_reference_fx_is_rejected(value):
    with pytest.raises(PaperProfileError):
        reference_capital(value)


def test_reference_budget_is_initialized_once_and_boots_do_not_touch_it(experiment):
    base, profile, paths = experiment
    assert reference_capital("1352.95") == (Decimal("1352.95"), Decimal("739.12"))
    assert profile["initial_usd"] == "739.12" and profile["reference_krw"] == "1000000"
    saved = (base / profile["profile_id"] / "profile.json").read_bytes()
    database = profile_database_path(base, profile)
    database.write_bytes(b"existing ledger must not be opened or reset by profile helpers")
    before = database.read_bytes()
    with pytest.raises(PaperProfileError, match="PAPER_PROFILE_ALREADY_EXISTS"):
        create_profile(base, profile["profile_id"], reference_fx="1000",
            fx_as_of=profile["fx_as_of"], fx_source="changed", strategy="multifactor",
            settings=settings(), source_paths=paths)
    boots = [create_boot_audit(base, profile, source_paths=paths) for _ in range(2)]
    assert boots[0] != boots[1] and database.read_bytes() == before
    assert (base / profile["profile_id"] / "profile.json").read_bytes() == saved
    for boot in boots:
        report = json.loads((boot / "boot.json").read_text())
        assert report["capital_reinitialized"] is False
        assert report["profile_sha256"] == profile["sha256"]
        assert (boot / "code/strategy.py").read_bytes() == paths["strategy.py"].read_bytes()
    assert load_profile(base, profile["profile_id"], source_paths=paths) == profile


def test_only_credentials_can_change_at_restart(experiment, monkeypatch):
    base, profile, _ = experiment
    monkeypatch.setenv("INITIAL_CAPITAL", "999999")
    monkeypatch.setenv("MAX_POSITION_PCT", "1")
    credentials = settings(initial_capital=999999, max_position_pct=1,
                           toss_client_id="fake-client", toss_client_secret="fake-secret",
                           toss_account_seq="fake-account")
    config = settings_for_profile(base, profile, credentials)
    assert config.initial_capital == 739.12 and config.max_position_pct == .2
    assert config.public() == profile["settings"]
    assert config.database_url == "sqlite:///" + str(profile_database_path(base, profile))
    assert config.toss_client_secret.get_secret_value() == "fake-secret"
    assert "fake-secret" not in canonical(profile) and "fake-account" not in canonical(profile)


def test_profile_and_source_modification_refuse_restart(experiment):
    base, profile, paths = experiment
    paths["strategy.py"].write_text("STRATEGY_VERSION = 2\n")
    with pytest.raises(PaperProfileError, match="PAPER_PROFILE_SOURCE_CHANGED"):
        load_profile(base, profile["profile_id"], source_paths=paths)
    edited = deepcopy(profile)
    edited["settings"]["buy_commission"] = 0
    (base / profile["profile_id"] / "profile.json").write_text(json.dumps(edited))
    with pytest.raises(PaperProfileError, match="PAPER_PROFILE_HASH_MISMATCH"):
        load_profile(base, profile["profile_id"], source_paths=paths)


def test_restart_preserves_partial_fills_cash_and_exit_intent(experiment):
    _, profile, _ = experiment
    portfolio = partial_portfolio(experiment)
    original = canonical(portfolio.s)
    restored = json.loads(original)
    for _ in range(2):
        before = canonical(restored)
        validate_ledger(profile, restored, live_states=[marker(profile)],
                        paper_orders=restored['orders'], paper_fills=restored['fills'],
                        paper_trades=restored['trades'])
        assert canonical(restored) == before == original
        assert restored['position']['quantity'] == 2
        assert restored['kill_level'] == 2 and restored['paused'] is True
        assert restored['paper_exit_intent']['reason'] == 'STOP_LOSS_ON_TRADE'
        assert restored['orders'][-1]['status'] == 'PARTIALLY_FILLED'
        restored = json.loads(canonical(restored))


@pytest.mark.parametrize('mutation', [
    lambda s: s.update(cash=s['cash'] + 1),
    lambda s: s.update(initial_capital=s['initial_capital'] + 1),
    lambda s: s['config'].update(buy_commission=0),
    lambda s: s['position'].update(quantity=s['position']['quantity'] + 1),
    lambda s: s['position'].update(entry_fees=s['position']['entry_fees'] + 1),
    lambda s: s['fills'].append(deepcopy(s['fills'][0])),
    lambda s: s['orders'][0].update(filled=s['orders'][0]['filled'] - 1),
    lambda s: s['trades'].clear(),
    lambda s: s.update(realized=s['realized'] + 1),
    lambda s: s.update(fees=s['fees'] + 1),
    lambda s: s.update(paper_profile_id='different-profile'),
    lambda s: s.update(strategy='different-strategy'),
])
def test_inconsistent_ledger_is_refused_without_repair(experiment, mutation):
    _, profile, _ = experiment
    state = deepcopy(partial_portfolio(experiment).s)
    mutation(state)
    before = canonical(state)
    with pytest.raises(PaperProfileError):
        validate_ledger(profile, state)
    assert canonical(state) == before


def test_missing_state_cannot_reset_an_existing_ledger(experiment):
    _, profile, _ = experiment
    with pytest.raises(PaperProfileError, match='PAPER_LEDGER_MISSING'):
        validate_ledger(profile, None)
    validate_ledger(profile, None, allow_new=True)
    validate_ledger(profile, None, allow_new=True, live_states=[marker(profile)])
    for field in ('paper_orders', 'paper_fills', 'paper_trades'):
        with pytest.raises(PaperProfileError, match='PAPER_LEDGER_MISSING'):
            validate_ledger(profile, None, allow_new=True, **{field: [{'id': 'existing'}]})


@pytest.mark.parametrize('field', ['live_orders', 'broker_intents', 'live_reviews'])
def test_real_live_records_always_refuse_profile_reuse(experiment, field):
    _, profile, _ = experiment
    with pytest.raises(PaperProfileError, match='PAPER_ONLY_REQUIRES_SEPARATE_LEDGER'):
        validate_ledger(profile, None, allow_new=True, **{field: [{'id': 'existing'}]})


@pytest.mark.parametrize('mutation', [
    lambda m: m.update(paper_profile_id='different-profile'),
    lambda m: m.update(armed=True), lambda m: m.update(available=True),
    lambda m: m.update(paused=False), lambda m: m.update(phase='ACTIVE'),
    lambda m: m.update(orders=[{'id': 'existing'}]), lambda m: m.update(extra='unknown'),
    lambda m: m.update(schema_version=True), lambda m: m.update(heartbeat='2026-10-26T14:00:00'),
])
def test_only_exact_disabled_profile_marker_is_accepted(experiment, mutation):
    _, profile, _ = experiment
    live = marker(profile)
    mutation(live)
    with pytest.raises(PaperProfileError):
        validate_ledger(profile, None, allow_new=True, live_states=[live])
    with pytest.raises(PaperProfileError):
        validate_ledger(profile, None, allow_new=True, live_states=[marker(profile), marker(profile)])


@pytest.mark.parametrize('field', ['paper_orders', 'paper_fills', 'paper_trades'])
def test_durable_records_must_match_saved_state(experiment, field):
    _, profile, _ = experiment
    state = partial_portfolio(experiment).s
    with pytest.raises(PaperProfileError, match='PAPER_LEDGER_RECORD_MISMATCH'):
        validate_ledger(profile, state, **{field: []})


@pytest.mark.parametrize('profile_id', ['../outside', '/absolute', 'Uppercase', '', 'a' * 65])
def test_profile_id_cannot_escape_fixed_ledger_directory(experiment, profile_id):
    base, profile, paths = experiment
    with pytest.raises(PaperProfileError, match='INVALID_PAPER_PROFILE_ID'):
        create_profile(base, profile_id, reference_fx=profile['reference_fx'],
                       fx_as_of=profile['fx_as_of'], fx_source='fixture', strategy='multifactor',
                       settings=settings(), source_paths=paths)


def test_database_symlink_is_rejected_without_opening_target(experiment, tmp_path):
    base, profile, _ = experiment
    target = tmp_path / 'existing.db'
    target.write_bytes(b'existing independent database')
    database = profile_database_path(base, profile)
    database.symlink_to(target)
    with pytest.raises(PaperProfileError, match='PAPER_PROFILE_PATH_INVALID'):
        settings_for_profile(base, profile, settings())
    assert target.read_bytes() == b'existing independent database'
