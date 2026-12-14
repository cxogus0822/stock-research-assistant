import fcntl
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_news import collect_news
from scripts.prune_korean_news import prune

NOW = datetime.fromisoformat('2026-10-04T03:00:00+09:00')


def put(root, path, data):
    path = root/path
    write_private_json(path,data)
    return path


def test_preview_then_weekly_prune_keeps_boundary_reports_and_orders(tmp_path):
    old = put(tmp_path,'data/briefings/news/2026-09-27/old.json',{'text':'old'})
    boundary = put(tmp_path,'data/briefings/news/2026-09-28/keep.json',{'text':'keep'})
    recent = put(tmp_path,'data/briefings/news/2026-10-04/today.json',{'text':'today'})
    prefix='data/briefings/morning/2026-09-27/run/'
    snapshot=put(tmp_path,prefix+'news.json',{'articles':[{'text':'old'}]})
    packet=put(tmp_path,prefix+'company-evidence.json',{'packets':[{'financials':[1],
        'originals':[{'text':'filing'}], 'news_originals':[{'id':'a','text':'old news','content_sha256':'retained'}]}]})
    report=put(tmp_path,prefix+'ready.json',{'report':'keep exact'})
    analysis=put(tmp_path,prefix+'analysis.json',{'conclusion':'keep exact'})
    order=put(tmp_path,'data/discord/manual-orders.json',{'orders':'never touch'})
    fresh_snapshot=put(tmp_path,'data/briefings/morning/2026-10-04/run/news.json',{'articles':[1]})
    first=put(tmp_path,'data/briefings/news-first-check.json',{'captured_at':'2026-09-27T12:00:00+09:00'})
    preserved={p:p.read_bytes() for p in [boundary,recent,report,analysis,order,fresh_snapshot]}
    preview=prune(tmp_path,now=NOW)
    assert preview['article_files']==1 and old.exists() and snapshot.exists()
    assert not (tmp_path/'data/briefings/news/retention.json').exists()
    result=prune(tmp_path,apply=True,now=NOW)
    assert result['retained_from']=='2026-09-28'
    assert not old.exists() and not snapshot.exists() and not first.exists()
    assert all(p.read_bytes()==raw for p,raw in preserved.items())
    data=read_json(packet)
    assert data['packets'][0]['originals'][0]['text']=='filing'
    assert data['packets'][0]['financials']==[1]
    assert 'text' not in data['packets'][0]['news_originals'][0]
    assert data['packets'][0]['news_originals'][0]['content_sha256']=='retained'
    assert data['news_retention']['original_packet_hash_no_longer_reproducible']
    again=prune(tmp_path,apply=True,now=NOW)
    assert again['article_files']==again['snapshot_files']==again['snapshot_article_bodies']==0


def test_skip_symlinks_and_active_analysis(tmp_path):
    external=put(tmp_path,'untouched.json',{'secret':'not news'})
    archive=tmp_path/'data/briefings/news'
    archive.mkdir(parents=True)
    day=archive/'2026-09-20'
    day.mkdir()
    (day/'link.json').symlink_to(external)
    (archive/'2026-09-21').symlink_to(tmp_path,target_is_directory=True)
    run='data/briefings/morning/2026-09-20/active/'
    snapshot=put(tmp_path,run+'news.json',{'articles':[]})
    put(tmp_path,run+'state.json',{'status':'ANALYZING'})
    prune(tmp_path,apply=True,now=NOW)
    assert external.exists() and snapshot.exists() and (day/'link.json').is_symlink()


def test_cleanup_never_runs_during_collection(tmp_path):
    archive=tmp_path/'data/briefings/news'
    archive.mkdir(parents=True)
    with (archive/'retention.lock').open('a') as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        with pytest.raises(ValueError,match='NEWS_ARCHIVE_BUSY'):
            prune(tmp_path,apply=True,now=NOW)
    assert not (archive/'retention.json').exists()


@pytest.mark.asyncio
async def test_collector_does_not_reintroduce_deleted_history(tmp_path,monkeypatch):
    put(tmp_path,'data/briefings/news/retention.json',{'retained_from':'2026-09-28'})
    fetch=AsyncMock(return_value={'limitations':'existing limitation'})
    monkeypatch.setattr('backend.app.korean_news._collect_news',fetch)
    result=await collect_news(tmp_path,{'start_date':'2026-09-20','information_cutoff':NOW.isoformat()},sources=())
    assert fetch.call_args.args[1]['start_date']=='2026-09-28'
    assert result['requested_start_date']=='2026-09-20' and '삭제 정책' in result['limitations']


def test_retention_boundary_never_moves_backwards(tmp_path):
    put(tmp_path,'data/briefings/news/retention.json',{'retained_from':'2026-09-29'})
    assert prune(tmp_path,apply=True,now=NOW)['retained_from']=='2026-09-29'
