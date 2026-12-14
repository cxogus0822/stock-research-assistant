"""One explicitly configured PAPER account across calendar sessions.

No order-capable client, implicit latest archive, account reset, or recovery of
an incomplete day. The campaign lock survives collection and engine cleanup.
"""
from __future__ import annotations

import asyncio
import fcntl
import os
import re
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

from backend.app import noise_evidence_archive as fs
from backend.app.broker_process import await_cleanup, broker_process_scope
from backend.app.config import Settings
from backend.app.domain import utcnow
from backend.app.market import NY, calendar
from backend.app.noise_input_collection import (
    _seed_reports,
    collect_seed_history,
    prepare_daily_inputs,
    seed_request_plan,
)
from backend.app.noise_toss_archive import load_toss_history
from backend.app.orders import ACTIVE
from backend.app.paper_broker_transport import PaperBrokerTransport
from backend.app.paper_noise_actions_gate import NoiseActionGate
from backend.app.paper_noise_inputs import load_inputs
from backend.app.paper_noise_process import NoiseProcessStop, _window, run_noise_profile
from backend.app.paper_profile import source_hashes
from backend.app.paper_reference_fx import load_reference_fx
from backend.app.paper_runtime import (
    _require_clean,
    initialize_noise_profile,
    read_noise_profile_state,
    rollover_noise_profile,
)

ROOT_KEYS = {'profiles', 'history', 'actions', 'inputs', 'observations', 'capture', 'shared'}
VERSION = 'noise-paper-campaign-v1'
MAX_RECORD = 2 * 1024 * 1024


class CampaignError(ValueError):
    """Fixed public codes only."""


class CampaignStopped(CampaignError):
    pass


def _fail(code):
    raise CampaignError('PAPER_CAMPAIGN_' + code)


def _path(value):
    path = Path(value)
    if not path.is_absolute() or '..' in path.parts or path.resolve() != path:
        _fail('PATH_INVALID')
    return str(path)


def _seal(value):
    return {**value, 'sha256': fs._hash(fs._json(value))}


def _read_record(parent, name):
    raw = fs._read(parent, name, MAX_RECORD)
    value = fs._decode(raw, MAX_RECORD)
    if type(value) is not dict or 'sha256' not in value or raw != fs._json(value):
        _fail('RECORD_INVALID')
    if value != _seal({key: item for key, item in value.items() if key != 'sha256'}):
        _fail('RECORD_CHANGED')
    return value


def _write_record(parent, name, value):
    fs._write(parent, name, fs._json(_seal(value)))
    os.fsync(parent)


def configure_campaign(base, *, profile_id, first_day, roots, first_seed,
                       reference_fx_run, source_paths=None):
    """Create one immutable plan, validating saved evidence without network I/O."""
    now = utcnow()
    if (type(profile_id) is not str or re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', profile_id) is None
            or type(roots) is not dict or set(roots) != ROOT_KEYS
            or type(first_seed) is not dict or set(first_seed) != {'intraday_id', 'daily_id'}):
        _fail('CONFIG_INVALID')
    roots = {name: _path(value) for name, value in roots.items()}
    base, reference_fx_run = _path(base), _path(reference_fx_run)
    paths = [Path(base), *(Path(value) for value in roots.values())]
    if any(a == b or a in b.parents or b in a.parents for i, a in enumerate(paths) for b in paths[i + 1:]):
        _fail('ROOTS_OVERLAP')
    if first_day < now.astimezone(NY).date().isoformat():
        _fail('FIRST_DAY_PAST')
    plan = seed_request_plan(first_day, as_of=now)
    for archive_id in first_seed.values():
        fs._digest(archive_id)
    _seed_reports(plan,
        load_toss_history(roots['history'], first_seed['intraday_id'], as_of=now).report(),
        load_toss_history(roots['history'], first_seed['daily_id'], as_of=now).report())
    load_reference_fx(reference_fx_run, as_of=now)
    profile_path = Path(roots['profiles']) / profile_id
    if profile_path.exists() or profile_path.is_symlink():
        _fail('INITIAL_PROFILE_EXISTS')
    value = dict(schema_version=1, version=VERSION, created_at=now.isoformat(), profile_id=profile_id,
        first_day=first_day, roots=roots, first_seed=first_seed, reference_fx_run=reference_fx_run,
        maximum_initial_reference_age_seconds=86400,
        code_sha256=source_hashes(source_paths, schema_version=2), actual_trades=False)
    with fs._directory(base, create=True) as parent:
        _write_record(parent, 'campaign.json', value)
    return _seal(value)


