"""Offline diagnostics on one preserved, bounded prefix of actual arrivals.

Does not authenticate, contact a broker, run a trading worker, or change its DB.
The original running journal is read only. No scenario is selected by its result.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from backend.app.research_runs import ResearchRun, ResearchRunError, atomic_bytes, latest_run

PREFIX_LIMIT = 16 * 1024 * 1024
SOURCE_FILES = (
    "scripts/render_market_diagnostics.py", "scripts/render_readiness.py",
    "scripts/inspect_market_capture.py", "backend/app/journal_diagnostics.py",
    "backend/app/paper_journal_probe.py", "backend/app/research_runs.py",
    "backend/app/market_journal.py", "backend/app/engine.py", "backend/app/config.py",
    "backend/app/domain.py", "backend/app/market.py", "backend/app/portfolio.py",
    "backend/app/orders.py", "backend/app/risk.py", "backend/app/microstructure.py",
    "backend/app/price_validation.py", "backend/app/paper_price_risk.py",
    "backend/app/entry_history.py", "backend/app/storage.py", "backend/app/strategies.py",
    "backend/app/live.py", "backend/app/live_broker.py", "backend/app/toss.py",
    "backend/app/execution.py", "requirements-lock.txt",
)


def capture_prefix(source: Path, *, allowed_root: Path, max_bytes=PREFIX_LIMIT):
    source, allowed_root = Path(source), Path(allowed_root)
    if source.is_symlink() or not source.resolve().is_relative_to(allowed_root.resolve()):
        raise ResearchRunError("JOURNAL_SOURCE_OUTSIDE_ROOT")
    if source.resolve() == allowed_root.resolve():
        raise ResearchRunError("JOURNAL_SOURCE_INVALID")
    if type(max_bytes) is not int or not 1 <= max_bytes <= PREFIX_LIMIT:
        raise ResearchRunError("PREFIX_LIMIT_INVALID")
    protocol_path, event_path = source / "protocol.json", source / "events.jsonl"
    if protocol_path.is_symlink() or event_path.is_symlink() or protocol_path.stat().st_size > 32768:
        raise ResearchRunError("JOURNAL_SOURCE_INVALID")
    protocol_raw = protocol_path.read_bytes()
    if len(protocol_raw) > 32768:
        raise ResearchRunError("JOURNAL_SOURCE_INVALID")
    with event_path.open("rb") as stream:
        source_size = os.fstat(stream.fileno()).st_size
        read_bound = min(source_size, max_bytes)
        raw = stream.read(read_bound)
    if len(raw) != read_bound:
        raise ResearchRunError("SOURCE_TRUNCATED_DURING_SNAPSHOT")
    end = raw.rfind(b"\n") + 1
    if not end:
        raise ResearchRunError("NO_COMPLETE_CAPTURE_EVENTS")
    events_raw = raw[:end]
    # Validate the finite prefix before accepting paths supplied by its metadata.
    from backend.app.journal_diagnostics import validate_prefix

    validated = validate_prefix(protocol_raw, events_raw)
    protocol = json.loads(protocol_raw)
    inputs = {"journal-protocol.json": protocol_raw, "events-prefix.jsonl": events_raw}
    for entry in protocol["code_files"]:
        relative = PurePosixPath(entry["path"])
        target = source / str(relative)
        if (relative.is_absolute() or relative.parts[0] != "code"
                or ".." in relative.parts or target.is_symlink()
                or not target.resolve().is_relative_to(source.resolve())):
            raise ResearchRunError("JOURNAL_CODE_PATH_INVALID")
        if target.stat().st_size != entry["bytes"] or target.stat().st_size > 1024 * 1024:
            raise ResearchRunError("JOURNAL_CODE_CHANGED")
        code_raw = target.read_bytes()
        if len(code_raw) != entry["bytes"] or hashlib.sha256(code_raw).hexdigest() != entry["sha256"]:
            raise ResearchRunError("JOURNAL_CODE_CHANGED")
        inputs["captured-" + entry["path"]] = code_raw
    meta = dict(
        captured_at=datetime.now(timezone.utc).isoformat(), source_run=source.name,
        source_bytes_at_open=source_size, read_bound_bytes=read_bound,
        prefix_bytes=len(events_raw), trimmed_partial_tail_bytes=len(raw) - end,
        source_larger_than_cap=source_size > max_bytes, prefix_limit_bytes=max_bytes,
        verification="PREFIX_ONLY", terminal_seal_verified=False,
        captured_code_hashes_verified=True,
        prefix_events=validated["events"], prefix_last_hash=validated["last_hash"],
    )
    return inputs, meta


def run_inspection(source, *, project_root=Path("."), output_root=None):
    from backend.app.journal_diagnostics import analyze_prefix, validate_prefix
    from backend.app.paper_journal_probe import probe_protocol, run_probes

    project = Path(project_root)
    folder = Path(output_root) if output_root is not None else project / "data/market-diagnostics"
    inputs, snapshot = capture_prefix(Path(source), allowed_root=project / "data/market-journal/runs")
    archive = ResearchRun(folder, inputs=inputs, code_files={p: project / p for p in SOURCE_FILES})
    protocol = dict(
        version=1, purpose="ARRIVAL_QUALITY_AND_HYPOTHETICAL_RISK_PROBES",
        snapshot=snapshot, max_quote_age_seconds=2.0,
        hypothetical_probe=probe_protocol(),
        selection="No winner or return ranking; run every fixed hypothetical scenario.",
        live_orders=False, source_journal_mutated=False, production_db_mutated=False,
        limitations=[
            "The preserved input is a complete-line prefix, not a sealed complete run.",
            "Callback timestamps are not network arrival times or engine processing times.",
            "REST bars, original portfolio, calendar and reconciliation are not replayed from this journal.",
            "One hypothetical share is not evidence of an actual entry or strategy profitability.",
            "No result changes the frozen prospective research rules or trading mode.",
        ],
    )
    archive.write_json("protocol.json", protocol)
    archive.write_json("selection-lock.json", dict(selected_strategy=None, mode="FIXED_DIAGNOSTIC_SCENARIOS"))
    rows = validate_prefix(inputs["journal-protocol.json"], inputs["events-prefix.jsonl"])["rows"]
    diagnostics = analyze_prefix(inputs["journal-protocol.json"], inputs["events-prefix.jsonl"])
    probes = run_probes(rows)
    report = dict(run_id=archive.run_id, protocol=protocol, diagnostics=diagnostics, probes=probes)
    archive.write_json("diagnostics.json", diagnostics)
    archive.write_json("probes.json", probes)
    archive.write_json("result.json", report)
    archive.commit()
    verified = latest_run(folder)
    if verified is None or verified[0] != archive.path:
        raise ResearchRunError("LATEST_RUN_CHANGED_DURING_EXPORT")
    atomic_bytes(project.parent / "market-diagnostics-latest.json", (archive.path / "result.json").read_bytes())
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True, help="Existing local journal directory")
    args = parser.parse_args()
    report = run_inspection(args.run)
    print(json.dumps({"run_id": report["run_id"], "snapshot": report["protocol"]["snapshot"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
