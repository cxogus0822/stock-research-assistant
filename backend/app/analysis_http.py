"""Text-only provider adapters. Never execute model tools or expose raw HTTP errors."""

import asyncio
import copy
import json

import httpx


def wire_schema(schema):
    """Remove provider-unsupported bounds; the original schema is validated locally."""
    node = copy.deepcopy(schema)
    def visit(s):
        for key in ("minLength", "maxLength", "minimum", "maximum", "maxItems", "pattern"):
            if key in s:
                s["description"] = s.get("description", "") + f" {key}={s.pop(key)}."
        if s.get("minItems", 0) > 1:
            s["description"] = s.get("description", "") + f" minItems={s.pop('minItems')}."
        for child in s.get("properties", {}).values():
            visit(child)
        if isinstance(s.get("items"), dict):
            visit(s["items"])
    visit(node)
    return node


async def request_json(settings, prompt, schema, instructions, timeout, record):
    from backend.app.briefing_ai import BriefingAIError

    if not settings.api_key:
        raise BriefingAIError("AI_AUTH_REQUIRED")
    fmt = {"type": "json_schema", "schema": wire_schema(schema)}
    if settings.provider == "openai":
        url = "https://api.openai.com/v1/responses"
        headers = {"Authorization": "Bearer " + settings.api_key}
        body = {"model": settings.model, "instructions": instructions, "input": prompt,
                "store": False, "max_output_tokens": settings.max_output_tokens,
                "text": {"format": {**fmt, "name": "analysis", "strict": True}}}
        if settings.effort:
            body["reasoning"] = {"effort": settings.effort}
    else:
        url = "https://api.anthropic.com/v1/messages"
        headers = {"x-api-key": settings.api_key, "anthropic-version": "2023-06-01"}
        body = {"model": settings.model, "system": instructions,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": settings.max_output_tokens, "output_config": {"format": fmt}}
        if settings.effort:
            body["output_config"]["effort"] = settings.effort
    record.data["api_attempted"] = True
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                response = await client.post(url, headers=headers, json=body)
    except (TimeoutError, httpx.TimeoutException):
        raise BriefingAIError("AI_TIMEOUT") from None
    except httpx.RequestError:
        raise BriefingAIError("AI_NETWORK_ERROR") from None
    record.data["http_status"] = response.status_code
    if response.status_code != 200:
        code = {401: "AI_AUTH_REQUIRED", 403: "AI_PERMISSION_DENIED", 404: "AI_MODEL_UNAVAILABLE",
                429: "AI_RATE_LIMIT", 400: "AI_REQUEST_REJECTED", 402: "AI_USAGE_LIMIT"}.get(
                    response.status_code, "AI_NETWORK_ERROR" if response.status_code >= 500 else "AI_HTTP_FAILED")
        # Record only a controlled category; bodies can echo inputs and credentials.
        raise BriefingAIError(code)
    if len(response.content) > 2_000_000:
        raise BriefingAIError("AI_OUTPUT_TOO_LARGE")
    try:
        data = response.json()
        usage = data.get("usage") or {}
        safe_usage = {k: usage[k] for k in ("input_tokens", "output_tokens")
                      if type(usage.get(k)) is int and usage[k] >= 0}
        if settings.provider == "openai":
            for source, key, target in (("input_tokens_details", "cached_tokens", "cached_input_tokens"),
                                        ("output_tokens_details", "reasoning_tokens", "reasoning_output_tokens")):
                value = (usage.get(source) or {}).get(key)
                if type(value) is int and value >= 0:
                    safe_usage[target] = value
        else:
            for source, target in (("cache_read_input_tokens", "cached_input_tokens"),
                                   ("cache_creation_input_tokens", "cache_creation_input_tokens")):
                value = usage.get(source)
                if type(value) is int and value >= 0:
                    safe_usage[target] = value
                    safe_usage["input_tokens"] = safe_usage.get("input_tokens", 0) + value
        record.data.update(usage=safe_usage or None, usage_available=bool(safe_usage))
        if settings.provider == "openai":
            if data.get("status") != "completed":
                raise BriefingAIError("AI_INCOMPLETE_RESPONSE")
            blocks = []
            for item in data["output"]:
                if item["type"] == "reasoning":
                    continue
                if item["type"] != "message":
                    raise BriefingAIError("AI_UNEXPECTED_TOOL_USE")
                blocks.extend(item["content"])
            text_type = "output_text"
        else:
            if data.get("stop_reason") != "end_turn":
                raise BriefingAIError("AI_INCOMPLETE_RESPONSE")
            blocks, text_type = data["content"], "text"
        if any(b.get("type") == "refusal" for b in blocks):
            raise BriefingAIError("AI_REFUSED")
        if any(b.get("type") != text_type for b in blocks):
            raise BriefingAIError("AI_UNEXPECTED_TOOL_USE")
        text = "".join(b["text"] for b in blocks)
        if len(text.encode()) > 100_000:
            raise BriefingAIError("AI_OUTPUT_TOO_LARGE")
        result = json.loads(text)
        if not isinstance(result, dict):
            raise BriefingAIError("AI_INVALID_JSON")
        return result
    except BriefingAIError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError):
        raise BriefingAIError("AI_INVALID_JSON") from None