def _load(parent, source_paths):
    value = _read_record(parent, 'campaign.json')
    expected = {'schema_version', 'version', 'created_at', 'profile_id', 'first_day', 'roots',
                'first_seed', 'reference_fx_run', 'maximum_initial_reference_age_seconds',
                'code_sha256', 'actual_trades', 'sha256'}
    if (set(value) != expected or value['schema_version'] != 1 or value['version'] != VERSION
            or value['actual_trades'] is not False or value['maximum_initial_reference_age_seconds'] != 86400
            or set(value['roots']) != ROOT_KEYS
            or value['code_sha256'] != source_hashes(source_paths, schema_version=2)):
        _fail('CONFIG_OR_CODE_CHANGED')
    for path in (*value['roots'].values(), value['reference_fx_run']):
        _path(path)
    if re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', value['profile_id']) is None:
        _fail('CONFIG_INVALID')
    return value


def _verify_code(plan, source_paths):
    if plan['code_sha256'] != source_hashes(source_paths, schema_version=2):
        _fail('CONFIG_OR_CODE_CHANGED')


@contextmanager
def _locked(base):
    with fs._directory(base) as parent:
        fd = os.open('run.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
        try:
            fs._private(os.fstat(fd))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                _fail('ALREADY_RUNNING')
            named = os.stat('run.lock', dir_fd=parent, follow_symlinks=False)
            pinned = os.fstat(fd)
            if (named.st_dev, named.st_ino) != (pinned.st_dev, pinned.st_ino):
                _fail('LOCK_CHANGED')
            yield parent
            named = os.stat('run.lock', dir_fd=parent, follow_symlinks=False)
            if (named.st_dev, named.st_ino) != (pinned.st_dev, pinned.st_ino):
                _fail('LOCK_CHANGED')
        finally:
            os.close(fd)


def _check_stop(stop):
    if stop.reason is not None:
        raise CampaignStopped('PAPER_CAMPAIGN_STOP_REQUESTED')


async def _prepare(operation, stop):
    """Cancel preparation once on a cooperative stop, retaining all cleanup."""
    _check_stop(stop)
    task = asyncio.create_task(operation())
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=.1)
            if stop.reason is not None:
                task.cancel()
                try:
                    await await_cleanup(task)
                except asyncio.CancelledError:
                    pass
                _check_stop(stop)
        result = task.result()
        _check_stop(stop)
        return result
    except BaseException:
        if not task.done():
            task.cancel()
        try:
            await await_cleanup(task)
        except asyncio.CancelledError:
            pass
        raise


def _options(plan, inputs_id):
    roots = plan['roots']
    return dict(inputs_base=Path(roots['inputs']), inputs_id=inputs_id,
                history_base=Path(roots['history']), actions_base=Path(roots['actions']))


def _state(plan, source_paths):
    roots = plan['roots']
    return read_noise_profile_state(roots['profiles'], plan['profile_id'],
        inputs_base=roots['inputs'], history_base=roots['history'], actions_base=roots['actions'],
        source_paths=source_paths, as_of=utcnow())


def _ready(state):
    _require_clean(state)
    if (state['paper_runtime']['phase'] != 'CLEAN' or state['position']['quantity'] != 0
            or state.get('paper_exit_intent') is not None or state['kill_level']
            or any(order['status'] in ACTIVE for order in state['orders'])):
        _fail('ACCOUNT_REVIEW_REQUIRED')


