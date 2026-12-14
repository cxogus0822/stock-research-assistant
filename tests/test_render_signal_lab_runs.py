import json

import pytest

from backend.app.research_runs import ResearchRun, ResearchRunError
from scripts import render_signal_lab as page


def report(marker):
    return {"marker": marker, "matrix": {"minute_check": [
        {"pattern": p, "profile": "raw", "horizon": h, "n": 0, "mean_net_pct": None}
        for p in ("breakout", "pullback") for h in (5, 15, 30)
    ]}, "protocol": {}, "selection": {"selected": None}, "account": {}}


def completed(folder, tmp_path):
    code = tmp_path / "code.py"
    code.write_text("# fixture", encoding="utf-8")
    run = ResearchRun(folder, inputs={"source.json": b"{}"}, code_files={"code.py": code})
    run.write_json("protocol.json", {})
    run.write_json("selection-lock.json", {"selected": None})
    run.write_json("result.json", report("archived"))
    run.write_json("events-minute_check.json", [{"marker": "archived"}])
    run.write_json("coverage.json", {"minute_check": {"days": ["2026-08-24"], "rows": 390}})
    run.commit()
    return run


def legacy(folder):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "result.json").write_text(json.dumps(report("legacy")), encoding="utf-8")
    (folder / "events-minute_check.json").write_text('[{"marker":"legacy"}]', encoding="utf-8")


def test_archive_report_and_events_never_mix_with_legacy(tmp_path):
    folder = tmp_path / "data"
    legacy(folder)
    run = completed(folder, tmp_path)
    result, events, source = page.load_study(folder)
    assert result["marker"] == "archived"
    assert events["minute_check"][0]["marker"] == "archived"
    assert source["run_id"] == run.run_id and source["kind"] == "verified_archive"
    assert source["coverage"]["minute_check"]["days"] == ["2026-08-24"]


def test_invalid_archive_never_falls_back_to_old_success(tmp_path):
    folder = tmp_path / "data"
    legacy(folder)
    run = completed(folder, tmp_path)
    (run.path / "events-minute_check.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ResearchRunError):
        page.load_study(folder)


def test_no_pointer_reads_explicitly_labeled_legacy(tmp_path):
    legacy(tmp_path)
    result, events, source = page.load_study(tmp_path)
    assert result["marker"] == events["minute_check"][0]["marker"] == "legacy"
    assert source["kind"] == "legacy" and source["run_id"] is None


def test_render_preserves_baseline_and_handles_empty_samples(tmp_path, monkeypatch):
    project = tmp_path / "project"
    folder = project / "data/signal-lab"
    legacy(folder)
    completed(folder, tmp_path)
    (project / "scripts").mkdir()
    (project / "scripts/signal_lab_page.html").write_text("__SIGNAL_LAB_DATA__", encoding="utf-8")
    originals = [tmp_path / "signal-lab-report.md", tmp_path / "signal-lab.html",
                 project / "docs/signal-lab-ko.md", project / "frontend/public/research/signal-lab.html",
                 project / "frontend/dist/research/signal-lab.html"]
    for path in originals:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"baseline unchanged")
    monkeypatch.chdir(project)
    page.main()
    assert all(p.read_bytes() == b"baseline unchanged" for p in originals)
    assert "표본 없음" in (tmp_path / "signal-lab-report-latest.md").read_text(encoding="utf-8")
    payload = json.loads((tmp_path / "signal-lab-latest.html").read_bytes())
    assert payload["source"]["kind"] == "verified_archive"
    assert payload["report"]["marker"] == "archived"


def test_candidate_selection_is_not_mislabeled_as_cash():
    row = report("test")
    row["selection"]["selected"] = {"pattern": "pullback", "profile": "full"}
    assert "눌림목" in page.selection_text(row)
    assert "현금" not in page.selection_text(row)
