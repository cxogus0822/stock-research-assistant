"""Campaign scheduling and one-account orchestration, with no external I/O.

Calendar, private records and flock boundaries are real. Collector/engine
boundaries are synthetic; the final integration uses real archived inputs and
an isolated persistent SQLite account.
"""
import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.app import paper_noise_campaign as campaign
from backend.app import paper_noise_process, paper_profile, paper_runtime
from backend.app.domain import timestamp
from backend.app.market import NY, calendar
from scripts import noise_paper_campaign as cli
from tests.test_paper_noise_lifecycle import source_case as source_case
from tests.test_paper_runtime import isolated_settings, mutate


def ident(value):
    return hashlib.sha256(value.encode()).hexdigest()


def context(day):
    return SimpleNamespace(day=day, opening=calendar().session_open(day).to_pydatetime(),
                           closing=calendar().session_close(day).to_pydatetime())


def state_for(day, inputs_id):
    return dict(paper_runtime=dict(phase="CLEAN", profile_sha256="f" * 64),
        position={"quantity": 0}, paper_exit_intent=None, kill_level=0, orders=[],
        running=False, paused=True, ws_status="DISCONNECTED", reconciled=False,
        worker_status="STOPPED", noise_area={"day": day},
        noise_runtime={"inputs_archive_id": inputs_id}, cash=739.12, initial_capital=739.12)


def outcome():
    return dict(reason="MARKET_CLOSE", phase="CLEAN", actual_trades=False,
        capture_evidence={"status": "COMPLETE", "artifact_verified": True},
        rest_evidence={"status": "COMPLETE", "artifact_verified": True})


def save_plan(h):
    path = h.base / "campaign.json"
    if path.exists():
        path.unlink()  # Fixture construction only, never part of campaign operation.
    h.plan = campaign._seal({key: value for key, value in h.plan.items() if key != "sha256"})
    with campaign.fs._directory(h.base) as parent:
        campaign._write_record(parent, "campaign.json", {k: v for k, v in h.plan.items() if k != "sha256"})


@pytest.fixture
def harness(tmp_path, monkeypatch):
    base = tmp_path / "campaign"
    base.mkdir(mode=0o700)
    source = tmp_path / "version.py"
    source.write_text("VERSION = 1\n")
    sources = {"version.py": source}
    roots = {name: str(tmp_path / name) for name in campaign.ROOT_KEYS}
    for value in roots.values():
        Path(value).mkdir(mode=0o700)
    now = timestamp("2026-10-26T14:00:00Z")
    plan = dict(schema_version=1, version=campaign.VERSION, created_at=now.isoformat(),
        profile_id="campaign-paper", first_day="2026-10-26", roots=roots,
        first_seed={"intraday_id": "a" * 64, "daily_id": "b" * 64},
        reference_fx_run=str(tmp_path / "fx-run"), maximum_initial_reference_age_seconds=86400,
        code_sha256=paper_profile.source_hashes(sources, schema_version=2), actual_trades=False)
    h = SimpleNamespace(base=base, source=source, sources=sources, plan=plan, now=now,
                        calls=[], state=None, result=outcome())
    save_plan(h)
    monkeypatch.setattr(campaign, "utcnow", lambda: h.now)
    monkeypatch.setattr(campaign, "Settings", lambda **kw: isolated_settings())
    monkeypatch.setattr(campaign, "load_reference_fx", lambda *a, **kw: dict(reference_fx="1352.95",
        fx_as_of=(h.now - timedelta(hours=1)).isoformat(), fx_source="synthetic-dated-reference"))
    monkeypatch.setattr(campaign, "load_inputs", lambda *a, **kw:
        SimpleNamespace(context=lambda: context(h.now.astimezone(NY).date().isoformat())))
    monkeypatch.setattr(campaign, "NoiseActionGate", lambda *a, **kw:
        SimpleNamespace(status=lambda **options: {"entry_ready": True}))

    async def seed(plan, day, settings):
        h.calls.append(("seed", day))
        return Path(roots["observations"]), {"intraday_id": ident("minute" + day), "daily_id": ident("daily" + day)}

    async def prepare(**kwargs):
        h.calls.append(("prepare", kwargs))
        return Path(roots["observations"]), {"inputs_id": ident(kwargs["day"])}

    def initialize(base, profile_id, **kwargs):
        h.calls.append(("initialize", (base, profile_id, kwargs)))
        (Path(base) / profile_id).mkdir(mode=0o700)
        h.state = state_for(h.now.astimezone(NY).date().isoformat(), kwargs["noise_options"]["inputs_id"])

    def rollover(base, profile_id, **kwargs):
        h.calls.append(("rollover", (base, profile_id, kwargs)))
        h.state["noise_area"]["day"] = h.now.astimezone(NY).date().isoformat()
        h.state["noise_runtime"]["inputs_archive_id"] = kwargs["next_inputs_id"]

    async def run(base, profile_id, **kwargs):
        assert kwargs["start_paper"] is True
        assert kwargs["credential_settings"].dry_run is True
        assert kwargs["shared_broker_root"] == Path(roots["shared"])
        assert kwargs["capture_root"] == Path(roots["capture"])
        h.calls.append(("run", (base, profile_id, kwargs)))
        h.now = context(h.now.astimezone(NY).date().isoformat()).closing
        return deepcopy(h.result)

    monkeypatch.setattr(campaign, "_seed", seed)
    monkeypatch.setattr(campaign, "prepare_daily_inputs", prepare)
    monkeypatch.setattr(campaign, "initialize_noise_profile", initialize)
    monkeypatch.setattr(campaign, "rollover_noise_profile", rollover)
    monkeypatch.setattr(campaign, "run_noise_profile", run)
    monkeypatch.setattr(campaign, "_state", lambda *a, **kw: deepcopy(h.state))
    return h


