"""Immutable same-day inputs for resumable morning preparation."""
import hashlib

from backend.app.analysis_provider import SETTINGS as ANALYSIS_SETTINGS
from backend.app.briefing_ai import BRIEFING_EFFORT, BRIEFING_MODEL
from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_research import instant

BASE = ('calendar.json', 'universe.json', 'analysis-window.json', 'discovery.json', 'news.json')
SELECTED = BASE + ('source-reviews.json', 'selection.json', 'screening-coverage.json')
DETAILS = SELECTED + ('prices.json', 'company-evidence.json')
STAGES = {'SOURCES': BASE, 'SELECTED': SELECTED, 'DETAILS': DETAILS}


def save_checkpoint(directory, stage, cutoff):
    hashes = {}
    for name in STAGES[stage]:
        path = directory / name
        if path.is_symlink():
            raise ValueError('CHECKPOINT_SYMLINK')
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    write_private_json(directory / 'prepare-checkpoint.json', {
        'version': 1, 'stage': stage, 'information_cutoff': cutoff, 'files': hashes,
        'analysis_profile': ANALYSIS_SETTINGS.profile, 'analysis_model': BRIEFING_MODEL, 'analysis_effort': BRIEFING_EFFORT})


def load_checkpoint(directory, today):
    path = directory / 'prepare-checkpoint.json'
    if not path.exists():
        return None
    if path.is_symlink() or directory.is_symlink():
        raise ValueError('CHECKPOINT_SYMLINK')
    data = read_json(path)
    if (data.get('version') != 1 or data.get('stage') not in STAGES
            or instant(data['information_cutoff']).date().isoformat() != today
            or set(data.get('files', {})) != set(STAGES[data['stage']])):
        raise ValueError('CHECKPOINT_INVALID')
    for name, digest in data['files'].items():
        file = directory / name
        if file.is_symlink() or hashlib.sha256(file.read_bytes()).hexdigest() != digest:
            raise ValueError('CHECKPOINT_INPUT_CHANGED')
    if data['stage'] != 'SOURCES' and (data.get('analysis_profile') != ANALYSIS_SETTINGS.profile
                                      or data.get('analysis_model') != BRIEFING_MODEL
                                      or data.get('analysis_effort') != BRIEFING_EFFORT):
        # Public source inputs are still valid, but an old effort's selections
        # and company inputs must be rebuilt under the new analysis profile.
        return {**data, 'stage': 'SOURCES'}
    return data


def resumable_run(directory, *, testing=False):
    for path in sorted(directory.iterdir(), reverse=True):
        if (not path.is_dir() or path.is_symlink() or (('-test' in path.name) != testing)
                or not (path / 'prepare-checkpoint.json').exists() or (path / 'ready.json').exists()):
            continue
        # Validation is repeated by the pipeline. Never silently ignore tampering.
        if load_checkpoint(path, directory.name):
            return path
    return None
