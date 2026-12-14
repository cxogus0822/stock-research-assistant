"""CLI persistence failures using temporary source snapshots and MockTransport only."""
import json
import os
from pathlib import Path

import pytest

from backend.app import research_runs as runs
from scripts import collect_noise_actions as cli
from tests.test_noise_actions_collection import setup
from tests.test_noise_target_actions import DAY


@pytest.fixture
def source(tmp_path, monkeypatch):
    directory = tmp_path / "source"
    directory.mkdir()
    path = directory / "fixture.py"
    path.write_bytes(b"# exact synthetic source snapshot\n")
    monkeypatch.setattr(cli, "ROOT", directory)
    monkeypatch.setattr(cli, "SOURCES", ("fixture.py",))
    return path


async def previous(root, monkeypatch):
    transport, _, _, _, _ = setup(monkeypatch)
    path, _ = await cli.collect_run(root, day=DAY, transport=transport)
    return path, (root / "latest.json").read_bytes()


def assert_original_selected(root, first, pointer):
    assert (root / "latest.json").read_bytes() == pointer
    assert runs.latest_run(root)[0] == first
    return next(path for path in (root / "runs").iterdir() if path != first)


async def test_source_snapshot_failure_happens_before_any_public_request(tmp_path, monkeypatch, source):
    root = tmp_path / "observations"
    first, pointer = await previous(root, monkeypatch)
    source.unlink()
    transport, requests, derived, _, _ = setup(monkeypatch)
    with pytest.raises(FileNotFoundError):
        await cli.collect_run(root, day=DAY, transport=transport)
    assert not requests and not derived
    failed = assert_original_selected(root, first, pointer)
    assert not (failed / "manifest.json").exists()
    assert not (failed / "captures").exists()


@pytest.mark.parametrize("target", ["protocol.json", "selection-lock.json"])
async def test_run_metadata_failure_also_prevents_http(tmp_path, monkeypatch, source, target):
    root = tmp_path / "observations"
    first, pointer = await previous(root, monkeypatch)
    real_write = runs.ResearchRun.write_bytes

    def fail(self, name, raw):
        if name == target:
            raise OSError("synthetic metadata failure")
        return real_write(self, name, raw)

    monkeypatch.setattr(runs.ResearchRun, "write_bytes", fail)
    transport, requests, derived, _, _ = setup(monkeypatch)
    with pytest.raises(OSError, match="metadata failure"):
        await cli.collect_run(root, day=DAY, transport=transport)
    assert not requests and not derived
    failed = assert_original_selected(root, first, pointer)
    assert not (failed / "manifest.json").exists()


@pytest.mark.parametrize("target", [".body", ".receipt.json", "result.json"])
async def test_persistence_failure_stops_collection_and_preserves_prior_completion(tmp_path, monkeypatch, source, target):
    root = tmp_path / "observations"
    first, pointer = await previous(root, monkeypatch)
    real_write = runs.ResearchRun.write_bytes

    def fail(self, name, raw):
        if name.endswith(target):
            raise OSError("synthetic artifact failure")
        return real_write(self, name, raw)

    monkeypatch.setattr(runs.ResearchRun, "write_bytes", fail)
    transport, requests, derived, expected, _ = setup(monkeypatch)
    with pytest.raises(OSError, match="artifact failure"):
        await cli.collect_run(root, day=DAY, transport=transport)
    assert len(requests) == (3 if target == "result.json" else 1)
    assert len(derived) == (1 if target == "result.json" else 0)
    assert transport.closed
    failed = assert_original_selected(root, first, pointer)
    assert not (failed / "manifest.json").exists()
    failure = json.loads((failed / "failure.json").read_bytes())
    assert failure["capture_count"] == (3 if target == "result.json" else 0)
    if target == ".receipt.json":
        body = next((failed / "captures").glob("*.body"))
        assert body.read_bytes() == expected[0][0]
        assert not list((failed / "captures").glob("*.receipt.json"))


