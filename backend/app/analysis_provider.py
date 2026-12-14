"""Process-scoped analysis settings. No trading configuration or credentials are loaded."""

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class AnalysisSettings:
    provider: str = "codex"
    model: str = "gpt-6-sol"
    effort: str = "high"
    max_output_tokens: int = 12000
    api_key: str = field(default="", repr=False)

    @property
    def profile(self):
        return {"adapter_version": 1, "provider": self.provider, "model": self.model,
                "effort": self.effort, "max_output_tokens": self.max_output_tokens}

    @property
    def identity(self):
        return hashlib.sha256(json.dumps(self.profile, sort_keys=True).encode()).hexdigest()


def load_settings(root=ROOT, environ=None):
    env = os.environ if environ is None else environ
    # Explicit environment wins. Disable interpolation so keys are never substituted.
    values = {**dotenv_values(root / ".env.analysis", interpolate=False), **env}
    provider = values.get("ANALYSIS_PROVIDER", "codex")
    if provider not in ("codex", "openai", "anthropic"):
        raise ValueError("AI_PROVIDER_INVALID")
    model = values.get("ANALYSIS_MODEL", "gpt-6-sol" if provider == "codex" else "")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", model):
        raise ValueError("AI_MODEL_REQUIRED")
    effort = values.get("ANALYSIS_EFFORT", "high" if provider == "codex" else "") or ""
    if effort not in ("", "none", "minimal", "low", "medium", "high", "xhigh", "max"):
        raise ValueError("AI_EFFORT_INVALID")
    try:
        maximum = int(values.get("ANALYSIS_MAX_OUTPUT_TOKENS", "12000"))
    except (TypeError, ValueError):
        raise ValueError("AI_OUTPUT_LIMIT_INVALID") from None
    if not 256 <= maximum <= 100000:
        raise ValueError("AI_OUTPUT_LIMIT_INVALID")
    key_name = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}.get(provider)
    return AnalysisSettings(provider, model, effort, maximum, (values.get(key_name) or "") if key_name else "")


SETTINGS = load_settings()


def health_directory(root):
    base = Path(root) / "data/briefings/ai-health"
    # Preserve the existing Codex retry ledger for the unchanged default profile.
    return base if SETTINGS.profile == AnalysisSettings().profile else base / SETTINGS.identity
