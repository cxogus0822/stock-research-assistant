"""Offline package checks; reports filenames/categories, never secret values."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP = {'.git', '.venv', 'node_modules', '__pycache__', '.pytest_cache', '.ruff_cache', 'dist', '.tools'}
DENIED_DIRS = {'.aws', '.codex', '.claude', '.agents', '.auth'}
PATTERNS = {
    'private_key': re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----'),
    'api_token': re.compile(r'\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{24,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})'),
    'discord_webhook': re.compile(r'https://(?:discord(?:app)?\.com)/api/webhooks/\d+/[A-Za-z0-9_-]+'),
    'personal_home': re.compile(r'/home/[A-Za-z0-9_.-]+/|[A-Za-z]:\\Users\\[^\\\s]+\\'),
}


def scan(root=ROOT):
    root = Path(root)
    tracked = set()
    if (root / '.git').exists():
        result = subprocess.run(['git', 'ls-files', '-z'], cwd=root, capture_output=True, check=True)
        tracked = {root / name for name in result.stdout.decode().split('\0') if name}
    paths = tracked | {p for p in root.rglob('*') if not (set(p.relative_to(root).parts) & SKIP)}
    findings = []
    for path in sorted(paths):
        rel = path.relative_to(root)
        if path.is_symlink():
            findings.append((str(rel), 'symlink'))
            continue
        if not path.is_file():
            continue
        forbidden = (bool(set(rel.parts) & (DENIED_DIRS | SKIP))
                     or (rel.parts[0] == 'data' and str(rel) != 'data/.gitkeep')
                     or (path.name.startswith('.env') and path.name not in ('.env.example', '.env.analysis.example'))
                     or path.suffix in ('.db', '.sqlite', '.sqlite3', '.log', '.pem', '.key', '.p12', '.pfx', '.zip')
                     or path.name in ('MIGRATION_MANIFEST.json', 'market-diagnostics-latest.json'))
        if forbidden:
            findings.append((str(rel), 'private_or_generated_file'))
            continue
        try:
            text = path.read_text(encoding='utf-8')
        except UnicodeError:
            findings.append((str(rel), 'unexpected_binary'))
            continue
        for category, pattern in PATTERNS.items():
            if pattern.search(text):
                findings.append((str(rel), category))
    return findings


def main():
    findings = scan()
    for path, category in findings:
        print(f'{category}: {path}')
    print(f'Public source check: {len(findings)} finding(s).')
    return bool(findings)


if __name__ == '__main__':
    raise SystemExit(main())
