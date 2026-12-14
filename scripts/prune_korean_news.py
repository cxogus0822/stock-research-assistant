"""Weekly seven-date retention of domestic news; preserve reports and order journals."""

import argparse
import fcntl
import json
from datetime import date, datetime, timedelta
from pathlib import Path

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_research import KST, instant

ROOT = Path(__file__).resolve().parents[1]


def safe_path(root, path):
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return False
    return True


def dated_before(path, cutoff):
    try:
        return date.fromisoformat(path.name) < cutoff
    except ValueError:
        return False


def prune(root=ROOT, *, apply=False, now=None):
    root = root.resolve()
    now = now or datetime.now(KST)
    cutoff = now.astimezone(KST).date() - timedelta(days=6)
    archive = root / 'data/briefings/news'
    if not safe_path(root, archive):
        raise ValueError('UNSAFE_ARCHIVE_PATH')
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ('retention.lock', 'retention.json', 'last-cleanup.json'):
        if not safe_path(root, archive / name):
            raise ValueError('UNSAFE_ARCHIVE_PATH')
    with (archive / 'retention.lock').open('a') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('NEWS_ARCHIVE_BUSY') from None
        stats = {'checked_at':now.isoformat(), 'mode':'APPLY' if apply else 'DRY_RUN',
                 'retained_from':cutoff.isoformat(), 'article_files':0, 'snapshot_files':0,
                 'snapshot_article_bodies':0, 'bytes_released':0}
        previous = read_json(archive/'retention.json') if (archive/'retention.json').exists() else {}
        cutoff = max(cutoff, date.fromisoformat(previous.get('retained_from', cutoff.isoformat())))
        stats['retained_from'] = cutoff.isoformat()
        # Persist the lower bound first, so deleted articles cannot be re-downloaded.
        if apply:
            write_private_json(archive/'retention.json', {'retained_from':cutoff.isoformat(),
                               'updated_at':now.isoformat(), 'policy':'WEEKLY_KEEP_7_CALENDAR_DATES'})

        def remove(path, field):
            if path.is_file() and safe_path(root, path):
                size = path.stat().st_size
                if apply:
                    path.unlink()
                stats[field] += 1
                stats['bytes_released'] += size

        for day in archive.iterdir():
            if not safe_path(root, day) or not day.is_dir() or not dated_before(day, cutoff):
                continue
            for path in day.glob('*.json'):
                remove(path, 'article_files')
            if apply and not any(day.iterdir()):
                day.rmdir()
        morning = root / 'data/briefings/morning'
        if safe_path(root, morning) and morning.exists():
            for day in morning.iterdir():
                if not safe_path(root, day) or not day.is_dir() or not dated_before(day, cutoff):
                    continue
                for run in day.iterdir():
                    if not safe_path(root, run) or not run.is_dir():
                        continue
                    state = run/'state.json'
                    if state.exists() and (not safe_path(root,state) or read_json(state).get('status') in ('COLLECTING','ANALYZING')):
                        continue
                    remove(run/'news.json', 'snapshot_files')
                    path = run/'company-evidence.json'
                    if not path.is_file() or not safe_path(root,path):
                        continue
                    original = path.stat().st_size
                    data = read_json(path, 20_000_000)
                    count = 0
                    for packet in data.get('packets', []):
                        for article in packet.get('news_originals', []):
                            if 'text' in article:
                                article.pop('text')
                                article['text_deleted_at'] = now.isoformat()
                                count += 1
                    if count:
                        data['news_retention'] = {'deleted_at':now.isoformat(),
                            'reason':'WEEKLY_KEEP_7_CALENDAR_DATES', 'original_packet_hash_no_longer_reproducible':True}
                        if apply:
                            write_private_json(path,data)
                            stats['bytes_released'] += max(0,original-path.stat().st_size)
                        stats['snapshot_article_bodies'] += count
        first = root/'data/briefings/news-first-check.json'
        if safe_path(root,first) and first.is_file():
            data = read_json(first,20_000_000)
            stamp = data.get('captured_at')
            if stamp and instant(stamp).date() < cutoff:
                remove(first,'snapshot_files')
        if apply:
            write_private_json(archive/'last-cleanup.json',stats)
        return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Delete expired news inputs; default is preview')
    args = parser.parse_args()
    print(json.dumps(prune(apply=args.apply), ensure_ascii=False))


if __name__ == '__main__':
    main()
