"""Derive immutable NoiseArea input diagnostics from already collected Yahoo bytes."""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from backend.app.noise_evidence_archive import publish_evidence, read_yahoo_captures

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "data/research-forward")
    parser.add_argument("--output", type=Path, default=ROOT / "data/noise-evidence")
    parser.add_argument("--symbol", choices=("SOXL", "TQQQ"), required=True)
    parser.add_argument("--day", required=True)
    parser.add_argument("--as-of", help="Aware time; defaults to actual current UTC time")
    args = parser.parse_args()
    as_of = args.as_of or datetime.now(timezone.utc).isoformat()
    captures = read_yahoo_captures(args.source, args.symbol, as_of=as_of)
    archive = publish_evidence(args.output, captures, symbol=args.symbol, day=args.day, as_of=as_of)
    report = archive.report()
    print(json.dumps(dict(archive_id=archive.archive_id, symbol=report["symbol"], day=report["day"],
                          runtime_eligible=report["runtime_eligible"],
                          refusal_reasons=report["refusal_reasons"],
                          complete_seed_sessions=len(report["sessions"]),
                          previous_daily=report["daily"][-1]["date"] if report["daily"] else None),
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