async def tick(h, **kwargs):
    return await campaign.run_campaign_day(h.base, start_paper=True, source_paths=h.sources, **kwargs)


def read_record(h, day, name):
    with campaign.fs._directory(h.base / "days" / day) as directory:
        return campaign._read_record(directory, name)


@pytest.mark.parametrize("at,entered", [
    ("2026-10-23T14:00:00Z", False), ("2026-10-26T13:44:59Z", False),
    ("2026-10-26T13:45:00Z", True), ("2026-10-26T19:59:59Z", True),
    ("2026-10-26T20:00:00Z", False), ("2026-10-27T00:15:00Z", False),
    ("2026-10-31T14:00:00Z", False), ("2026-11-02T14:44:59Z", False),
    ("2026-11-02T14:45:00Z", True), ("2026-11-27T17:59:59Z", True),
    ("2026-11-27T18:00:00Z", False),
])
async def test_real_exchange_calendar_window_weekend_dst_and_half_day(harness, monkeypatch, at, entered):
    h = harness
    h.now = timestamp(at)
    async def enter(directory, plan, day, previous, stop, sources):
        assert day == h.now.astimezone(NY).date().isoformat()
        return {"status": "ATTEMPTED", "day": day}
    monkeypatch.setattr(campaign, "_run_day", enter)
    result = await tick(h)
    assert (result["status"] == "ATTEMPTED") is entered
    assert (h.base / "days").exists() is entered
    assert not h.calls


async def test_first_day_funds_once_then_rolls_same_account_with_explicit_previous_id(harness):
    h = harness
    first = await tick(h)
    assert first["status"] == "COMPLETED" and first["performance_evidence"] is False
    h.now = timestamp("2026-10-27T14:00:00Z")
    second = await tick(h)
    assert second["status"] == "COMPLETED"
    assert [name for name, _ in h.calls] == ["prepare", "initialize", "run", "seed", "prepare", "rollover", "run"]
    mutation = [(name, args) for name, args in h.calls if name in {"initialize", "rollover"}]
    assert {args[1] for _, args in mutation} == {h.plan["profile_id"]}
    assert mutation[1][1][2]["noise_options"]["inputs_id"] == first["inputs_id"]
    assert mutation[1][1][2]["next_inputs_id"] == second["inputs_id"]
    assert h.state["cash"] == h.state["initial_capital"] == 739.12
    assert read_record(h, "2026-10-26", "attempt.json")["initial_funding_allowed"] is True
    assert read_record(h, "2026-10-27", "attempt.json")["initial_funding_allowed"] is False