def _previous(days, day, plan):
    names = sorted(os.listdir(days))
    if len(names) >= 512:
        _fail('DAY_LIMIT')
    previous = None
    for name in names:
        if date.fromisoformat(name).isoformat() != name or name >= day:
            _fail('DAY_ALREADY_ATTEMPTED_OR_FUTURE')
        with fs._subdirectory(days, name) as directory:
            if 'failure.json' in os.listdir(directory):
                _fail('PREVIOUS_DAY_REQUIRES_REVIEW')
            try:
                value = _read_record(directory, 'result.json')
            except (OSError, ValueError):
                _fail('PREVIOUS_DAY_REQUIRES_REVIEW')
        if (value.get('status') != 'COMPLETED' or value.get('day') != name
                or value.get('campaign_sha256') != plan['sha256']):
            _fail('PREVIOUS_DAY_REQUIRES_REVIEW')
        previous = value
    return previous


async def _seed(plan, day, settings):
    roots = plan['roots']
    async with broker_process_scope(shared_broker_root=Path(roots['shared']), config=settings) as runtime:
        async with runtime.session(settings, priority='background', read_only=True,
                                   transport=PaperBrokerTransport()) as client:
            return await collect_seed_history(client, day=day, output=Path(roots['observations']),
                                              history_base=Path(roots['history']), max_pages=128)


async def _run_day(directory, plan, day, previous, stop, source_paths):
    roots, profile_id = plan['roots'], plan['profile_id']
    stage = 'PREFLIGHT'
    settings = Settings(dry_run=True, data_source='toss')
    try:
        _check_stop(stop)
        old_state = None
        if day == plan['first_day']:
            if previous is not None or (Path(roots['profiles']) / profile_id).exists():
                _fail('INITIAL_PROFILE_EXISTS')
            seed = plan['first_seed']
        else:
            if previous is None:
                _fail('INITIAL_DAY_NOT_COMPLETED')
            old_state = _state(plan, source_paths)
            _ready(old_state)
            if (old_state['noise_area']['day'] != previous['day']
                    or old_state['noise_runtime']['inputs_archive_id'] != previous['inputs_id']
                    or old_state['paper_runtime']['profile_sha256'] != previous['profile_sha256']):
                _fail('PREVIOUS_BINDING_CHANGED')
            stage = 'SEED_HISTORY'
            _, seed = await _prepare(lambda: _seed(plan, day, settings), stop)
        stage = 'DAILY_INPUTS'
        _, prepared = await _prepare(lambda: prepare_daily_inputs(
            intraday_id=seed['intraday_id'], daily_id=seed['daily_id'], day=day,
            output=Path(roots['observations']), history_base=Path(roots['history']),
            actions_base=Path(roots['actions']), inputs_base=Path(roots['inputs'])), stop)
        inputs_id = prepared['inputs_id']
        options = _options(plan, inputs_id)
        _write_record(directory, 'inputs.json', dict(day=day, campaign_sha256=plan['sha256'],
            inputs_id=inputs_id, intraday_id=seed['intraday_id'], daily_id=seed['daily_id']))
        _check_stop(stop)
        now = utcnow()
        bundle = load_inputs(options['inputs_base'], inputs_id, history_base=options['history_base'],
                             actions_base=options['actions_base'], as_of=now)
        context = bundle.context()
        _window(context, now)
        if context.day != day or not NoiseActionGate(context, actions_base=options['actions_base'], as_of=now).status(
                as_of=now)['entry_ready']:
            _fail('FRESH_DAILY_INPUTS_REQUIRED')
        _verify_code(plan, source_paths)
        if old_state is None:
            stage = 'INITIALIZE'
            fx = load_reference_fx(plan['reference_fx_run'], as_of=now)
            age = (now - fs._time(fx['fx_as_of'])).total_seconds()
            if not 0 <= age <= plan['maximum_initial_reference_age_seconds']:
                _fail('INITIAL_REFERENCE_TOO_OLD')
            _check_stop(stop)
            initialize_noise_profile(roots['profiles'], profile_id, reference_fx=fx['reference_fx'],
                fx_as_of=fx['fx_as_of'], fx_source=fx['fx_source'], settings=settings,
                noise_options=options, source_paths=source_paths, as_of=now)
        else:
            stage = 'ROLLOVER'
            rollover_noise_profile(roots['profiles'], profile_id, credential_settings=settings,
                noise_options=_options(plan, old_state['noise_runtime']['inputs_archive_id']),
                next_inputs_id=inputs_id, as_of=now, source_paths=source_paths)
        _check_stop(stop)
        _verify_code(plan, source_paths)
        stage = 'PAPER_RUN'
        outcome = await run_noise_profile(roots['profiles'], profile_id, credential_settings=settings,
            noise_options=options, shared_broker_root=Path(roots['shared']), capture_root=Path(roots['capture']),
            start_paper=True, stop=stop, source_paths=source_paths)
        state = _state(plan, source_paths)
        _verify_code(plan, source_paths)
        _ready(state)
        if (outcome['reason'] != 'MARKET_CLOSE' or outcome['phase'] != 'CLEAN'
                or state['noise_runtime']['inputs_archive_id'] != inputs_id or utcnow() < context.closing):
            _fail('DAY_STOP_REQUIRES_REVIEW')
        for name in ('capture_evidence', 'rest_evidence'):
            evidence = outcome.get(name)
            if (type(evidence) is not dict or evidence.get('status') != 'COMPLETE'
                    or evidence.get('artifact_verified') is not True):
                _fail('OBSERVATIONS_REQUIRE_REVIEW')
        value = dict(status='COMPLETED', day=day, campaign_sha256=plan['sha256'],
            profile_id=profile_id, profile_sha256=state['paper_runtime']['profile_sha256'],
            inputs_id=inputs_id, finished_at=utcnow().isoformat(), outcome=outcome,
            actual_trades=False, performance_evidence=False)
        _write_record(directory, 'result.json', value)
        return value
    except BaseException as error:
        # Failure records never authorize a restart or replace the account.
        try:
            _write_record(directory, 'failure.json', dict(status='STOPPED' if isinstance(error, CampaignStopped) else 'FAILED',
                day=day, campaign_sha256=plan['sha256'], stage=stage,
                reason='STOP_REQUESTED' if stop.reason else 'DAY_OPERATION_FAILED',
                recorded_at=utcnow().isoformat(), actual_trades=False))
        except Exception:
            pass
        raise


