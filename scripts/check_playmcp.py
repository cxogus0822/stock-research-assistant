"""Read-only MCP handshake/tool inventory; never invokes tools/call."""
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx

from scripts.playmcp_auth import load, validate


def decode(response):
    response.raise_for_status()
    if "text/event-stream" in response.headers.get("content-type", ""):
        return json.loads(next(line[5:].strip() for line in response.text.splitlines() if line.startswith("data:")))
    return response.json()


def main():
    try:
        access = validate(load())["accessToken"]
        token = access["tokenValue"]
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}
        with httpx.Client(timeout=25, follow_redirects=False, headers=headers) as client:
            url = "https://playmcp.kakao.com/mcp"
            response = client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "codex-playmcp-connection-check", "version": "1"}}})
            initialized = decode(response)
            if "error" in initialized:
                raise ValueError("INITIALIZE_FAILED")
            if session := response.headers.get("mcp-session-id"):
                client.headers["Mcp-Session-Id"] = session
            client.headers["MCP-Protocol-Version"] = initialized["result"]["protocolVersion"]
            client.post(url, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).raise_for_status()
            tools = decode(client.post(url, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}))
            rows = tools["result"]["tools"]
            result = {"connected": True, "verified_at": datetime.now(timezone.utc).isoformat(),
                      "expires_at": access["expiresAt"], "protocol": initialized["result"]["protocolVersion"],
                      "tools": [{"name": t["name"], "description": t.get("description", ""),
                                 "inputSchema": t.get("inputSchema", {})} for t in rows],
                      "messages_sent": 0}
            root = Path(__file__).resolve().parents[1]
            (root / "data/playmcp-connection-check.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(result, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"connected": False, "error_type": type(exc).__name__}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
