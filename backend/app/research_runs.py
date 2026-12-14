"""Immutable offline study runs with exact-byte inputs and atomic completed-run pointers.

A run records source-file snapshots and checks that those files did not change
while it ran. This is local reproducibility evidence, not tamper-proof storage
or proof of which interpreter bytecode executed. Failed/incomplete runs remain
inspectable, and can never replace the last completed run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4


class ResearchRunError(ValueError):
    pass


def json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode(
        "utf-8"
    )


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _relative(name: str) -> str:
    path = PurePosixPath(name)
    if (
        not name
        or "\\" in name
        or ":" in name
        or path.is_absolute()
        or any(part in ("", ".", "..") for part in name.split("/"))
    ):
        raise ResearchRunError("INVALID_RUN_PATH")
    return str(path)


def _within(root: Path, relative: str) -> Path:
    path = root / _relative(relative)
    if not path.resolve().is_relative_to(root.resolve()):
        raise ResearchRunError("RUN_PATH_OUTSIDE_ROOT")
    return path


def atomic_bytes(path: Path, raw: bytes) -> None:
    """Replace a mutable pointer or presentation export, never an archived artifact."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".research-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class ResearchRun:
    def __init__(self, root: Path, *, inputs: dict[str, bytes], code_files: dict[str, Path], run_id=None):
        self.root = Path(root)
        self.started_at = _now()
        self.run_id = run_id or (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:12]
        )
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", self.run_id):
            raise ResearchRunError("INVALID_RUN_ID")
        self.path = self.root / "runs" / self.run_id
        self.path.mkdir(parents=True, exist_ok=False)
        self.files = {}
        self.inputs = {}
        self.code = {}
        self._source_paths = {}
        self.completed = False
        self.write_json(
            "run.json", {"schema_version": 1, "run_id": self.run_id, "started_at": self.started_at}
        )
        for name, raw in inputs.items():
            name = _relative(name)
            self.write_bytes("inputs/" + name, raw)
            self.inputs[name] = self.files["inputs/" + name].copy()
        for name, path in code_files.items():
            name = _relative(name)
            source = Path(path)
            raw = source.read_bytes()
            self.write_bytes("code/" + name, raw)
            self.code[name] = self.files["code/" + name].copy()
            self._source_paths[name] = source

    def write_bytes(self, name: str, raw: bytes) -> None:
        if self.completed:
            raise ResearchRunError("RUN_ALREADY_COMPLETED")
        if not isinstance(raw, bytes):
            raise TypeError("Run artifacts must be bytes")
        name = _relative(name)
        if name == "manifest.json":
            raise ResearchRunError("RESERVED_RUN_PATH")
        path = _within(self.path, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        self.files[name] = {"path": name, "sha256": digest(raw), "bytes": len(raw)}

    def write_json(self, name: str, value) -> None:
        self.write_bytes(name, json_bytes(value))

    def commit(self) -> dict:
        if self.completed:
            raise ResearchRunError("RUN_ALREADY_COMPLETED")
        if not {"protocol.json", "selection-lock.json", "result.json"}.issubset(self.files):
            raise ResearchRunError("REQUIRED_RUN_ARTIFACT_MISSING")
        for name, record in self.files.items():
            raw = _within(self.path, name).read_bytes()
            if digest(raw) != record["sha256"] or len(raw) != record["bytes"]:
                raise ResearchRunError("RUN_ARTIFACT_CHANGED")
        for name, source in self._source_paths.items():
            if digest(source.read_bytes()) != self.code[name]["sha256"]:
                raise ResearchRunError("SOURCE_CODE_CHANGED_DURING_RUN")
        manifest = {
            "schema_version": 1,
            "status": "COMPLETE",
            "run_id": self.run_id,
            "started_at": self.started_at,
            "completed_at": _now(),
            "files": self.files,
            "inputs": self.inputs,
            "code": self.code,
            "source_provenance": "Exact source-file snapshots, unchanged from capture through commit; not interpreter attestation.",
        }
        raw = json_bytes(manifest)
        with (self.path / "manifest.json").open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        self.completed = True
        pointer = {
            "schema_version": 1,
            "run_id": self.run_id,
            "run": "runs/" + self.run_id,
            "manifest_sha256": digest(raw),
            "completed_at": manifest["completed_at"],
        }
        atomic_bytes(self.root / "latest.json", json_bytes(pointer))
        return pointer


def latest_run(root: Path) -> tuple[Path, dict] | None:
    """Verify the selected completed run. Invalid new pointers never fall back silently."""
    root = Path(root)
    pointer_path = root / "latest.json"
    if not pointer_path.exists():
        return None
    try:
        pointer = json.loads(pointer_path.read_bytes())
        run_id = pointer["run_id"]
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", run_id):
            raise ResearchRunError("INVALID_LATEST_RUN")
        if pointer["run"] != "runs/" + run_id:
            raise ResearchRunError("INVALID_LATEST_RUN")
        path = _within(root, pointer["run"])
        raw = (path / "manifest.json").read_bytes()
        if digest(raw) != pointer["manifest_sha256"]:
            raise ResearchRunError("RUN_MANIFEST_CHANGED")
        manifest = json.loads(raw)
        if manifest["status"] != "COMPLETE" or manifest["run_id"] != run_id:
            raise ResearchRunError("RUN_NOT_COMPLETE")
        for name, record in manifest["files"].items():
            if record["path"] != name:
                raise ResearchRunError("INVALID_RUN_ARTIFACT_PATH")
            raw = _within(path, name).read_bytes()
            if digest(raw) != record["sha256"] or len(raw) != record["bytes"]:
                raise ResearchRunError("RUN_ARTIFACT_CHANGED")
        if not {"protocol.json", "selection-lock.json", "result.json"}.issubset(manifest["files"]):
            raise ResearchRunError("REQUIRED_RUN_ARTIFACT_MISSING")
        return path, manifest
    except (KeyError, TypeError, OSError, json.JSONDecodeError) as exc:
        raise ResearchRunError("INVALID_LATEST_RUN") from exc


def latest_report(root: Path) -> dict:
    completed = latest_run(root)
    path = completed[0] if completed else Path(root)
    return json.loads((path / "result.json").read_bytes())
