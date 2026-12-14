"""Configure and explicitly run a single persistent PAPER campaign; never live orders."""
import argparse
import json
from pathlib import Path

from backend.app.paper_noise_campaign import ROOT_KEYS, configure_campaign, run_campaign_day
from backend.app.paper_noise_process import run_noise_cli


def parser():
    value = argparse.ArgumentParser(description=__doc__)
    commands = value.add_subparsers(dest='command', required=True)
    configure = commands.add_parser('configure', help='Seal saved inputs and paths; no service or PAPER activation')
    configure.add_argument('--campaign-root', type=Path, required=True)
    configure.add_argument('--profile-id', required=True)
    configure.add_argument('--first-day', required=True)
    configure.add_argument('--reference-fx-run', type=Path, required=True)
    configure.add_argument('--intraday-id', required=True)
    configure.add_argument('--daily-id', required=True)
    for name in sorted(ROOT_KEYS):
        configure.add_argument('--' + name + '-root', type=Path, required=True)
    tick = commands.add_parser('tick', help='Attempt the current NY day once inside its eligible window')
    tick.add_argument('--campaign-root', type=Path, required=True)
    tick.add_argument('--start-paper', action='store_true', required=True)
    return value


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == 'configure':
            plan = configure_campaign(args.campaign_root, profile_id=args.profile_id, first_day=args.first_day,
                roots={name: getattr(args, name + '_root') for name in ROOT_KEYS},
                first_seed=dict(intraday_id=args.intraday_id, daily_id=args.daily_id),
                reference_fx_run=args.reference_fx_run)
            result = dict(status='CONFIGURED', campaign_sha256=plan['sha256'], actual_trades=False,
                          paper_runtime_started=False)
        else:
            value = run_noise_cli(lambda stop: run_campaign_day(args.campaign_root,
                start_paper=args.start_paper, stop=stop))
            result = {key: value[key] for key in ('status', 'reason', 'day', 'profile_id', 'actual_trades') if key in value}
    except Exception:
        print(json.dumps(dict(status='FAILED', reason='PAPER_CAMPAIGN_COMMAND_FAILED', actual_trades=False)))
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
