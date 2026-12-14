"""Signal-lab preservation uses tiny synthetic studies; no market/API calls."""

import json
from types import SimpleNamespace

import pytest

import scripts.analyze_signals as study
from backend.app.domain import Bar
from backend.app.research_runs import ResearchRunError, latest_report, latest_run


@pytest.fixture
def tiny_study(tmp_path, monkeypatch):
    work = tmp_path / "project"
    inputs = work / "data/cash-first"
    folder = work / "data/signal-lab"
    inputs.mkdir(parents=True)
    folder.mkdir()
    minute = work / "data/asset-comparison/combined.csv"
    minute.parent.mkdir()
    minute.write_bytes(b"original minute bytes\r\n")
    raw_inputs = {"combined.csv": minute.read_bytes()}
    for symbol in study.SYMBOLS:
        for interval in ("5m", "1d"):
            name = f"{symbol}-{interval}.json"
            raw = ('{ "marker": "original", "symbol": "%s" }\r\n' % symbol).encode()
            (inputs / name).write_bytes(raw)
            raw_inputs[name] = raw
    legacy = {name: ('{"legacy":"%s"}' % name).encode() for name in
              ("protocol.json", "selection-lock.json", "result.json", "events-train.json", "account-validation.json")}
    for name, raw in legacy.items():
        (folder / name).write_bytes(raw)
    external = {}
    for name in ("signal-lab-results.json", "signal-lab-events.csv", "signal-lab.html", "signal-lab-report.md"):
        path = work.parent / name
        path.write_bytes(b"legacy unchanged\r\n")
        external[path] = path.read_bytes()
    docs = work / "docs"
    docs.mkdir()
    (docs / "signal-lab-ko.md").write_bytes(b"legacy doc")
    external[docs / "signal-lab-ko.md"] = b"legacy doc"
    code = work / "fixture.py"
    code.write_bytes(b"# stable code fixture\r\n")
    monkeypatch.chdir(work)
    monkeypatch.setattr(study, "SOURCE_FILES", {"fixture.py": code}, raising=False)
    bars = [Bar("SOXL", "2026-08-03T14:00:00+00:00", 100, 100, 100, 100, 100)]
    exact = [Bar("SOXL", "2026-08-24T14:00:00+00:00", 100, 100, 100, 100, 100)]
    consumed = {"json": [], "daily": [], "csv": []}
    monkeypatch.setattr(study, "read_yahoo", lambda obj, symbol: consumed["json"].append(obj) or bars)
    monkeypatch.setattr(study, "daily_from_yahoo", lambda obj: consumed["daily"].append(obj) or [])
    monkeypatch.setattr(study, "load_csv", lambda raw, source: consumed["csv"].append(raw) or exact)
    train, valid = [{"day": "2026-08-03"}], [{"day": "2026-08-24"}]

    def prepare(rows, interval, daily, return_state=False, **kwargs):
        if return_state:
            return [], {"seed": "training only"}
        return train + valid if interval == 5 else valid

    monkeypatch.setattr(study, "prepare", prepare)
    monkeypatch.setattr(study, "labels", lambda rows, config, events=None: ([], 0))
    monkeypatch.setattr(study, "select", lambda *args: {"action": "CASH", "selected": None})
    monkeypatch.setattr(study, "simulate", lambda *args, **kwargs: {
        "net_pnl": 0, "fills": [], "trades": [], "curve": [], "decisions": []})
    return SimpleNamespace(work=work, folder=folder, inputs=inputs, minute=minute, code=code,
                           legacy=legacy, external=external, raw_inputs=raw_inputs, consumed=consumed,
                           result_export=work.parent / "signal-lab-results-latest.json",
                           csv_export=work.parent / "signal-lab-events-latest.csv")


