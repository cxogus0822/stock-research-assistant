"""Continue a sealed, paper-only research cohort. No broker credentials needed."""

import argparse
import json
import os
from pathlib import Path

from backend.app.domain import utcnow
from backend.app.forward_validation import evaluate, freeze, import_finalized, read_protocol
from backend.app.research_archive import DEFAULT_ROOT, collect_archive, latest_snapshot, load_snapshot

PROJECT = Path(__file__).resolve().parents[1]


def snapshots(root, now):
    raw, meta = {}, {}
    for symbol in ("SOXL", "TQQQ"):
        raw[symbol], meta[symbol] = {}, {}
        for interval in ("5m", "1d"):
            record = latest_snapshot(root, symbol, interval, as_of=now)
            if not record:
                raise ValueError("NO_ARCHIVED_DATA:" + symbol + ":" + interval)
            raw[symbol][interval] = load_snapshot(root, record)
            meta[symbol][interval] = record
    return raw, meta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    parser.add_argument(
        "--init", action="store_true", help="Create first protocol only when no active cohort exists"
    )
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument(
        "--new-cohort-reason", help="Explicitly version a changed implementation; retain all old evidence"
    )
    args = parser.parse_args()
    root = args.root
    if args.collect:
        records = collect_archive(root)
        failed = [
            dict(symbol=r["symbol"], interval=r["interval"], error=r.get("error_code"))
            for r in records
            if r["status"] != "ok"
        ]
        if failed:
            print(json.dumps(dict(collection_failed=failed), ensure_ascii=False))
            raise SystemExit(2)  # Do not present an old successful snapshot as a fresh collection.
    now = utcnow()
    raw, meta = snapshots(root, now)
    active = root / "active.json"
    if not active.exists() or args.new_cohort_reason:
        if not args.init and not args.new_cohort_reason:
            raise ValueError("NO_COHORT_USE_INIT_AFTER_REVIEW")
        relative = "cohorts/" + now.strftime("%Y%m%dT%H%M%S%fZ")
        directory = root / relative
        freeze(PROJECT, directory, raw, meta, now=now)
        temp = root / "active.tmp"
        previous = json.loads(active.read_text(encoding="utf-8"))["cohort"] if active.exists() else None
        temp.write_text(
            json.dumps(dict(cohort=relative, previous=previous, reason=args.new_cohort_reason)),
            encoding="utf-8",
        )
        os.replace(temp, active)
    else:
        relative = json.loads(active.read_text(encoding="utf-8"))["cohort"]
        directory = (root / relative).resolve()
        if not directory.is_relative_to((root / "cohorts").resolve()):
            raise ValueError("INVALID_COHORT_PATH")
    read_protocol(PROJECT, directory)  # Refuse old protocol when code changed, never silently re-freeze.
    imports = {}
    for symbol in ("SOXL", "TQQQ"):
        imports[symbol] = import_finalized(
            PROJECT, directory, symbol, raw[symbol]["5m"], raw[symbol]["1d"], meta[symbol], now=now
        )
    report = evaluate(PROJECT, directory, now=now)
    print(
        json.dumps(
            dict(
                cohort=relative,
                first_eligible_session=report["first_eligible_session"],
                expected_sessions=report["expected_sessions"],
                imports=imports,
                rows=[
                    dict(symbol=r["symbol"], sessions=r["sessions"], assessment=r["assessment"])
                    for r in report["rows"]
                ],
            ),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
