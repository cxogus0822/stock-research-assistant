"""Cash-first command preservation tests use tiny mocked studies, no network."""

import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

import scripts.compare_cash_first as study
from backend.app.domain import Bar
from backend.app.research_runs import ResearchRunError, latest_report, latest_run


def weekdays(start, end):
    current, finish = date.fromisoformat(start), date.fromisoformat(end)
    rows = []
    while current <= finish:
        if current.weekday() < 5 and current.isoformat() != "2026-09-07":
            rows.append({"day": current.isoformat()})
        current += timedelta(days=1)
    return rows


@pytest.fixture
def tiny_study(tmp_path, monkeypatch):
    work = tmp_path / "project"
    folder = work / "data" / "cash-first"
    folder.mkdir(parents=True)
    minute_path = work / "data" / "asset-comparison" / "combined.csv"
    minute_path.parent.mkdir()
    minute_path.write_bytes(b"original minute bytes\r\n")
    raw_inputs = {}
    for symbol in study.SYMBOLS:
        for interval in ("5m", "1d"):
            raw = (
                '{ "symbol": "%s", "marker": "original", "interval": "%s" }\r\n' % (symbol, interval)
            ).encode()
            (folder / f"{symbol}-{interval}.json").write_bytes(raw)
            raw_inputs[f"{symbol}-{interval}.json"] = raw
    raw_inputs["combined.csv"] = minute_path.read_bytes()
    legacy = {
        "protocol.json": b'{"legacy":"protocol"}',
        "selection-lock.json": b'{"legacy":"selection"}',
        "result.json": b'{"legacy":"result"}',
    }
    for name, raw in legacy.items():
        (folder / name).write_bytes(raw)
    legacy_export = work.parent / "cash-first-results.json"
    legacy_export.write_bytes(b'{"legacy":"export"}')
    code = work / "fixture-code.py"
    code.write_bytes(b"# stable fixture code\r\n")
    monkeypatch.chdir(work)
    monkeypatch.setattr(study, "SOURCE_FILES", {"fixture-code.py": code}, raising=False)
    train = weekdays("2026-08-03", "2026-08-21")
    validation = weekdays("2026-08-24", "2026-09-21")
    assert len(train) == 15 and len(validation) == 20
    fixture_bar = Bar("SOXL", "2026-08-03T14:00:00+00:00", 100, 100, 100, 100, 1)
    consumed = {"json": [], "csv": []}
    monkeypatch.setattr(
        study, "read_yahoo", lambda obj, symbol: consumed["json"].append(obj.copy()) or [fixture_bar]
    )
    monkeypatch.setattr(study, "daily_from_yahoo", lambda obj: [("2026-08-03", 100)])
    monkeypatch.setattr(study, "load_csv", lambda raw, source: consumed["csv"].append(raw) or [fixture_bar])

    def prepare(rows, interval, daily, return_state=False, **kwargs):
        if return_state:
            return [], {"fixture": True}
        return list(train + validation) if interval == 5 else list(validation)

    monkeypatch.setattr(study, "prepare", prepare)
    monkeypatch.setattr(
        study,
        "simulate",
        lambda rows, config, candidate=None, hold=False: {
            "net_pnl": 1,
            "case": "hold" if hold else "cash" if candidate is None else candidate.id,
            "fills": [],
            "trades": [],
            "curve": [],
            "decisions": [],
        },
    )
    monkeypatch.setattr(study, "select", lambda train, stressed: "cash")
    monkeypatch.setattr(study, "rejection", lambda normal, stressed: ["fixture rejection"])
    return SimpleNamespace(
        folder=folder,
        work=work,
        legacy=legacy,
        legacy_export=legacy_export,
        code=code,
        raw_inputs=raw_inputs,
        minute_path=minute_path,
        consumed=consumed,
        export=work.parent / "cash-first-results-latest.json",
    )