async def test_duplicate_day_is_never_restarted_or_refunded(harness):
    h = harness
    await tick(h)
    count = len(h.calls)
    h.now = timestamp("2026-10-26T15:00:00Z")
    with pytest.raises(campaign.CampaignError, match="DAY_ALREADY_ATTEMPTED_OR_FUTURE"):
        await tick(h)
    assert len(h.calls) == count


async def test_missing_first_day_cannot_create_a_later_account(harness):
    h = harness
    h.now = timestamp("2026-10-27T14:00:00Z")
    with pytest.raises(campaign.CampaignError, match="INITIAL_DAY_NOT_COMPLETED"):
        await tick(h)
    assert not h.calls and not (Path(h.plan["roots"]["profiles"]) / h.plan["profile_id"]).exists()


@pytest.mark.parametrize("stage", ["before_tick", "during_prepare", "after_initialize"])
async def test_code_change_is_rejected_at_each_mutating_boundary(harness, monkeypatch, stage):
    h = harness
    if stage == "before_tick":
        h.source.write_text("CHANGED = True\n")
    elif stage == "during_prepare":
        original = campaign.prepare_daily_inputs
        async def prepare(**kwargs):
            value = await original(**kwargs)
            h.source.write_text("CHANGED = True\n")
            return value
        monkeypatch.setattr(campaign, "prepare_daily_inputs", prepare)
    else:
        original = campaign.initialize_noise_profile
        def initialize(*args, **kwargs):
            value = original(*args, **kwargs)
            h.source.write_text("CHANGED = True\n")
            return value
        monkeypatch.setattr(campaign, "initialize_noise_profile", initialize)
    with pytest.raises(campaign.CampaignError, match="CONFIG_OR_CODE_CHANGED"):
        await tick(h)
    assert not any(name == "run" for name, _ in h.calls)
    assert sum(name == "initialize" for name, _ in h.calls) == (stage == "after_initialize")


@pytest.mark.parametrize("field,change", [("capture_evidence", {"status": "FAILED"}),
    ("rest_evidence", {"status": "LIMITED"}), ("rest_evidence", {"artifact_verified": False}),
    ("capture_evidence", None)])
async def test_failed_or_unverified_recorders_block_next_day(harness, field, change):
    h = harness
    if change is None:
        del h.result[field]
    else:
        h.result[field].update(change)
    with pytest.raises(campaign.CampaignError, match="OBSERVATIONS_REQUIRE_REVIEW"):
        await tick(h)
    assert read_record(h, "2026-10-26", "failure.json")["status"] == "FAILED"
    assert not (h.base / "days/2026-10-26/result.json").exists()
    h.now = timestamp("2026-10-27T14:00:00Z")
    count = len(h.calls)
    with pytest.raises(campaign.CampaignError, match="PREVIOUS_DAY_REQUIRES_REVIEW"):
        await tick(h)
    assert len(h.calls) == count


@pytest.mark.parametrize("prior", ["pending", "partial_result", "complete_and_failure", "failed_result"])
async def test_incomplete_or_conflicting_previous_terminal_record_never_advances(harness, prior):
    h = harness
    day = h.base / "days/2026-10-26"
    day.parent.mkdir(mode=0o700)
    day.mkdir(mode=0o700)
    with campaign.fs._directory(day) as directory:
        campaign._write_record(directory, "attempt.json", {"day": "2026-10-26"})
        if prior == "partial_result":
            campaign.fs._write(directory, "result.json", b'{"status":"COMPLETED"')
        elif prior != "pending":
            campaign._write_record(directory, "result.json", dict(status="FAILED" if prior == "failed_result" else "COMPLETED",
                day="2026-10-26", campaign_sha256=h.plan["sha256"]))
            if prior == "complete_and_failure":
                campaign.fs._write(directory, "failure.json", b"partial diagnostic")
    h.now = timestamp("2026-10-27T14:00:00Z")
    with pytest.raises(campaign.CampaignError, match="PREVIOUS_DAY_REQUIRES_REVIEW"):
        await tick(h)
    assert not h.calls and not (h.base / "days/2026-10-27").exists()


