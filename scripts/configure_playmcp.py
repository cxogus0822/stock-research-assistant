"""Configure only the already-authorized PlayMCP entry; retain all other settings."""
import json
import re
import subprocess
import tomllib
from datetime import datetime, timezone
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[1]
    config = Path.home() / ".codex/config.toml"
    original = config.read_bytes()
    source = original.decode("utf-8")
    parsed = tomllib.loads(source)
    old = parsed.get("mcp_servers", {}).get("playmcp", {})
    assert old.get("url") == "https://playmcp.kakao.com/mcp"
    assert not old.get("http_headers") and not old.get("bearer_token_env_var")
    command = subprocess.list2cmdline([str(root / ".venv/Scripts/python.exe"),
                                      str(root / "scripts/playmcp_auth.py"), "headers"])
    # Verify the helper emits valid headers without displaying or saving them.
    probe = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=15)
    assert probe.returncode == 0
    assert json.loads(probe.stdout)["Authorization"].startswith("Bearer ")
    new = {**old, "http_headers_helper": command, "enabled": True,
           "enabled_tools": ["KakaotalkChat-MemoChat"], "default_tools_approval_mode": "prompt"}
    match = re.search(r"(?m)^\[mcp_servers\.playmcp\]\s*$", source)
    assert match
    rest = source[match.end():]
    following = re.search(r"(?m)^\[", rest)
    end = match.end() + following.start() if following else len(source)
    block = source[match.end():end]
    for key in ("http_headers_helper", "enabled", "enabled_tools", "default_tools_approval_mode"):
        value = json.dumps(new[key], ensure_ascii=False)
        line = f"{key} = {value}"
        pattern = rf"(?m)^{key}\s*=.*$"
        if re.search(pattern, block):
            block = re.sub(pattern, lambda _: line, block)
        else:
            block = block.rstrip() + "\n" + line + "\n"
    changed = source[:match.end()] + "\n" + block.lstrip("\r\n").rstrip() + "\n\n" + source[end:]
    after = tomllib.loads(changed)
    parsed["mcp_servers"]["playmcp"] = new
    assert parsed == after, "Unrelated config change detected"
    backup = config.with_name("config.before-playmcp-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ".toml.bak")
    backup.write_bytes(original)
    temporary = config.with_name("config.playmcp-pending.tmp")
    temporary.write_bytes(changed.encode("utf-8"))
    assert tomllib.loads(temporary.read_text(encoding="utf-8")) == after
    temporary.replace(config)
    print(json.dumps({"configured": True, "tool_count": 1, "credential_storage": "Windows user DPAPI",
                      "message_approval": "prompt", "other_settings_preserved": True}))


if __name__ == "__main__":
    main()
