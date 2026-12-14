import fcntl
import os
from datetime import datetime

from backend.app.korean_research import KST
from scripts.prune_analysis_data import prune

NOW = datetime(2026, 12, 6, 4, tzinfo=KST)


def put(root, name):
    p = root / 'data/briefings' / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{}')
    os.utime(p, (1, 1))
    return p


def test_retention_preserves_results_boundaries_and_unknowns(tmp_path):
    old = put(tmp_path, 'us/2026-11-06/run/inputs.json')
    protected = [put(tmp_path, 'us/2026-11-07/run/inputs.json'),
                 put(tmp_path, 'us/2026-11-06/run/ready.json'),
                 put(tmp_path, 'us/2026-11-06/run/analysis.json'),
                 put(tmp_path, 'us/2026-11-06/run/orders.json'),
                 put(tmp_path, 'us/sec/2026-11-06/AAPL.json')]
    source = put(tmp_path, 'us/sec/2026-09-01/AAPL.json')
    assert prune(tmp_path, now=NOW)['files'] == 2
    assert old.exists() and source.exists()
    assert prune(tmp_path, now=NOW, apply=True)['files'] == 2
    assert not old.exists() and not source.exists()
    assert all(p.exists() for p in protected)
    assert prune(tmp_path, now=NOW, apply=True)['files'] == 0


def test_busy_market_and_day_are_skipped(tmp_path):
    old = put(tmp_path, 'us/2026-10-01/run/inputs.json')
    kr = put(tmp_path, 'morning/2026-10-01/run/company-evidence.json')
    with (old.parents[2] / 'job.lock').open('a') as us_lock, (kr.parents[1] / 'prepare.lock').open('a') as kr_lock:
        for lock in (us_lock, kr_lock):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = prune(tmp_path, now=NOW, apply=True)
        assert len(result['busy']) == 2
        assert old.exists() and kr.exists()


def test_symlinks_and_recent_writes_are_preserved(tmp_path):
    target = put(tmp_path, 'protected.json')
    link = put(tmp_path, 'us/2026-10-01/run/inputs.json')
    link.unlink()
    link.symlink_to(target)
    recent = put(tmp_path, 'us/2026-10-01/run/discovery.json')
    os.utime(recent, (NOW.timestamp(), NOW.timestamp()))
    assert prune(tmp_path, now=NOW, apply=True)['files'] == 0
    assert target.exists() and link.exists() and recent.exists()