@pytest.mark.parametrize("change", ["kill", "holding", "active", "fatal", "running", "exit", "pending_order", "binding"])
async def test_existing_account_requires_clean_flat_unchanged_binding_before_collection(harness, change):
    h = harness
    await tick(h)
    if change == "kill":
        h.state["kill_level"] = 1
    elif change == "holding":
        h.state["position"]["quantity"] = 1
    elif change in {"active", "fatal"}:
        h.state["paper_runtime"]["phase"] = change.upper()
    elif change == "running":
        h.state["running"] = True
    elif change == "exit":
        h.state["paper_exit_intent"] = {"reason": "preserved"}
    elif change == "pending_order":
        h.state["orders"] = [{"status": "OPEN"}]
    else:
        h.state["noise_runtime"]["inputs_archive_id"] = "0" * 64
    h.now = timestamp("2026-10-27T14:00:00Z")
    before = deepcopy(h.state)
    count = len(h.calls)
    with pytest.raises((campaign.CampaignError, paper_runtime.PaperRuntimeError)):
        await tick(h)
    assert h.state == before and len(h.calls) == count


async def test_early_market_close_reason_does_not_complete_the_day(harness, monkeypatch):
    h = harness
    async def early(*args, **kwargs):
        return outcome()
    monkeypatch.setattr(campaign, "run_noise_profile", early)
    with pytest.raises(campaign.CampaignError, match="DAY_STOP_REQUIRES_REVIEW"):
        await tick(h)
    assert not (h.base / "days/2026-10-26/result.json").exists()


