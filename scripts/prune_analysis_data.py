"""Daily, allowlisted analysis-input retention; never remove reports or order records."""
import argparse
import fcntl
import json
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path

from backend.app.discord_commands import write_private_json
from backend.app.korean_research import KST
from scripts.prune_korean_news import ROOT, dated_before, safe_path

INPUT_NAMES = {'inputs.json', 'discovery.json', 'company-evidence.json', 'news.json',
               'universe.json', 'prices.json', 'calendar.json'}


def acquire(stack, root, path):
    if not safe_path(root, path):
        raise ValueError('UNSAFE_LOCK_PATH')
    handle = stack.enter_context(path.open('a'))
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def candidates(root, day, source=False):
    # Never traverse symlinks, and never delete unrecognized files.
    for path in day.iterdir():
        if not safe_path(root, path):
            continue
        if path.is_file():
            if source and path.suffix == '.json' and path.name != 'input-retention.json':
                yield path
        elif path.is_dir():
            for item in path.iterdir():
                if not safe_path(root, item) or not item.is_file():
                    continue
                if source and item.suffix == '.json':
                    yield item
                elif item.name in INPUT_NAMES:
                    yield item
                elif path.name == 'research-cache' and item.name.startswith('analysis-') and item.suffix == '.json':
                    yield item


def prune(root=ROOT, *, apply=False, now=None):
    root = Path(root).resolve()
    now = now or datetime.now(KST)
    base = root / 'data/briefings'
    if not safe_path(root, base):
        raise ValueError('UNSAFE_BASE_PATH')
    base.mkdir(parents=True, exist_ok=True)
    stats = {'checked_at': now.isoformat(), 'mode': 'APPLY' if apply else 'DRY_RUN',
             'files': 0, 'bytes': 0, 'busy': [], 'input_days': 30, 'source_days': 90}
    with ExitStack() as outer:
        acquire(outer, root, base / 'analysis-cleanup.lock')
        for market in ('us', 'morning'):
            directory = base / market
            if not safe_path(root, directory) or not directory.is_dir():
                continue
            with ExitStack() as market_stack:
                if market == 'us':
                    try:
                        acquire(market_stack, root, directory / 'job.lock')
                        acquire(market_stack, root, directory / 'news.lock')
                    except BlockingIOError:
                        stats['busy'].append(market)
                        continue
                groups = [(directory, 30, False)]
                if market == 'us':
                    groups += [(directory / name, 90, True) for name in ('sec', 'financials', 'news', 'news-discovered')]
                for parent, days, source in groups:
                    if not safe_path(root, parent) or not parent.is_dir():
                        continue
                    cutoff = now.astimezone(KST).date() - timedelta(days=days - 1)
                    for day in sorted(parent.iterdir()):
                        if not safe_path(root, day) or not day.is_dir() or not dated_before(day, cutoff):
                            continue
                        with ExitStack() as day_stack:
                            if market == 'morning':
                                try:
                                    acquire(day_stack, root, day / 'prepare.lock')
                                except BlockingIOError:
                                    stats['busy'].append(str(day.relative_to(base)))
                                    continue
                            paths = list(candidates(root, day, source))
                            # Recently modified old runs may be undergoing manual recovery.
                            paths = [p for p in paths if p.stat().st_mtime < now.timestamp() - 86400]
                            marker = day / 'input-retention.json'
                            if not safe_path(root, marker):
                                raise ValueError('UNSAFE_MARKER_PATH')
                            if paths and apply:
                                write_private_json(marker, {'pruned_at': now.isoformat(), 'keep_days': days,
                                    'original_inputs_unavailable': True,
                                    'policy': 'ALLOWLISTED_INPUTS_ONLY_REPORTS_PRESERVED'})
                            for path in paths:
                                size = path.stat().st_size
                                if apply:
                                    path.unlink()
                                stats['files'] += 1
                                stats['bytes'] += size
        if apply:
            target = base / 'last-analysis-cleanup.json'
            if not safe_path(root, target):
                raise ValueError('UNSAFE_STATS_PATH')
            write_private_json(target, stats)
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    print(json.dumps(prune(apply=args.apply), ensure_ascii=False))


if __name__ == '__main__':
    main()
