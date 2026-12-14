"""Private diagnostics and persistent retry limits for research, never orders."""

import asyncio
import hashlib
import re
import traceback
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.app.analysis_provider import SETTINGS

KST = ZoneInfo("Asia/Seoul")
CONTEXT = ContextVar("briefing_context", default={})


def now():
    return datetime.now(KST)


@contextmanager
def briefing_context(**values):
    token = CONTEXT.set({**CONTEXT.get(), **values})
    try:
        yield
    finally:
        CONTEXT.reset(token)


def read_state(path):
    from backend.app.discord_commands import read_json
    try:
        return read_json(path)
    except FileNotFoundError:
        return {}


def write_state(path, value):
    from backend.app.discord_commands import write_private_json
    write_private_json(path, value)


def error_details(exc):
    code = str(exc)
    if not re.fullmatch(r"[A-Z][A-Z_]{2,90}", code):
        code = "TIMEOUT" if isinstance(exc, TimeoutError) else "UNCLASSIFIED_ERROR"
    frames = traceback.extract_tb(exc.__traceback__)[-6:]
    return {"error_type": type(exc).__name__, "error_code": code,
            "blocking_error_code": getattr(exc, "blocking_error_code", None),
            "request_id": getattr(exc, "request_id", None),
            "trace": [{"file": Path(f.filename).name, "function": f.name, "line": f.lineno} for f in frames]}


def auth_revision():
    if SETTINGS.provider != "codex":
        return hashlib.sha256(SETTINGS.api_key.encode()).hexdigest() if SETTINGS.api_key else None
    # A fresh login may bypass an authentication cooldown; never read credentials.
    try:
        s = (Path.home() / ".codex/auth.json").stat()
        return f"{s.st_mtime_ns}:{s.st_size}"
    except OSError:
        return None


def retry_due(directory, at=None):
    state = read_state(directory / "retry-state.json")
    if (state.get("status") == "RETRY_WAIT" and state.get("analysis_profile", {
            "adapter_version": 1, "provider": "codex", "model": "gpt-6-sol",
            "effort": "high", "max_output_tokens": 12000}) != SETTINGS.profile):
        return True
    if ("AI_AUTH_REQUIRED" in (state.get("error_code"), state.get("blocking_error_code"))
            and auth_revision() != state.get("auth_revision")):
        return True
    return not state.get("next_attempt_at") or (at or now()) >= datetime.fromisoformat(state["next_attempt_at"])


def record_failure(directory, exc, *, at=None):
    at = at or now()
    previous = read_state(directory / "retry-state.json")
    details = error_details(exc)
    failures = previous.get("consecutive_failures", 0) + 1
    # Persist across both systemd restarts and timer ticks. Never tight-loop a login/quota failure.
    base = 1800 if details["error_code"] in ("AI_AUTH_REQUIRED", "AI_USAGE_LIMIT", "AI_RETRY_DEFERRED") else 300
    delay = min(21600, base * 2 ** min(failures - 1, 7))
    state = {"status": "RETRY_WAIT", "failed_at": at.isoformat(), **details,
             "analysis_profile": SETTINGS.profile,
             "consecutive_failures": failures, "auth_revision": auth_revision(),
             "next_attempt_at": (at + timedelta(seconds=delay)).isoformat()}
    write_state(directory / "retry-state.json", state)
    write_state(directory / "failure-history" / f"{at.strftime('%H%M%S%f')}-{uuid.uuid4().hex}.json", state)
    return state


def record_success(directory, *, at=None, source_pending=False):
    at = at or now()
    write_state(directory / "retry-state.json", {
        "status": "SOURCE_RETRY_WAIT" if source_pending else "READY",
        "consecutive_failures": 0, "finished_at": at.isoformat(),
        "next_attempt_at": (at + timedelta(hours=6)).isoformat() if source_pending else None,
    })


def record_validation(directory, batch, exc, attempt):
    at = now()
    write_state(directory / "validation-history" / f"{uuid.uuid4().hex}.json", {
        "at": at.isoformat(), "batch": batch, "attempt": attempt, **error_details(exc)})


class RequestRecord:
    def __init__(self, root, prompt, model, effort, timeout, stage="analysis"):
        context = CONTEXT.get()
        self.root = Path(context.get("root", root))
        at = now()
        self.id = uuid.uuid4().hex
        self.path = self.root / "data/briefings/ai-calls" / at.date().isoformat() / (self.id + ".json")
        self.data = {"request_id": self.id, "status": "RUNNING", "started_at": at.isoformat(),
                     "model": model, "effort": effort, "timeout_seconds": timeout, "stage": stage,
                     "prompt_chars": len(prompt), "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                     **{k: context[k] for k in ("market", "date", "stage", "batch") if k in context}}
        write_state(self.path, self.data)

    def finish(self, status, **details):
        at = now()
        self.data.update(status=status, finished_at=at.isoformat(),
                         elapsed_seconds=round((at - datetime.fromisoformat(self.data["started_at"])).total_seconds(), 3),
                         **details)
        self.data["request_id"] = self.id
        write_state(self.path, self.data)


async def gather_completed(tasks):
    """Keep successful sibling batches when one fails; cancellation still drains all children."""
    try:
        results = await asyncio.gather(*tasks, return_exceptions=True)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    errors = [value for value in results if isinstance(value, BaseException)]
    if errors:
        raise errors[0]
    return results