@pytest.mark.parametrize("repeated_cancel", [False, True])
async def test_prepare_stop_keeps_campaign_lock_until_owned_cleanup_finishes(harness, monkeypatch, repeated_cancel):
    h = harness
    entered, cleaning, release, cleaned = (asyncio.Event() for _ in range(4))
    async def prepare(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            cleaned.set()
    monkeypatch.setattr(campaign, "prepare_daily_inputs", prepare)
    stop = paper_noise_process.NoiseProcessStop()
    task = asyncio.create_task(tick(h, stop=stop))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        stop.request("SIGNAL_SIGTERM")
        await asyncio.wait_for(cleaning.wait(), 3)
        with pytest.raises(campaign.CampaignError, match="ALREADY_RUNNING"):
            with campaign._locked(h.base):
                pytest.fail("Campaign released its lock before cleanup")
        if repeated_cancel:
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done() and not cleaned.is_set()
    finally:
        release.set()
        with pytest.raises((campaign.CampaignStopped, asyncio.CancelledError)):
            await asyncio.wait_for(task, 3)
    assert cleaned.is_set()
    with campaign._locked(h.base):
        pass
    assert not any(name == "initialize" for name, _ in h.calls)
    assert (h.base / "days/2026-10-26/failure.json").exists()


async def test_seed_uses_explicit_shared_readonly_transport_and_drains_in_order(harness, monkeypatch):
    h = harness
    settings = isolated_settings()
    client, transport = object(), object()
    events = []
    monkeypatch.setattr(campaign, "PaperBrokerTransport", lambda: transport)
    class Runtime:
        @asynccontextmanager
        async def session(self, config, **kwargs):
            assert config is settings and config.dry_run is True
            assert kwargs == dict(priority="background", read_only=True, transport=transport)
            events.append("session")
            try:
                yield client
            finally:
                events.append("session_closed")
    @asynccontextmanager
    async def scope(**kwargs):
        assert kwargs == dict(shared_broker_root=Path(h.plan["roots"]["shared"]), config=settings)
        events.append("scope")
        try:
            yield Runtime()
        finally:
            events.append("scope_closed")
    async def collect(value, **kwargs):
        assert value is client and kwargs["day"] == "2026-10-27" and kwargs["max_pages"] == 128
        events.append("collect")
        return "saved"
    monkeypatch.setattr(campaign, "broker_process_scope", scope)
    monkeypatch.setattr(campaign, "collect_seed_history", collect)
    # The orchestration fixture stubs _seed; recover its original function here.
    assert await REAL_SEED(h.plan, "2026-10-27", settings) == "saved"
    assert events == ["scope", "session", "collect", "session_closed", "scope_closed"]


REAL_SEED = campaign._seed
REAL_STATE = campaign._state


async def test_real_configuration_initialization_and_state_validation_use_one_sqlite_account(harness, source_case, monkeypatch):
    h = harness
    h.now = source_case["options"]["as_of"]
    root = source_case["root"]
    roots = {**h.plan["roots"], "history": str(root / "history"), "actions": str(root / "actions"),
             "inputs": str(root / "inputs")}
    h.base.joinpath("campaign.json").unlink()
    h.plan = campaign.configure_campaign(h.base, profile_id=h.plan["profile_id"], first_day="2026-10-26",
        roots=roots, first_seed={name: source_case["options"][name] for name in ("intraday_id", "daily_id")},
        reference_fx_run=h.plan["reference_fx_run"], source_paths=h.sources)
    async def prepare(**kwargs):
        assert kwargs["intraday_id"] == source_case["options"]["intraday_id"]
        return Path(roots["observations"]), {"inputs_id": source_case["bundle_id"]}
    from backend.app.paper_noise_actions_gate import NoiseActionGate
    from backend.app.paper_noise_inputs import load_inputs
    monkeypatch.setattr(campaign, "prepare_daily_inputs", prepare)
    monkeypatch.setattr(campaign, "load_inputs", load_inputs)
    monkeypatch.setattr(campaign, "NoiseActionGate", NoiseActionGate)
    monkeypatch.setattr(campaign, "initialize_noise_profile", paper_runtime.initialize_noise_profile)
    monkeypatch.setattr(campaign, "_state", REAL_STATE)
    monkeypatch.setattr(paper_runtime, "_now", lambda: h.now.isoformat())
    result = await tick(h)
    assert result["status"] == "COMPLETED"
    state = REAL_STATE(h.plan, h.sources)
    assert state["cash"] == state["initial_capital"] == 739.12
    assert state["noise_runtime"]["inputs_archive_id"] == source_case["bundle_id"]
    path = Path(roots["profiles"]) / h.plan["profile_id"] / "paper.db"
    mutate(path, lambda connection: connection.execute(
        "INSERT INTO commands(id,payload,status,result,created) VALUES(?,?,?,?,?)",
        ("pending", json.dumps({"action": "start"}), "PENDING", None, h.now.isoformat())))
    before = path.read_bytes()
    with pytest.raises(paper_runtime.PaperRuntimeError, match="PAPER_PENDING_COMMANDS_REQUIRE_REVIEW"):
        REAL_STATE(h.plan, h.sources)
    assert path.read_bytes() == before


@pytest.mark.parametrize("boundary", ["configure", "tick"])
def test_cli_errors_are_sanitized_and_cannot_print_provider_or_account_details(monkeypatch, capsys, boundary):
    secret = "private-api-key-account-path"
    def fail(*args, **kwargs):
        raise RuntimeError(secret)
    if boundary == "tick":
        monkeypatch.setattr(cli, "run_noise_cli", fail)
        args = ["tick", "--campaign-root", "/synthetic/campaign", "--start-paper"]
    else:
        monkeypatch.setattr(cli, "configure_campaign", fail)
        args = ["configure", "--campaign-root", "/synthetic/campaign", "--profile-id", "isolated",
                "--first-day", "2026-10-26", "--reference-fx-run", "/synthetic/fx",
                "--intraday-id", "a" * 64, "--daily-id", "b" * 64]
        for name in sorted(campaign.ROOT_KEYS):
            args.extend(["--" + name + "-root", "/synthetic/" + name])
    assert cli.main(args) == 1
    output = capsys.readouterr()
    assert secret not in output.out + output.err
    assert json.loads(output.out) == dict(status="FAILED", reason="PAPER_CAMPAIGN_COMMAND_FAILED", actual_trades=False)


def test_cli_requires_explicit_paper_flag_and_returns_only_public_fields(monkeypatch, capsys):
    monkeypatch.setattr(cli, "run_noise_cli", lambda *a, **k: pytest.fail("Missing flag reached runner"))
    with pytest.raises(SystemExit):
        cli.main(["tick", "--campaign-root", "/synthetic/campaign"])
    capsys.readouterr()
    monkeypatch.setattr(cli, "run_noise_cli", lambda operation: dict(status="COMPLETED", day="2026-10-26",
        profile_id="isolated", actual_trades=False, secret="private", outcome={"secret": "private"}))
    assert cli.main(["tick", "--campaign-root", "/synthetic/campaign", "--start-paper"]) == 0
    assert json.loads(capsys.readouterr().out) == dict(status="COMPLETED", day="2026-10-26",
        profile_id="isolated", actual_trades=False)
