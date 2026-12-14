"""Shared text-only research contract for Codex, OpenAI API and Claude API."""

import asyncio
import fcntl
import hashlib
import json
import os
import re
import signal
import tempfile
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError, SchemaError

from backend.app.analysis_provider import SETTINGS, health_directory

from backend.app.briefing_runtime import (
    RequestRecord,
    error_details,
    read_state,
    record_failure,
    record_success,
    retry_due,
)

ROOT = Path(__file__).resolve().parents[2]
BRIEFING_MODEL = SETTINGS.model
BRIEFING_EFFORT = SETTINGS.effort
BRIEFING_PROFILE = SETTINGS.profile


def object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


STRING = {"type": "string", "minLength": 1, "maxLength": 350}


def assessment_schema(levels):
    return object_schema({"level": {"type": "string", "enum": levels},
                          "reference": {"type": "string", "maxLength": 100},
                          "excerpt": {"type": "string", "maxLength": 250}, "reason": STRING})


SELECTION_SCHEMA = object_schema({"codes": {"type": "array", "maxItems": 20, "items": STRING},
                                  "news_ids": {"type": "array", "maxItems": 12, "items": STRING}, "reason": STRING})
ANALYSIS_SCHEMA = object_schema({"stocks": {"type": "array", "minItems": 0, "maxItems": 10, "items": object_schema({
    "code": STRING, "name": STRING, "receipts": {"type": "array", "maxItems": 8, "items": STRING},
    "news_ids": {"type": "array", "maxItems": 8, "items": STRING},
    "action": {"type": "string", "enum": ["우선 관찰", "중장기 관찰", "관찰", "관망", "추천 제외"]},
    "conclusion": STRING, "facts": {"type": "array", "minItems": 1, "maxItems": 5, "items": STRING}, "impact": STRING,
    "priced_in": STRING, "risk": STRING, "next_check": STRING, "invalidation": STRING,
    "financial_read": STRING,
    "catalyst_assessment": assessment_schema(["confirmed", "conditional", "indirect", "none", "unknown"]),
    "risk_assessment": assessment_schema(["limited", "moderate", "high", "critical", "unknown"]),
})}, "excluded": {"type": "array", "maxItems": 20, "items": object_schema({
    "code": STRING, "name": STRING, "reason": STRING,
    "receipts": {"type": "array", "items": STRING}, "news_ids": {"type": "array", "items": STRING},
})}, "market_summary": STRING, "market_news_ids": {"type": "array", "maxItems": 5, "items": STRING}})


class BriefingAIError(ValueError):
    def __init__(self, code, request_id=None):
        super().__init__(code)
        self.request_id = request_id


