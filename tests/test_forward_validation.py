import json
from copy import deepcopy

import pytest

from backend.app import forward_validation as f
from backend.app.domain import timestamp


def test_first_eligible_session_excludes_an_already_started_day_and_weekend():
    assert f.first_session_after("2026-09-23T11:00:00+00:00") == "2026-09-23"
    assert f.first_session_after("2026-09-23T14:00:00+00:00") == "2026-09-24"
    assert f.first_session_after("2026-09-25T21:00:00+00:00") == "2026-09-28"


def test_immutable_output_cannot_be_replaced(tmp_path):
    path = tmp_path / "lock.json"
    f.immutable_json(path, {"one": 1})
    with pytest.raises(FileExistsError):
        f.immutable_json(path, {"one": 2})
    assert json.loads(path.read_text())["one"] == 1


def protocol(tmp_path, monkeypatch):
    monkeypatch.setattr(f, "hashes", lambda p: {"code": "fixed"})
    p = dict(
        sealed_at="2026-09-22T21:00:00+00:00",
        first_eligible_session="2026-09-23",
        code_hashes={"code": "fixed"},
        gates=deepcopy(f.GATES),
        config=f.costs().public(),
        candidates=[dict(symbol="SOXL", strategy="noise_area", exit_mode="intrabar")],
        warmup={"SOXL": dict(seed=[dict(day="2026-09-22", moves={"30": 0.01})], splits={})},
    )
    f.immutable_json(tmp_path / "protocol.json", p)
    f.immutable_json(tmp_path / "seal.json", dict(protocol_sha256=f.digest(f.canonical(p))))
    return p


def test_changed_code_or_protocol_requires_new_preregistration(tmp_path, monkeypatch):
    p = protocol(tmp_path, monkeypatch)
    assert f.read_protocol(tmp_path, tmp_path) == p
    monkeypatch.setattr(f, "hashes", lambda p: {"code": "new"})
    with pytest.raises(ValueError, match="NEW_COHORT"):
        f.read_protocol(tmp_path, tmp_path)
    p["gates"]["min_sessions"] = 1
    (tmp_path / "protocol.json").write_bytes(f.canonical(p))
    with pytest.raises(ValueError, match="PROTOCOL_CHANGED"):
        f.read_protocol(tmp_path, tmp_path)


def test_protocol_digest_uses_exact_saved_bytes_with_integer_seed_keys(tmp_path, monkeypatch):
    p = protocol(tmp_path, monkeypatch)
    p["warmup"]["SOXL"]["seed"][0]["moves"] = {5: 0.01, 30: 0.02, 120: 0.03}
    raw = f.canonical(p)
    (tmp_path / "protocol.json").write_bytes(raw)
    (tmp_path / "seal.json").write_bytes(f.canonical(dict(protocol_sha256=f.digest(raw))))
    loaded = f.read_protocol(tmp_path, tmp_path)
    assert loaded["warmup"]["SOXL"]["seed"][0]["moves"]["120"] == 0.03


def test_zero_observations_are_pending_not_passed(tmp_path, monkeypatch):
    protocol(tmp_path, monkeypatch)
    result = f.evaluate(tmp_path, tmp_path, now=timestamp("2026-09-23T11:00:00+00:00"))
    assert result["expected_sessions"] == 0
    assert result["rows"][0]["sessions"] == 0
    assert result["rows"][0]["assessment"]["passed"] is False
    assert result["live_ready"] is False


def test_protocol_seed_keys_are_restored_after_json(tmp_path, monkeypatch):
    protocol(tmp_path, monkeypatch)
    # Capture the archive used in replay preparation with a minimal fake session.
    from backend.app.domain import Bar

    day = "2026-09-23"
    raw = dict(
        symbol="SOXL",
        day=day,
        bars=[Bar("SOXL", "2026-09-23T13:35:00+00:00", 100, 101, 99, 100, 10000).dict()],
        daily=[],
        dividends={},
    )
    path = tmp_path / "sessions" / f"SOXL-{day}.session.json"
    f.immutable_json(path, raw)
    f.immutable_json(path.with_suffix(".seal.json"), dict(sha256=f.digest(path.read_bytes())))
    monkeypatch.setattr(f, "sessions", lambda bars, interval: ([(day, bars)], []))
    seen = []

    def capture(days, daily, dividends, interval, seed):
        seen.append(seed)
        return [], seed

    monkeypatch.setattr(f, "prepare", capture)
    f.evaluate(tmp_path, tmp_path, now=timestamp("2026-09-24T00:00:00+00:00"))
    assert 30 in seen[0][0]["moves"]
    # Once sealed, manual mutation must fail before prices are used.
    raw["bars"][0]["close"] = 99
    path.write_bytes(f.canonical(raw))
    with pytest.raises(ValueError, match="SEALED_SESSION_CHANGED"):
        f.evaluate(tmp_path, tmp_path, now=timestamp("2026-09-24T00:00:00+00:00"))


def test_lucky_day_and_missing_coverage_cannot_pass():
    eq = {str(i): 739.12 + 20 * (i + 1) / 60 for i in range(60)}
    normal = dict(
        daily_equity=eq,
        trade_count=35,
        net_pnl=20,
        profit_factor=1.5,
        max_drawdown_pct=-2,
        pnl_without_best_day=10,
        open_quantity=0,
        overnight_incidents=[],
    )
    assert f.assess(normal, normal, 60, 60, f.GATES)["passed"]
    assert not f.assess(normal, normal, 60, 61, f.GATES)["passed"]
    normal["pnl_without_best_day"] = -1
    assert not f.assess(normal, normal, 60, 60, f.GATES)["passed"]