def files(path):
    return {p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def preserved_legacy(study_fixture):
    assert all((study_fixture.folder / name).read_bytes() == raw for name, raw in study_fixture.legacy.items())
    assert all(path.read_bytes() == raw for path, raw in study_fixture.external.items())


def test_failure_after_protocol_never_overwrites_legacy_baseline(tiny_study, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic prepare failure")

    monkeypatch.setattr(study, "prepare", fail)
    with pytest.raises(RuntimeError, match="synthetic prepare"):
        study.main()
    preserved_legacy(tiny_study)
    assert not (tiny_study.folder / "latest.json").exists()
    incomplete = list((tiny_study.folder / "runs").iterdir())
    assert len(incomplete) == 1 and (incomplete[0] / "protocol.json").exists()
    assert not (incomplete[0] / "manifest.json").exists()


def test_two_runs_preserve_inputs_code_results_csv_and_all_legacy_bytes(tiny_study):
    study.main()
    first, manifest = latest_run(tiny_study.folder)
    original = files(first)
    study.main()
    second, _ = latest_run(tiny_study.folder)
    assert first != second and files(first) == original
    preserved_legacy(tiny_study)
    assert set(manifest["inputs"]) == set(tiny_study.raw_inputs)
    for name, raw in tiny_study.raw_inputs.items():
        assert (first / "inputs" / name).read_bytes() == raw
    assert (first / "code/fixture.py").read_bytes() == tiny_study.code.read_bytes()
    assert json.loads(tiny_study.result_export.read_bytes()) == latest_report(tiny_study.folder)
    assert tiny_study.csv_export.read_bytes() == (second / "events.csv").read_bytes()
    assert tiny_study.csv_export.read_bytes().startswith(b"\xef\xbb\xbfperiod,")
    assert len(latest_report(tiny_study.folder)["protocol"]["hashes"]) == 7


@pytest.mark.parametrize("stage", ["train", "validation", "account", "csv"])
def test_failed_computation_preserves_previous_latest_and_both_exports(tiny_study, monkeypatch, stage):
    study.main()
    pointer = (tiny_study.folder / "latest.json").read_bytes()
    exports = (tiny_study.result_export.read_bytes(), tiny_study.csv_export.read_bytes())
    original = study.labels
    calls = 0

    def labels(*args, **kwargs):
        nonlocal calls
        calls += 1
        if (stage == "train" and calls == 1) or (stage == "validation" and calls == 3):
            raise RuntimeError("synthetic calculation failure")
        return original(*args, **kwargs)

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic calculation failure")

    monkeypatch.setattr(study, "labels", labels)
    if stage in {"account", "csv"}:
        monkeypatch.setattr(study, "simulate" if stage == "account" else "event_csv_bytes", fail)
    with pytest.raises(RuntimeError, match="synthetic calculation"):
        study.main()
    assert (tiny_study.folder / "latest.json").read_bytes() == pointer
    assert (tiny_study.result_export.read_bytes(), tiny_study.csv_export.read_bytes()) == exports
    preserved_legacy(tiny_study)
    incomplete = [p for p in (tiny_study.folder / "runs").iterdir() if not (p / "manifest.json").exists()]
    assert len(incomplete) == 1
    assert (incomplete[0] / "selection-lock.json").exists() == (stage != "train")


def test_all_seven_captured_blobs_are_consumed_even_if_original_files_change(tiny_study, monkeypatch):
    original = study.read_yahoo

    def mutate(obj, symbol):
        for path in tiny_study.inputs.glob("*.json"):
            path.write_bytes(b'{"marker":"changed after capture"}')
        tiny_study.minute.write_bytes(b"changed minute source")
        return original(obj, symbol)

    monkeypatch.setattr(study, "read_yahoo", mutate)
    study.main()
    path, _ = latest_run(tiny_study.folder)
    assert all(obj["marker"] == "original" for obj in tiny_study.consumed["json"] + tiny_study.consumed["daily"])
    assert tiny_study.consumed["csv"] == [tiny_study.raw_inputs["combined.csv"].decode()]
    for name, raw in tiny_study.raw_inputs.items():
        assert (path / "inputs" / name).read_bytes() == raw


def test_effective_protocol_precedes_features_and_lock_precedes_validation(tiny_study, monkeypatch):
    original_prepare, original_labels = study.prepare, study.labels
    calls = 0

    def prepare(*args, **kwargs):
        path = next((tiny_study.folder / "runs").iterdir())
        assert (path / "protocol.json").exists()
        return original_prepare(*args, **kwargs)

    def labels(*args, **kwargs):
        nonlocal calls
        calls += 1
        path = next((tiny_study.folder / "runs").iterdir())
        assert (path / "selection-lock.json").exists() == (calls >= 3)
        return original_labels(*args, **kwargs)

    monkeypatch.setattr(study, "prepare", prepare)
    monkeypatch.setattr(study, "labels", labels)
    study.main()
    assert calls == 4
    result = latest_report(tiny_study.folder)
    assert result["selection"] == {"action": "CASH", "selected": None}
    assert result["promoted_to_engine"] is False
    assert result["protocol"]["train"] == ["2026-08-03", "2026-08-21"]
    assert result["protocol"]["validation"] == ["2026-08-24", "2026-09-21"]
    path, _ = latest_run(tiny_study.folder)
    assert json.loads((path / "coverage.json").read_bytes())["validation"] == {"days": ["2026-08-24"], "rows": 1}


@pytest.mark.parametrize("failure", ["source", "artifact"])
def test_changed_source_or_archived_protocol_cannot_publish(tiny_study, monkeypatch, failure):
    study.main()
    pointer = (tiny_study.folder / "latest.json").read_bytes()
    exports = (tiny_study.result_export.read_bytes(), tiny_study.csv_export.read_bytes())
    original = study.select

    def mutate(*args, **kwargs):
        if failure == "source":
            tiny_study.code.write_bytes(b"# source changed during computation")
        else:
            latest = max((tiny_study.folder / "runs").iterdir(), key=lambda path: path.name)
            (latest / "protocol.json").write_bytes(b'{"tampered":true}')
        return original(*args, **kwargs)

    monkeypatch.setattr(study, "select", mutate)
    with pytest.raises(ResearchRunError, match="SOURCE_CODE_CHANGED_DURING_RUN" if failure == "source" else "RUN_ARTIFACT_CHANGED"):
        study.main()
    assert (tiny_study.folder / "latest.json").read_bytes() == pointer
    assert (tiny_study.result_export.read_bytes(), tiny_study.csv_export.read_bytes()) == exports


def test_missing_source_does_not_start_a_run_or_change_latest(tiny_study):
    study.main()
    pointer = (tiny_study.folder / "latest.json").read_bytes()
    existing = set((tiny_study.folder / "runs").iterdir())
    tiny_study.minute.rename(tiny_study.minute.with_suffix(".missing"))
    with pytest.raises(FileNotFoundError):
        study.main()
    assert set((tiny_study.folder / "runs").iterdir()) == existing
    assert (tiny_study.folder / "latest.json").read_bytes() == pointer


@pytest.mark.parametrize("day", ["2026-08-21", "2026-09-22"])
def test_minute_rows_outside_fixed_validation_window_fail_before_features(tiny_study, monkeypatch, day):
    bar = Bar("SOXL", day + "T14:00:00+00:00", 100, 100, 100, 100, 100)
    monkeypatch.setattr(study, "load_csv", lambda *args: [bar])
    monkeypatch.setattr(study, "prepare", lambda *args, **kwargs: pytest.fail("invalid minute window reached features"))
    with pytest.raises(ResearchRunError, match="^SIGNAL_MINUTE_WINDOW_INVALID$"):
        study.main()
    assert not (tiny_study.folder / "latest.json").exists()
    preserved_legacy(tiny_study)


@pytest.mark.parametrize("failed_copy", [1, 2])
def test_export_failure_keeps_canonical_completed_run_and_untouched_failed_copy(tiny_study, monkeypatch, failed_copy):
    study.main()
    first, _ = latest_run(tiny_study.folder)
    previous = (tiny_study.result_export.read_bytes(), tiny_study.csv_export.read_bytes())
    original_atomic = study.atomic_bytes
    calls = 0

    def export(path, raw):
        nonlocal calls
        calls += 1
        if calls == failed_copy:
            raise OSError("synthetic presentation export failure")
        original_atomic(path, raw)

    monkeypatch.setattr(study, "atomic_bytes", export)
    with pytest.raises(OSError, match="synthetic presentation"):
        study.main()
    second, _ = latest_run(tiny_study.folder)
    assert second != first and (second / "manifest.json").exists()
    actual = (tiny_study.result_export.read_bytes(), tiny_study.csv_export.read_bytes())
    assert actual[failed_copy - 1] == previous[failed_copy - 1]
    if failed_copy == 1:
        assert actual == previous
    else:
        assert json.loads(actual[0]) == latest_report(tiny_study.folder)
    preserved_legacy(tiny_study)


def test_csv_keeps_event_horizon_order_bom_and_crlf():
    event = {"time": "2026-08-03T14:00:00+00:00", "pattern": "breakout",
             "flags": dict.fromkeys(study.FILTERS, True),
             "outcomes": {"5": {"net_pct": 1, "net_usd": 1, "first_barrier": "target_first"},
                          "15": {"net_pct": -1, "net_usd": -1, "first_barrier": "stop_first"}}}
    raw = study.event_csv_bytes({"train": [event], "validation": [], "minute_check": []})
    assert raw.startswith(b"\xef\xbb\xbf") and raw.count(b"\r\n") == 3
    lines = raw.decode("utf-8-sig").splitlines()
    assert ",breakout,5,1,1," in lines[1] and ",breakout,15,-1,-1," in lines[2]