async def test_failed_failure_log_cannot_resume_http_or_publish_success(tmp_path, monkeypatch, source):
    root = tmp_path / "observations"
    first, pointer = await previous(root, monkeypatch)
    real_write = runs.ResearchRun.write_bytes

    def fail(self, name, raw):
        if name.endswith(".receipt.json") or name == "failure.json":
            raise OSError("synthetic disk full")
        return real_write(self, name, raw)

    monkeypatch.setattr(runs.ResearchRun, "write_bytes", fail)
    transport, requests, derived, expected, _ = setup(monkeypatch)
    with pytest.raises(OSError, match="disk full"):
        await cli.collect_run(root, day=DAY, transport=transport)
    assert len(requests) == 1 and not derived and transport.closed
    failed = assert_original_selected(root, first, pointer)
    assert not (failed / "manifest.json").exists()
    assert next((failed / "captures").glob("*.body")).read_bytes() == expected[0][0]


async def test_source_drift_during_http_blocks_manifest_and_latest_publication(tmp_path, monkeypatch, source):
    root = tmp_path / "observations"
    first, pointer = await previous(root, monkeypatch)

    def changed_source(index, request, response, clock):
        if index == 1:
            source.write_bytes(b"# changed synthetic implementation\n")
        return response

    transport, requests, _, _, _ = setup(monkeypatch, alter=changed_source)
    with pytest.raises(runs.ResearchRunError, match="SOURCE_CODE_CHANGED_DURING_RUN"):
        await cli.collect_run(root, day=DAY, transport=transport)
    assert len(requests) == 3 and transport.closed
    failed = assert_original_selected(root, first, pointer)
    assert not (failed / "manifest.json").exists()
    assert len(list((failed / "captures").glob("*.body"))) == 3


@pytest.mark.parametrize("target", ["manifest", "pointer_temp"])
async def test_fsync_failure_cannot_publish_a_new_completed_pointer(tmp_path, monkeypatch, source, target):
    root = tmp_path / "observations"
    first, pointer = await previous(root, monkeypatch)
    real_fsync = runs.os.fsync
    failed_sync = []

    def fail(descriptor):
        name = Path(os.readlink(f"/proc/self/fd/{descriptor}")).name
        match = name == "manifest.json" if target == "manifest" else name.startswith(".research-")
        if match:
            failed_sync.append(name)
            raise OSError("synthetic fsync failure")
        return real_fsync(descriptor)

    monkeypatch.setattr(runs.os, "fsync", fail)
    transport, requests, _, _, _ = setup(monkeypatch)
    with pytest.raises(OSError, match="fsync failure"):
        await cli.collect_run(root, day=DAY, transport=transport)
    assert failed_sync and len(requests) == 3 and transport.closed
    failed = assert_original_selected(root, first, pointer)
    assert len(list((failed / "captures").glob("*.body"))) == 3
    assert not list(root.glob(".research-*"))


async def test_pointer_replace_failure_keeps_sealed_run_unselected_and_prior_pointer_intact(tmp_path, monkeypatch, source):
    root = tmp_path / "observations"
    first, pointer = await previous(root, monkeypatch)

    def fail_replace(*args, **kwargs):
        raise OSError("synthetic rename failure")

    monkeypatch.setattr(runs.os, "replace", fail_replace)
    transport, requests, _, _, _ = setup(monkeypatch)
    with pytest.raises(OSError, match="rename failure"):
        await cli.collect_run(root, day=DAY, transport=transport)
    assert len(requests) == 3 and transport.closed
    unselected = assert_original_selected(root, first, pointer)
    assert json.loads((unselected / "manifest.json").read_bytes())["status"] == "COMPLETE"
    assert not (unselected / "failure.json").exists()
    assert len(list((unselected / "captures").glob("*.body"))) == 3
    assert not list(root.glob(".research-*"))


async def test_public_observation_files_are_private_and_http_sees_original_umask(tmp_path, monkeypatch, source):
    seen = []

    def check_umask(index, request, response, clock):
        original = os.umask(0o002)
        os.umask(original)
        seen.append(original)
        return response

    previous_mask = os.umask(0o002)
    try:
        transport, _, _, _, _ = setup(monkeypatch, alter=check_umask)
        root = tmp_path / "observations"
        await cli.collect_run(root, day=DAY, transport=transport)
        assert seen == [0o002] * 3
        for path in [root, *root.rglob("*")]:
            assert path.stat().st_mode & 0o777 == (0o700 if path.is_dir() else 0o600)
        assert os.umask(0o002) == 0o002
    finally:
        os.umask(previous_mask)