async def run_campaign_day(base, *, start_paper=False, stop=None, source_paths=None):
    """At most one attempt per NY session; failures require explicit review."""
    if start_paper is not True or stop is not None and type(stop) is not NoiseProcessStop:
        _fail('EXPLICIT_PAPER_START_REQUIRED')
    stop = stop or NoiseProcessStop()
    with _locked(base) as parent:
        plan = _load(parent, source_paths)
        _check_stop(stop)
        now = utcnow()
        day = now.astimezone(NY).date().isoformat()
        if day < plan['first_day'] or not calendar().is_session(day):
            return dict(status='SKIPPED', reason='NOT_A_TARGET_SESSION', actual_trades=False)
        opening, closing = (calendar().session_open(day).to_pydatetime(), calendar().session_close(day).to_pydatetime())
        if not opening + timedelta(minutes=15) <= now < closing:
            return dict(status='SKIPPED', reason='OUTSIDE_DAILY_WINDOW', actual_trades=False)
        try:
            os.mkdir('days', mode=0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass
        with fs._subdirectory(parent, 'days') as days:
            previous = _previous(days, day, plan)
            os.mkdir(day, mode=0o700, dir_fd=days)
            os.fsync(days)
            with fs._subdirectory(days, day) as directory:
                _write_record(directory, 'attempt.json', dict(day=day, campaign_sha256=plan['sha256'],
                    started_at=now.isoformat(), initial_funding_allowed=day == plan['first_day']))
                return await _run_day(directory, plan, day, previous, stop, source_paths)
