"""Actual observation journal, collector and archive; synthetic broker response only."""
import asyncio
import json
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest

from backend.app import noise_toss_history as history
from backend.app import paper_noise_engine as bridge
from backend.app.domain import iso
from backend.app.market import calendar
from backend.app.noise_toss_archive import load_toss_history
from tests.test_noise_toss_history_contract import page
from tests.test_noise_toss_parser import candle


async def test_actual_owner_collects_raw_prefix_then_archives_and_seals(tmp_path, monkeypatch):
    from tests.test_noise_runtime_observations import observation_case

    observed = observation_case(tmp_path, monkeypatch)
    owner, at = observed.owner, observed.now
    binding = owner.binding
    opening = calendar().session_open(binding["day"]).to_pydatetime()
    before = at.replace(second=0, microsecond=0)
    count = int((before - opening).total_seconds() // 60)
    assert 15 <= count <= 200
    stamps = [before - timedelta(minutes=index) for index in range(count)]
    capture = page([candle(stamp) for stamp in stamps], before=before, received=at,
                   cursor=iso(stamps[-1]))
    calls = []
    async def candle_capture(symbol, interval, cutoff, *, count):
        calls.append((symbol, interval, cutoff, count))
        return deepcopy(capture)
    identity = owner.identity
    state = dict(paper_profile_id=identity["profile_id"], untouched={"cash": 1234},
        paper_runtime=dict(phase="ACTIVE", profile_id=identity["profile_id"],
                           profile_sha256=identity["profile_sha256"], active_boot_id=identity["boot_id"]))
    engine = SimpleNamespace(s=state, client=SimpleNamespace(candle_capture=candle_capture),
                             queue=asyncio.Queue(), stopping=False)
    adapter = bridge.NoiseEngineAdapter.__new__(bridge.NoiseEngineAdapter)
    adapter.engine = engine
    adapter.options = dict(history_base=tmp_path / "canonical-history", actions_base=tmp_path / "unused-actions")
    adapter.session = SimpleNamespace(binding=binding, context=SimpleNamespace(
        symbol="SOXL", day=binding["day"], opening=opening, closing=owner.closing))
    adapter._observations, adapter._producers_started, adapter._observation_failures = None, False, set()
    adapter.attach_observations(owner)
    initial = deepcopy(state)
    monkeypatch.setattr(bridge, "utcnow", lambda: at)
    monkeypatch.setattr(history, "utcnow", lambda: at)
    original_sleep = asyncio.sleep
    async def stop_after_iteration(seconds):
        if seconds == 10:
            raise asyncio.CancelledError
        await original_sleep(seconds)
    monkeypatch.setattr(bridge.asyncio, "sleep", stop_after_iteration)
    try:
        with pytest.raises(asyncio.CancelledError):
            await adapter.poll_prefix()
        kind, archive_id = engine.queue.get_nowait()
        assert kind == "noise_prefix" and engine.queue.empty()
        archived = load_toss_history(adapter.options["history_base"], archive_id, as_of=at)
        assert archived.captures() == [capture]
        assert archived.report()["as_of"] == iso(at) and archived.report()["complete"] is True
        assert calls == [("SOXL", "1m", iso(before), 200)] and engine.s == initial
        summary = await owner.close()
        assert summary["artifact_verified"] is True
        assert summary["captures"] == 1 and summary["evidence_incomplete"] is None
        terminals = [json.loads(path.read_bytes()) for path in observed.root.rglob("result.json")]
        assert len(terminals) == 1
        assert terminals[0]["status"] == "ARCHIVED" and terminals[0]["archive_id"] == archive_id
    finally:
        await owner.close()
