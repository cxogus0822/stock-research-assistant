"""Collect or inspect four public Yahoo snapshots; never uses broker access."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.app.research_archive import DEFAULT_ROOT, archive_status, collect_archive  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--collect", action="store_true", help="Fetch SOXL/TQQQ 5m and 1d snapshots")
    action.add_argument("--status", action="store_true", help="Show receipt and newest-bar metadata only")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args()
    if args.collect:
        records = collect_archive(args.root)
        print(json.dumps({"collections": records}, ensure_ascii=False, indent=2))
        return int(any(row["status"] != "ok" for row in records))
    print(json.dumps(archive_status(args.root), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
