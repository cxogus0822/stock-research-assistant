"""Explicit Noise PAPER commands. Existing services are never started or changed."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.app.broker_process import BrokerProcessTerminated, broker_process_scope, run_cli
from backend.app.config import Settings
from backend.app.domain import utcnow
from backend.app.noise_input_collection import collect_seed_history, prepare_daily_inputs, seed_request_plan
from backend.app.paper_broker_transport import PaperBrokerTransport
from backend.app.paper_noise_actions_gate import NoiseActionGate
from backend.app.paper_noise_inputs import load_inputs
from backend.app.paper_noise_process import _window, run_noise_cli, run_noise_profile
from backend.app.paper_reference_fx import collect_reference_fx
from backend.app.paper_runtime import initialize_noise_profile, rollover_noise_profile


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    commands = p.add_subparsers(dest="command", required=True)
    seed = commands.add_parser("collect-history", help="Read-only capture of 14 completed sessions")
    seed.add_argument("--collect", action="store_true", required=True)
    seed.add_argument("--day", required=True)
    seed.add_argument("--output", type=Path, required=True)
    seed.add_argument("--history-root", type=Path, required=True)
    seed.add_argument("--shared-broker-root", type=Path, required=True)
    seed.add_argument("--max-pages", type=int, default=128)
    fx = commands.add_parser("collect-reference-fx", help="Capture a display-rate reference; never convert money")
    fx.add_argument("--collect", action="store_true", required=True)
    fx.add_argument("--output", type=Path, required=True)
    fx.add_argument("--shared-broker-root", type=Path, required=True)
    prepare = commands.add_parser("prepare-inputs", help="Collect public actions using explicit history IDs")
    prepare.add_argument("--collect", action="store_true", required=True)
    prepare.add_argument("--day", required=True)
    prepare.add_argument("--output", type=Path, required=True)
    prepare.add_argument("--intraday-id", required=True)
    prepare.add_argument("--daily-id", required=True)
    for name in ("history", "actions", "inputs"):
        prepare.add_argument("--" + name + "-root", type=Path, required=True)
    for name in ("initialize", "rollover", "run"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--profiles-root", type=Path, required=True)
        cmd.add_argument("--profile-id", required=True)
        cmd.add_argument("--inputs-id", required=True)
        for root in ("history", "actions", "inputs"):
            cmd.add_argument("--" + root + "-root", type=Path, required=True)
        if name == "initialize":
            for field in ("reference-fx", "fx-as-of", "fx-source"):
                cmd.add_argument("--" + field, required=True)
        elif name == "rollover":
            cmd.add_argument("--next-inputs-id", required=True)
        else:
            cmd.add_argument("--shared-broker-root", type=Path, required=True)
            cmd.add_argument("--capture-root", type=Path, required=True)
            cmd.add_argument("--start-paper", action="store_true", help="Explicitly start and resume PAPER decisions")
    return p


def _settings():
    # Runtime/profile code pins public risk settings. These overrides keep this
    # command read-only even when the surrounding installation has other modes.
    return Settings(dry_run=True, data_source="toss")


def _options(args):
    return dict(inputs_base=args.inputs_root, inputs_id=args.inputs_id,
                history_base=args.history_root, actions_base=args.actions_root)


async def _seed(args):
    seed_request_plan(args.day, as_of=utcnow())
    if not 1 <= args.max_pages <= 128:
        raise ValueError("PAGE_LIMIT_INVALID")
    settings = _settings()
    async with broker_process_scope(shared_broker_root=args.shared_broker_root, config=settings) as runtime:
        async with runtime.session(settings, priority="background", read_only=True,
                                   transport=PaperBrokerTransport()) as client:
            path, result = await collect_seed_history(client, day=args.day, output=args.output,
                                                       history_base=args.history_root, max_pages=args.max_pages)
    return dict(status="COLLECTED", run=str(path), **result)


async def _prepare(args):
    path, result = await prepare_daily_inputs(intraday_id=args.intraday_id, daily_id=args.daily_id,
        day=args.day, output=args.output, history_base=args.history_root,
        actions_base=args.actions_root, inputs_base=args.inputs_root)
    return dict(status="PREPARED", run=str(path), **result)


async def _reference_fx(args):
    settings = _settings()
    async with broker_process_scope(shared_broker_root=args.shared_broker_root, config=settings) as runtime:
        async with runtime.session(settings, priority="background", read_only=True,
                                   transport=PaperBrokerTransport()) as client:
            path, result = await collect_reference_fx(client, output=args.output)
    return dict(status="COLLECTED", run=str(path), **result)


def dispatch(args):
    if args.command == "collect-history":
        return run_cli(lambda: _seed(args))
    if args.command == "prepare-inputs":
        return run_cli(lambda: _prepare(args))
    if args.command == "collect-reference-fx":
        return run_cli(lambda: _reference_fx(args))
    settings, options = _settings(), _options(args)
    if args.command == "initialize":
        cutoff = utcnow()
        bundle = load_inputs(options["inputs_base"], options["inputs_id"], history_base=options["history_base"],
                             actions_base=options["actions_base"], as_of=cutoff)
        context = bundle.context()
        _window(context, cutoff)
        if not NoiseActionGate(context, actions_base=options["actions_base"], as_of=cutoff).status(
                as_of=cutoff)["entry_ready"]:
            raise ValueError("PAPER_NOISE_FRESH_INITIAL_INPUTS_REQUIRED")
        profile = initialize_noise_profile(args.profiles_root, args.profile_id,
            reference_fx=args.reference_fx, fx_as_of=args.fx_as_of, fx_source=args.fx_source,
            settings=settings, noise_options=options)
        return dict(status="INITIALIZED", profile_id=profile["profile_id"],
                    profile_sha256=profile["sha256"], actual_trades=False)
    if args.command == "rollover":
        result = rollover_noise_profile(args.profiles_root, args.profile_id,
            credential_settings=settings, noise_options=options, next_inputs_id=args.next_inputs_id, as_of=utcnow())
        return dict(status="ROLLED_OVER", profile_id=args.profile_id, binding=result["binding"], actual_trades=False)
    return run_noise_cli(lambda stop: run_noise_profile(args.profiles_root, args.profile_id,
        credential_settings=settings, noise_options=options, shared_broker_root=args.shared_broker_root,
        capture_root=args.capture_root, start_paper=args.start_paper, stop=stop))


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = dispatch(args)
    except BrokerProcessTerminated:
        print(json.dumps(dict(status="STOPPED", reason="COLLECTION_TERMINATED")))
        return 130
    except Exception:
        # Arbitrary errors may contain credential paths, URLs or provider bodies.
        print(json.dumps(dict(status="FAILED", reason="NOISE_PAPER_COMMAND_FAILED")))
        return 1
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
