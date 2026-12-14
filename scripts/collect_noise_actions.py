"""Capture public target-day action observations into a separate research run.

Explicit --collect is required. No broker, Discord, strategy activation or
orders. Each received body and receipt is saved before the next public GET.
Incomplete runs retain their captures without replacing the completed pointer.
"""
import argparse
import asyncio
import json
import os
from contextlib import contextmanager
from pathlib import Path

from backend.app.noise_actions_collection import collect_target_actions
from backend.app.research_runs import ResearchRun, latest_run

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ("backend/app/noise_actions_collection.py", "backend/app/noise_target_actions.py",
           "backend/app/research_runs.py", "backend/app/market.py", "backend/app/domain.py",
           "scripts/collect_noise_actions.py", "requirements-lock.txt")


@contextmanager
def private_writes():
    """Narrow synchronous CLI writes only; never hold process umask across await."""
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


async def collect_run(output, *, day, transport=None):
    with private_writes():
        run = ResearchRun(output, inputs={}, code_files={name: ROOT / name for name in SOURCES})
        run.write_json("protocol.json", dict(schema_version=1, mode="PUBLIC_TARGET_ACTION_OBSERVATION",
            day=day, symbol="SOXL", actual_receipts=True, performance_evidence=False,
            broker_access=False, runtime_activated=False, original_evidence_directory="captures"))
        run.write_json("selection-lock.json", dict(selected=None, promotion_allowed=False,
            reason="Public action observations only; no strategy or PAPER execution is activated."))
    saved = []

    async def sink(item):
        prefix = f"captures/{len(saved) + 1:03d}-{item['source']}-{item['page'] or 0}"
        with private_writes():
            run.write_bytes(prefix + ".body", item["raw"])
            run.write_json(prefix + ".receipt.json", item["receipt"])
        saved.append(dict(source=item["source"], page=item["page"], body=prefix + ".body",
                          receipt=prefix + ".receipt.json"))

    try:
        observed = await collect_target_actions(day=day, on_capture=sink, transport=transport)
        result = {key: value for key, value in observed.items()
                  if key not in {"nyse_pages", "nyse_recheck", "yahoo_capture", "issuer_capture"}}
        with private_writes():
            run.write_json("result.json", {**result, "captures": saved})
            run.commit()
        verified = latest_run(output)
        if verified is None or verified[0] != run.path:
            raise ValueError("ACTION_COLLECTION_PUBLICATION_CHANGED")
        return run.path, result
    except (Exception, asyncio.CancelledError):
        if not run.completed:
            with private_writes():
                run.write_json("failure.json", dict(status="FAILED", capture_count=len(saved),
                    captures=saved, runtime_activated=False, reason="COLLECTION_OR_PUBLICATION_FAILED"))
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true", help="Explicitly allow public source GETs")
    parser.add_argument("--day", required=True, help="US trading date (YYYY-MM-DD)")
    parser.add_argument("--output", type=Path, default=ROOT / "data/noise-action-observations")
    args = parser.parse_args()
    if not args.collect:
        parser.error("--collect is required for public network observation")
    path, observed = asyncio.run(collect_run(args.output, day=args.day))
    report = observed["report"]
    print(json.dumps(dict(path=str(path), day=report["day"],
        usable_for_paper_context=report["usable_for_paper_context"],
        valid_until=report["valid_until"], reasons=report["reasons"], runtime_activated=False),
        ensure_ascii=False))


if __name__ == "__main__":
    main()
