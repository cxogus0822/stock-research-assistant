"""Triage both markets without a ticker whitelist or turnover-ranking cutoff."""

import argparse
from pathlib import Path

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_discovery import discover_filings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--filings", required=True, type=Path)
    parser.add_argument("--morning-filings", type=Path)
    parser.add_argument("--from-date", required=True, help="YYYYMMDD")
    parser.add_argument("--cutoff", required=True, help="Timezone-aware ISO timestamp")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    rows = read_json(args.filings, 20_000_000)["leads"]
    if args.morning_filings:
        rows += read_json(args.morning_filings, 20_000_000)["rows"]
    result = discover_filings([r for r in rows if r["published_date"] >= args.from_date],
                             information_cutoff=args.cutoff)
    write_private_json(args.output, result)
    print(f"공시 {result['filing_count']}건 / 기업 {result['company_count']}개 / "
          f"재료 원문 검토 대상 {len(result['candidates'])}건 · 자동 추천 아님")


if __name__ == "__main__":
    main()
