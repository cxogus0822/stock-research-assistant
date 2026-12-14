"""Publish only a verified completed local study, with no trading controls."""
import json
from pathlib import Path

from backend.app.research_runs import atomic_bytes, latest_report


def main():
    report = latest_report(Path("data/rebound-lab"))
    audit_root = Path("data/rebound-lab/entry-audit")
    if (audit_root / "latest.json").exists():
        audit = latest_report(audit_root)
        if audit["parent_run"] != report["run_id"]:
            raise ValueError("ENTRY_AUDIT_PARENT_MISMATCH")
        report["zero_entry_audit"] = audit["zero_entry_audit"]
    payload = json.dumps(report, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    template = Path("scripts/rebound_page.html").read_text(encoding="utf-8")
    page = template.replace("__REPORT_JSON__", payload).encode("utf-8")
    atomic_bytes(Path("frontend/public/research/rebound-lab.html"), page)
    print("Rendered verified rebound lab " + report["run_id"])


if __name__ == "__main__":
    main()