def files(path):
    return {p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def test_failure_after_protocol_never_overwrites_legacy_baseline(tiny_study, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic preparation failure")

    monkeypatch.setattr(study, "prepare", fail)
    with pytest.raises(RuntimeError, match="synthetic"):
        study.main()
    assert all((tiny_study.folder / name).read_bytes() == raw for name, raw in tiny_study.legacy.items())
    assert tiny_study.legacy_export.read_bytes() == b'{"legacy":"export"}'
    assert not (tiny_study.folder / "latest.json").exists()
    incomplete = list((tiny_study.folder / "runs").iterdir())
    assert len(incomplete) == 1 and (incomplete[0] / "protocol.json").exists()
    assert not (incomplete[0] / "manifest.json").exists()


def test_two_runs_preserve_all_first_run_bytes_and_publish_verified_latest(tiny_study):
    study.main()
    first, manifest = latest_run(tiny_study.folder)
    preserved = files(first)
    study.main()
    second, _ = latest_run(tiny_study.folder)
    assert first != second and files(first) == preserved
    assert all((tiny_study.folder / name).read_bytes() == raw for name, raw in tiny_study.legacy.items())
    assert tiny_study.legacy_export.read_bytes() == b'{"legacy":"export"}'
    assert json.loads(tiny_study.export.read_bytes()) == latest_report(tiny_study.folder)
    assert set(manifest["inputs"]) == set(tiny_study.raw_inputs)
    for name, raw in tiny_study.raw_inputs.items():
        assert (first / "inputs" / name).read_bytes() == raw
    assert (first / "code" / "fixture-code.py").read_bytes() == tiny_study.code.read_bytes()


@pytest.mark.parametrize("failure_stage", ["train", "validation"])
def test_failed_computation_preserves_latest_success_and_export(tiny_study, monkeypatch, failure_stage):
    study.main()
    pointer = (tiny_study.folder / "latest.json").read_bytes()
    exported = tiny_study.export.read_bytes()
    original = study.simulate

    def simulate(rows, *args, **kwargs):
        if (rows[0]["day"] == "2026-08-03") == (failure_stage == "train"):
            raise RuntimeError("synthetic simulation failure")
        return original(rows, *args, **kwargs)

    monkeypatch.setattr(study, "simulate", simulate)
    with pytest.raises(RuntimeError, match="synthetic"):
        study.main()
    assert (tiny_study.folder / "latest.json").read_bytes() == pointer
    assert tiny_study.export.read_bytes() == exported
    failed = [p for p in (tiny_study.folder / "runs").iterdir() if not (p / "manifest.json").exists()]
    assert len(failed) == 1
    assert (failed[0] / "selection-lock.json").exists() == (failure_stage == "validation")


def test_source_change_during_run_cannot_publish(tiny_study, monkeypatch):
    study.main()
    pointer = (tiny_study.folder / "latest.json").read_bytes()
    exported = tiny_study.export.read_bytes()
    original = study.simulate

    def simulate(*args, **kwargs):
        tiny_study.code.write_bytes(b"# edited during study")
        return original(*args, **kwargs)

    monkeypatch.setattr(study, "simulate", simulate)
    with pytest.raises(ResearchRunError, match="SOURCE_CODE_CHANGED_DURING_RUN"):
        study.main()
    assert (tiny_study.folder / "latest.json").read_bytes() == pointer
    assert tiny_study.export.read_bytes() == exported


def test_captured_input_bytes_are_consumed_even_if_original_files_change(tiny_study, monkeypatch):
    original = study.read_yahoo

    def read_yahoo(obj, symbol):
        (tiny_study.folder / "QQQ-5m.json").write_bytes(b'{"marker":"changed"}')
        tiny_study.minute_path.write_bytes(b"changed CSV after capture")
        return original(obj, symbol)

    monkeypatch.setattr(study, "read_yahoo", read_yahoo)
    study.main()
    path, manifest = latest_run(tiny_study.folder)
    assert all(obj["marker"] == "original" for obj in tiny_study.consumed["json"])
    assert tiny_study.consumed["csv"] == [tiny_study.raw_inputs["combined.csv"].decode()]
    assert (path / "inputs" / "combined.csv").read_bytes() == tiny_study.raw_inputs["combined.csv"]
    assert (path / "inputs" / "QQQ-5m.json").read_bytes() == tiny_study.raw_inputs["QQQ-5m.json"]


def test_protocol_precedes_training_and_selection_precedes_validation(tiny_study, monkeypatch):
    original = study.simulate
    seen = {"train": 0, "validation": 0}

    def simulate(rows, *args, **kwargs):
        run = next((tiny_study.folder / "runs").iterdir())
        assert (run / "protocol.json").exists()
        if rows[0]["day"] == "2026-08-03":
            seen["train"] += 1
        else:
            assert (run / "selection-lock.json").exists()
            seen["validation"] += 1
        return original(rows, *args, **kwargs)

    monkeypatch.setattr(study, "simulate", simulate)
    study.main()
    assert all(seen.values())
    result = latest_report(tiny_study.folder)
    assert result["selection"]["selected"] == "cash"
    assert result["selected_validation"] == result["benchmarks"]["validation"]["cash"]
    assert result["promoted_to_engine"] is False


def test_missing_input_cannot_start_a_partial_run_or_replace_success(tiny_study):
    study.main()
    pointer = (tiny_study.folder / "latest.json").read_bytes()
    existing_runs = set((tiny_study.folder / "runs").iterdir())
    tiny_study.minute_path.rename(tiny_study.minute_path.with_suffix(".unavailable"))
    with pytest.raises(FileNotFoundError):
        study.main()
    assert (tiny_study.folder / "latest.json").read_bytes() == pointer
    assert set((tiny_study.folder / "runs").iterdir()) == existing_runs


def test_changed_archived_protocol_cannot_replace_success(tiny_study, monkeypatch):
    study.main()
    pointer = (tiny_study.folder / "latest.json").read_bytes()
    exported = tiny_study.export.read_bytes()
    original = study.select

    def select(*args, **kwargs):
        current = max((tiny_study.folder / "runs").iterdir(), key=lambda path: path.name)
        (current / "protocol.json").write_bytes(b'{"changed":true}')
        return original(*args, **kwargs)

    monkeypatch.setattr(study, "select", select)
    with pytest.raises(ResearchRunError, match="RUN_ARTIFACT_CHANGED"):
        study.main()
    assert (tiny_study.folder / "latest.json").read_bytes() == pointer
    assert tiny_study.export.read_bytes() == exported


def test_export_failure_keeps_previous_copy_but_completed_run_remains_readable(tiny_study, monkeypatch):
    study.main()
    previous_run, _ = latest_run(tiny_study.folder)
    exported = tiny_study.export.read_bytes()

    def fail_export(*args, **kwargs):
        raise OSError("synthetic presentation export failure")

    monkeypatch.setattr(study, "atomic_bytes", fail_export)
    with pytest.raises(OSError, match="synthetic presentation"):
        study.main()
    completed_run, _ = latest_run(tiny_study.folder)
    assert completed_run != previous_run
    assert (completed_run / "manifest.json").exists()
    assert tiny_study.export.read_bytes() == exported
    assert tiny_study.legacy_export.read_bytes() == b'{"legacy":"export"}'
