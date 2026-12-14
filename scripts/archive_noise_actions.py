"""Preserve an already captured public corporate-action source investigation.

Offline diagnostic: validates capture hashes, retains original and derived
receipts separately, and evaluates each observation at its actual receipt time.
It does not collect data, construct a trading context, or promote a strategy.
"""
import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path

from backend.app.noise_target_actions import parse_direxion_income_table, parse_nyse_target_day
from backend.app.research_runs import ResearchRun, latest_run

ROOT = Path(__file__).resolve().parents[1]
STEMS = ("nasdaq_soxl_dividends", "nyse_corporate_actions", "nyse_corpax_base", "nyse_corpax_component",
         "nyse_current_day", "nyse_target_day", "nyse_known_split", "issuer_schedule_embed",
         "issuer_september_embed", "yahoo_soxl_events")


def archive_investigation(source, output, *, day, next_day):
    source, output = Path(source), Path(output)
    inputs, captures, index = {}, {}, []
    for stem in STEMS:
        names = [f"noise-actions-{stem}.{suffix}" for suffix in ("body", "receipt.json", "parser-receipt.json")]
        contents = {name: (source / name).read_bytes() for name in names}
        raw, receipt_raw, derived_raw = (contents[name] for name in names)
        receipt, derived = json.loads(receipt_raw), json.loads(derived_raw)
        expected = {**receipt, "request_sha256": hashlib.sha256(receipt["request_url"].encode()).hexdigest()}
        if (receipt["raw_sha256"] != hashlib.sha256(raw).hexdigest()
                or receipt["body_size"] != len(raw) or derived != expected):
            raise ValueError("ACTION_INVESTIGATION_SOURCE_CHANGED")
        inputs.update(contents)
        captures[stem] = (raw, derived)
        index.append(dict(name=stem, url=receipt["request_url"], received_at=receipt["received_at"],
                          raw_sha256=receipt["raw_sha256"], body_size=len(raw), status=receipt["status"]))
    observations = {}
    for stem, target in (("nyse_current_day", day), ("nyse_target_day", next_day)):
        raw, receipt = captures[stem]
        observations[stem] = parse_nyse_target_day([(raw, receipt)], symbol="SOXL", day=target,
            as_of=datetime.fromisoformat(receipt["received_at"]))
    raw, receipt = captures["issuer_september_embed"]
    observations["issuer_income"] = parse_direxion_income_table(raw, receipt, symbol="SOXL", day=day,
        as_of=datetime.fromisoformat(receipt["received_at"]))
    code_names = ("backend/app/noise_target_actions.py", "backend/app/market.py", "backend/app/domain.py",
                  "backend/app/research_runs.py", "scripts/archive_noise_actions.py", "requirements-lock.txt")
    run = ResearchRun(output, inputs=inputs, code_files={name: ROOT / name for name in code_names})
    run.write_json("protocol.json", dict(schema_version=1, mode="PUBLIC_SOURCE_INVESTIGATION",
        decision_time="Each individual original receipt; not the archive publication time",
        day=day, next_day=next_day, original_receipts_preserved=True,
        normalized_receipt_change="Added SHA256(request_url) only; never restamped",
        live_observation=False, performance_evidence=False, runtime_eligible=False))
    run.write_json("selection-lock.json", dict(selected=None, promotion_allowed=False,
        reason="Source investigation only; no strategy activation, context binding or performance evaluation."))
    run.write_json("result.json", dict(captures=index, observations=observations, runtime_eligible=False))
    run.write_bytes("source-audit.md", (ROOT / "docs/NOISE_TARGET_ACTIONS_EVIDENCE.md").read_bytes())
    run.commit()
    verified = latest_run(output)
    if verified is None or verified[0] != run.path:
        raise ValueError("ACTION_INVESTIGATION_PUBLICATION_CHANGED")
    return run.path, observations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "data/noise-actions-investigation")
    parser.add_argument("--day", required=True)
    parser.add_argument("--next-day", required=True)
    args = parser.parse_args()
    path, observed = archive_investigation(args.source, args.output, day=args.day, next_day=args.next_day)
    print(json.dumps(dict(path=str(path), runtime_eligible=False,
        current_day_observation=observed["nyse_current_day"]["observation"],
        next_day_mature=observed["nyse_target_day"]["mature_after_open"],
        issuer_income_cash_status=observed["issuer_income"]["cash_status"]), ensure_ascii=False))


if __name__ == "__main__":
    main()
