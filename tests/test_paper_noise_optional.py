"""Legacy PAPER does not import the separately pinned Noise implementation."""
import subprocess
import sys
from pathlib import Path

import pytest

from backend.app.config import Settings
from backend.app.engine import TradingEngine


def test_legacy_paper_starts_with_all_noise_modules_unavailable():
    code = '''
import asyncio
import sys
import httpx
for name in ("paper_noise_engine", "paper_noise_session", "paper_noise_inputs", "paper_noise_actions_gate"):
    sys.modules["backend.app." + name] = None
from backend.app.config import Settings
from backend.app.engine import TradingEngine
from backend.app.storage import Store
values = {name: field.get_default(call_default_factory=True) for name, field in Settings.model_fields.items()}
values.update(data_source="toss", dry_run=True)
config = Settings(_env_file=None, **values)
def forbidden(request):
    raise AssertionError("Broker HTTP must not be called")
store = Store("sqlite:///:memory:")
engine = TradingEngine(config, store, paper_only=True, paper_profile_id="legacy-test",
                       broker_transport=httpx.MockTransport(forbidden))
assert engine.noise is None and engine.noise_binding is None
engine.persist()
assert store.load()["running"] is False
asyncio.run(engine.client.close())
store.engine.dispose()
'''
    result = subprocess.run([sys.executable, "-B", "-c", code],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_explicit_empty_noise_options_do_not_fall_back_to_legacy():
    class Untouched:
        def load(self):
            pytest.fail("Invalid explicit Noise options reached the ledger")
    config = Settings(_env_file=None, data_source="toss", dry_run=True, symbols=["SOXL"])
    with pytest.raises(ValueError, match="PAPER_NOISE_CONFIGURATION_INVALID"):
        TradingEngine(config, Untouched(), paper_only=True, paper_profile_id="noise-test", noise_options={})
