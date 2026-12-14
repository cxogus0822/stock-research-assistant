"""Static policy for opt-in deployment templates; never install or start units."""
import configparser
import shlex
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAFFOLD = ROOT / "deploy/shared-runtime"
GUARDIAN = "stock-assistant-broker-guardian.service"
CLIENTS = {
    "stock-assistant-discord.service": ["scripts.discord_bot"],
    "stock-assistant-morning-prepare.service": ["scripts.morning_briefing", "prepare"],
    "stock-assistant-us.service": ["scripts.us_briefing", "tick"],
}
COMMON_ROOT = "%t/stock-assistant-broker"


def read(path):
    value = configparser.ConfigParser(strict=False, interpolation=None)
    value.optionxform = str
    value.read_string(path.read_text())
    return value


def command(value):
    pieces = shlex.split(value)
    assert pieces[0].endswith("/.venv/bin/python")
    assert pieces[1] == "-m"
    return pieces[2:]


def test_guardian_start_is_local_and_has_bounded_readiness():
    unit = read(SCAFFOLD / GUARDIAN)
    assert unit["Service"]["Type"] == "simple"
    assert command(unit["Service"]["ExecStart"]) == ["scripts.broker_guardian", "--root", COMMON_ROOT]
    assert command(unit["Service"]["ExecStartPost"]) == [
        "scripts.broker_guard_ready", "--root", COMMON_ROOT, "--timeout", "5"]
    assert unit["Service"]["TimeoutStartSec"] == "10s"
    assert unit["Service"]["Restart"] == "no"
    assert "RuntimeDirectory" not in unit["Service"]
    assert not any(key.startswith("ExecStop") for key in unit["Service"])


def test_only_three_broker_capable_clients_get_opt_in_overrides():
    assert {p.name for p in SCAFFOLD.glob("*.service.d")} == {name + ".d" for name in CLIENTS}
    for name, expected in CLIENTS.items():
        path = SCAFFOLD / (name + ".d") / "50-shared-broker.conf"
        unit = read(path)
        assert set(unit.sections()) == {"Unit", "Service"}
        assert unit["Unit"] == {"After": GUARDIAN}
        assert command(unit["Service"]["ExecStart"]) == [*expected, "--shared-broker-root", COMMON_ROOT]
        assert "ExecStart=\n" in path.read_text()
        assert "ExecStartPre" not in unit["Service"]
        assert "ExecStartPost" not in unit["Service"]


def test_stop_policy_retains_failed_cleanup_for_review():
    paths = [SCAFFOLD / GUARDIAN, *SCAFFOLD.glob("*.service.d/50-shared-broker.conf")]
    assert len(paths) == 4
    for path in paths:
        unit = read(path)
        assert unit["Service"]["TimeoutStopSec"] == "180s"
        assert unit["Service"]["SendSIGKILL"] == "no"
        assert unit["Service"]["KillMode"] == "control-group"
        assert "EnvironmentFile" not in unit["Service"]


def test_common_project_path_and_guardian_private_defaults():
    unit = read(SCAFFOLD / GUARDIAN)
    workdir = unit["Service"]["WorkingDirectory"]
    assert Path(workdir).is_absolute()
    assert unit["Service"]["UMask"] == "0077"
    assert unit["Service"]["NoNewPrivileges"] == "true"
    for path in [SCAFFOLD / GUARDIAN, *SCAFFOLD.glob("*.service.d/50-shared-broker.conf")]:
        entry = read(path)["Service"]
        assert shlex.split(entry["ExecStart"])[0] == str(Path(workdir) / ".venv/bin/python")
