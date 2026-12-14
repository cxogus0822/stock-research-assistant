"""Import one completed public action-observation run offline, without restamping.

Reads only pinned manifest/protocol/result and their fixed capture paths. It does
not fetch, repair, follow latest pointers, authenticate, or activate a runtime.
The selected manifest's hash is printed for origin tracking; local hashes do not
independently authenticate provider clocks or the source collector.
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from backend.app import noise_actions_archive as archive
from backend.app import noise_evidence_archive as fs
from backend.app import noise_target_actions as actions

MAX_MANIFEST = 256 * 1024
MAX_RESULT = 2 * 1024 * 1024
MAX_PROTOCOL = 16 * 1024
COLLECTOR_VERSION = "noise-public-actions-collector-v1"


class ActionRunImportError(ValueError):
    """Fixed errors, with no response or arbitrary filesystem content included."""


def _fail(code):
    raise ActionRunImportError("NOISE_ACTION_RUN_" + code)


def _canonical_time(value):
    result = fs._time(value)
    if type(value) is not str or result.isoformat() != value:
        _fail("TIME_INVALID")
    return result


def _artifact(directory, name, manifest, limit, *, record_name=None):
    key = record_name or name
    record = manifest["files"].get(key)
    if (type(record) is not dict or set(record) != {"path", "sha256", "bytes"}
            or record["path"] != key or type(record["bytes"]) is not int
            or not 0 < record["bytes"] <= limit):
        _fail("ARTIFACT_RECORD_INVALID")
    fs._digest(record["sha256"])
    raw = fs._read(directory, name, limit, private=False)
    if len(raw) != record["bytes"] or fs._hash(raw) != record["sha256"]:
        _fail("ARTIFACT_CHANGED")
    return raw


def _read_inputs(source, run_id, cutoff):
    if type(run_id) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", run_id):
        _fail("RUN_ID_INVALID")
    with fs._directory(source, private=False) as root, \
            fs._subdirectory(root, "runs", private=False) as runs, \
            fs._subdirectory(runs, run_id, private=False) as run:
        raw_manifest = fs._read(run, "manifest.json", MAX_MANIFEST, private=False)
        manifest = fs._decode(raw_manifest, MAX_MANIFEST)
        if (type(manifest) is not dict or set(manifest) != {
                "schema_version", "status", "run_id", "started_at", "completed_at", "files",
                "inputs", "code", "source_provenance"}
                or type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1
                or manifest["status"] != "COMPLETE" or manifest["run_id"] != run_id
                or type(manifest["files"]) is not dict or not 3 <= len(manifest["files"]) <= 256
                or manifest["inputs"] != {} or type(manifest["code"]) is not dict
                or type(manifest["source_provenance"]) is not str):
            _fail("MANIFEST_INVALID")
        run_start, run_end = (_canonical_time(manifest[k]) for k in ("started_at", "completed_at"))
        protocol = fs._decode(_artifact(run, "protocol.json", manifest, MAX_PROTOCOL), MAX_PROTOCOL)
        result = fs._decode(_artifact(run, "result.json", manifest, MAX_RESULT), MAX_RESULT)
        if (type(result) is not dict or set(result) != {"version", "symbol", "day", "started_at",
                "completed_at", "report", "total_body_bytes", "runtime_activated", "captures"}
                or result["version"] != COLLECTOR_VERSION or result["symbol"] != "SOXL"
                or result["runtime_activated"] is not False):
            _fail("RESULT_INVALID")
        expected_protocol = dict(schema_version=1, mode="PUBLIC_TARGET_ACTION_OBSERVATION",
            day=result["day"], symbol="SOXL", actual_receipts=True, performance_evidence=False,
            broker_access=False, runtime_activated=False, original_evidence_directory="captures")
        if (type(protocol) is not dict or fs._json(protocol) != fs._json(expected_protocol)):
            _fail("PROTOCOL_INVALID")
        started, evaluated = (_canonical_time(result[k]) for k in ("started_at", "completed_at"))
        if not run_start <= started <= evaluated <= run_end or (evaluated - started).total_seconds() > 60:
            _fail("RUN_TIME_INVALID")
        if cutoff < evaluated or cutoff < run_end:
            _fail("NOT_YET_AVAILABLE")
        captures = result["captures"]
        if type(captures) is not list or not 3 <= len(captures) <= archive.MAX_CAPTURES:
            _fail("CAPTURES_INVALID")
        roles = []
        for item in captures:
            if type(item) is not dict or set(item) != {"source", "page", "body", "receipt"}:
                _fail("CAPTURES_INVALID")
            source_name, page = item["source"], item["page"]
            if (type(source_name) is not str or source_name not in {"nyse", "nyse_recheck", "yahoo", "issuer"}
                    or source_name in {"nyse", "nyse_recheck"} and type(page) is not int
                    or source_name in {"yahoo", "issuer"} and page is not None):
                _fail("ROLE_INVALID")
            roles.append((source_name, page))
        count = sum(source_name == "nyse" for source_name, _ in roles)
        expected = [("nyse", i) for i in range(1, count + 1)]
        if count > 1:
            expected.append(("nyse_recheck", 1))
        expected.extend([("yahoo", None), ("issuer", None)])
        if not 1 <= count <= actions.MAX_PAGES or roles != expected:
            _fail("ROLE_INVALID")
        inputs, total, previous = dict(nyse_pages=[], nyse_recheck=None), 0, started
        with fs._subdirectory(run, "captures", private=False) as directory:
            for number, item in enumerate(captures, 1):
                source_name, page = item["source"], item["page"]
                prefix = f"{number:03d}-{source_name}-{page or 0}"
                if item["body"] != f"captures/{prefix}.body" or item["receipt"] != f"captures/{prefix}.receipt.json":
                    _fail("CAPTURE_PATH_INVALID")
                raw = _artifact(directory, prefix + ".body", manifest, archive.MAX_RAW, record_name=item["body"])
                total += len(raw)
                if total > archive.MAX_TOTAL_RAW:
                    _fail("TOTAL_SIZE_INVALID")
                receipt_raw = _artifact(directory, prefix + ".receipt.json", manifest, fs.MAX_RECEIPT,
                                        record_name=item["receipt"])
                receipt = fs._decode(receipt_raw, fs.MAX_RECEIPT)
                if type(receipt) is not dict or set(receipt) != actions.RECEIPT_KEYS:
                    _fail("RECEIPT_INVALID")
                received = _canonical_time(receipt["received_at"])
                if not previous <= received <= evaluated:
                    _fail("CAPTURE_TIME_INVALID")
                previous = received
                pair = (raw, receipt)
                if source_name == "nyse":
                    inputs["nyse_pages"].append(pair)
                else:
                    inputs[source_name if source_name == "nyse_recheck" else source_name + "_capture"] = pair
        if type(result["total_body_bytes"]) is not int or result["total_body_bytes"] != total:
            _fail("TOTAL_SIZE_INVALID")
        inputs.update(day=result["day"], as_of=evaluated)
        derived = actions.derive_target_actions(**inputs)
        if fs._json(derived) != fs._json(result["report"]):
            _fail("DERIVATION_MISMATCH")
        origin = dict(source_run_id=run_id, source_manifest_sha256=fs._hash(raw_manifest),
                      source_completed_at=manifest["completed_at"])
    # All pinned source directory identity checks have completed before publishing.
    return inputs, origin


def archive_run(source, run_id, output, *, as_of=None):
    """Verify the exact chosen run and publish at its original evaluation cutoff."""
    cutoff = fs._time(as_of) if as_of is not None else datetime.now(timezone.utc)
    inputs, origin = _read_inputs(source, run_id, cutoff)
    saved = archive.publish_actions(output, **inputs)
    current = saved.evaluate(as_of=cutoff)
    historical = saved.report()
    return dict(**origin, archive_id=saved.archive_id, day=historical["day"],
                evaluated_at=historical["as_of"], checked_as_of=cutoff.isoformat(),
                historical_usable_for_paper_context=historical["usable_for_paper_context"],
                current_usable_for_paper_context=current["usable_for_paper_context"],
                valid_until=current["valid_until"], reasons=current["reasons"], runtime_activated=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--as-of", help="Aware cutoff; defaults to actual current UTC, never changes source receipts")
    args = parser.parse_args()
    print(json.dumps(archive_run(args.source, args.run_id, args.output, as_of=args.as_of), sort_keys=True))


if __name__ == "__main__":
    main()