def cli_diagnostics(output, stderr):
    """Persist numeric usage and controlled error categories, never raw model/auth output."""
    usage, errors, unexpected = {}, [], False
    for line in output.decode(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        item = event.get("item") or {}
        if isinstance(item, dict) and item.get("type") in (
            "command_execution", "file_change", "mcp_tool_call", "web_search"):
            unexpected = True
        if event.get("type") in ("error", "turn.failed"):
            errors.append(json.dumps({k: event.get(k) for k in ("message", "error")}, ensure_ascii=False))
        if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
            for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
                value = event["usage"].get(key)
                if type(value) is int and value >= 0:
                    usage[key] = usage.get(key, 0) + value
    diagnostic = "\n".join(errors) + "\n" + stderr.decode(errors="replace")[-65536:]
    lower = diagnostic.lower()
    rules = (
        ("AI_USAGE_LIMIT", r"usage.limit|usage_limit|insufficient.quota|quota.exceeded|hit your.*limit|credits? exhausted"),
        ("AI_AUTH_REQUIRED", r"unauthorized|\b401\b|refresh.token|refresh_token|authentication|\bsign[ -]in\b|\blog[ -]in\b|not logged"),
        ("AI_RATE_LIMIT", r"rate.limit|\b429\b|too many requests"),
        ("AI_MODEL_UNAVAILABLE", r"model.*(?:not found|not supported|does not exist|not available)"),
        ("AI_SCHEMA_REJECTED", r"invalid.schema|invalid_json_schema|response_format|schema.*(?:invalid|unsupported)"),
        ("AI_PERMISSION_DENIED", r"\b403\b|permission denied|forbidden"),
        ("AI_NETWORK_ERROR", r"connection|network|dns|stream disconnected|timed out|\b50[0234]\b"),
        ("AI_CLI_ARGUMENT_ERROR", r"unexpected argument|unrecognized.*(?:option|feature)|unknown.*feature"),
    )
    code = next((code for code, pattern in rules if re.search(pattern, lower)), "AI_CLI_RESPONSE_FAILED")
    return {"usage": usage or None, "usage_available": bool(usage), "unexpected_tool": unexpected,
            "diagnostic_sha256": hashlib.sha256(diagnostic.encode()).hexdigest(), "failure_code": code}


def provider_health(record, error=None):
    directory = health_directory(record.root)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "health.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if error is not None:
            if str(error) in ("AI_AUTH_REQUIRED", "AI_USAGE_LIMIT", "AI_RATE_LIMIT") and retry_due(directory):
                record_failure(directory, error)
        else:
            state = read_state(directory / "retry-state.json")
            if not state or record.data["started_at"] >= state.get("failed_at", ""):
                record_success(directory)


async def analyze_json(prompt, schema, *, timeout=480, instructions=None):
    """No resume, user config, shell, connectors or trading credentials in model input."""
    props = schema.get("properties", {})
    stage = "market_analysis" if "points" in props else "source_screening" if "decisions" in props else "company_analysis"
    record = RequestRecord(ROOT, prompt, BRIEFING_MODEL, BRIEFING_EFFORT, timeout, stage)
    record.data.update(provider=SETTINGS.provider, analysis_profile=BRIEFING_PROFILE)
    try:
        Draft202012Validator.check_schema(schema)
        health = health_directory(record.root)
        if not retry_due(health):
            blocked = read_state(health / "retry-state.json")
            record.data.update(blocking_error_code=blocked.get("error_code"), next_attempt_at=blocked.get("next_attempt_at"))
            exc = BriefingAIError("AI_RETRY_DEFERRED", record.id)
            exc.blocking_error_code = blocked.get("error_code")
            raise exc
        if SETTINGS.provider == "codex":
            result = await _analyze_json(prompt, schema, timeout=timeout, instructions=instructions, record=record)
        else:
            from backend.app.analysis_http import request_json
            policy = instructions or ROOT / "deploy/briefing-ai-instructions.md"
            result = await request_json(SETTINGS, prompt, schema, Path(policy).read_text(), timeout, record)
        try:
            Draft202012Validator(schema).validate(result)
        except ValidationError:
            raise BriefingAIError("AI_SCHEMA_INVALID", record.id) from None
        provider_health(record)
        record.finish("SUCCEEDED")
        return result
    except SchemaError:
        record.finish("FAILED", error_code="AI_SCHEMA_REJECTED")
        raise BriefingAIError("AI_SCHEMA_REJECTED", record.id) from None
    except asyncio.CancelledError:
        record.finish("CANCELLED", error_code="AI_CANCELLED")
        raise
    except Exception as exc:
        if isinstance(exc, BriefingAIError):
            exc.request_id = record.id
        provider_health(record, exc)
        record.finish("DEFERRED" if str(exc) == "AI_RETRY_DEFERRED" else "FAILED", **error_details(exc))
        raise


async def _analyze_json(prompt, schema, *, timeout, instructions, record):
    instructions = instructions or ROOT / "deploy/briefing-ai-instructions.md"
    with tempfile.TemporaryDirectory(prefix="stock-briefing-ai-") as temporary:
        work = Path(temporary)
        schema_path, result_path = work / "schema.json", work / "result.json"
        schema_path.write_text(json.dumps(schema, ensure_ascii=False))
        args = [str(Path.home() / ".local/bin/codex"), "exec", "--model", BRIEFING_MODEL,
                "--ignore-user-config", "--ignore-rules",
                "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only", "--json",
                "--cd", str(work), "--output-schema", str(schema_path), "-o", str(result_path),
                "-c", f'model_reasoning_effort="{BRIEFING_EFFORT}"',
                "-c", "web_search=\"disabled\"", "-c", "project_doc_max_bytes=0",
                "-c", f'model_instructions_file="{instructions}"']
        for feature in ("shell_tool", "apps", "multi_agent", "hooks", "browser_use", "computer_use",
                        "in_app_browser", "image_generation", "artifact", "memories"):
            args += ["--disable", feature]
        args += ["-"]
        env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "XDG_RUNTIME_DIR", "SSL_CERT_FILE") if k in os.environ}
        process = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE,
                                                      stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                      env=env, start_new_session=True)
        communication = asyncio.create_task(process.communicate(prompt.encode()))
        try:
            output, stderr = await asyncio.wait_for(asyncio.shield(communication), timeout)
        except (asyncio.CancelledError, TimeoutError) as exc:
            try:
                if process.returncode is None:
                    os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            output, stderr = await communication
            record.data.update({k: v for k, v in cli_diagnostics(output, stderr).items() if k != "failure_code"},
                               exit_code=process.returncode)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise BriefingAIError("AI_TIMEOUT", record.id) from None
        diagnostics = cli_diagnostics(output, stderr)
        record.data.update({k: v for k, v in diagnostics.items() if k != "failure_code"}, exit_code=process.returncode)
        if process.returncode or not result_path.exists():
            raise BriefingAIError(diagnostics["failure_code"], record.id)
        # Tool use isn't part of this analysis contract. Reject unexpected execution.
        if diagnostics["unexpected_tool"]:
            raise BriefingAIError("AI_UNEXPECTED_TOOL_USE", record.id)
        if result_path.stat().st_size > 100_000:
            raise BriefingAIError("AI_OUTPUT_TOO_LARGE", record.id)
        try:
            return json.loads(result_path.read_text())
        except ValueError:
            raise BriefingAIError("AI_INVALID_JSON", record.id) from None
