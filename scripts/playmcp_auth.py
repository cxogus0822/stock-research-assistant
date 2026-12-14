"""PlayMCP official OTT exchange and Windows-user encrypted header helper.

Only `headers` emits an authorization header, for Codex's header-helper pipe.
Never invoke it in a tool that displays stdout. `status` exposes no credentials.
"""

import ctypes
import json
import os
import sys
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path

import httpx

STORE = Path.home() / ".codex" / "playmcp-auth.dpapi"
INBOX = Path(__file__).resolve().parents[1] / "data" / "playmcp-ott.dpapi"
EXCHANGE = "https://playmcp.kakao.com/api/v1/auths/otts:exchange"


class Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def protect(raw, decrypt=False, machine=False):
    if os.name != "nt":
        raise RuntimeError("WINDOWS_REQUIRED")
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    dest = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                   ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    flags = 1 | (4 if machine and not decrypt else 0)
    if not fn(ctypes.byref(source), None, None, None, None, flags, ctypes.byref(dest)):
        raise RuntimeError("WINDOWS_CREDENTIAL_STORE_FAILED")
    try:
        return ctypes.string_at(dest.pbData, dest.cbData)
    finally:
        kernel.LocalFree(dest.pbData)


def expiry(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value / 1000 if value > 10**11 else value, timezone.utc)
    result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("INVALID_EXPIRY")
    return result


def validate(body):
    access = body["accessToken"]
    token = access["tokenValue"]
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ValueError("INVALID_TOKEN")
    if expiry(access["expiresAt"]) <= datetime.now(timezone.utc):
        raise ValueError("EXPIRED_TOKEN")
    # This helper deliberately does not persist a refresh token or guess refresh semantics.
    return {"accessToken": {"tokenValue": token, "expiresAt": access["expiresAt"]}}


def store(body, path=STORE):
    safe = validate(body)
    encrypted = protect(json.dumps(safe).encode())
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_bytes(encrypted)
    temp.replace(path)


def load(path=STORE):
    return json.loads(protect(path.read_bytes(), decrypt=True))


def main():
    phase = "start"
    try:
        command = sys.argv[1] if len(sys.argv) == 2 else "status"
        if command == "stage":
            ott = sys.stdin.read(16385).strip()
            if not ott or len(ott) > 16384:
                raise ValueError("INVALID_INPUT")
            # Short-lived OTT crosses the browser-worker / main-user boundary on
            # this PC only. Final access credentials always use user-scoped DPAPI.
            INBOX.write_bytes(protect(ott.encode(), machine=True))
            print('{"staged":true}')
        elif command in ("exchange", "exchange-staged"):
            # Read the one-time code only from stdin, never command-line arguments.
            phase = "read_code"
            ott = protect(INBOX.read_bytes(), decrypt=True).decode() if command == "exchange-staged" else sys.stdin.read(16385).strip()
            if not ott or len(ott) > 16384:
                raise ValueError("INVALID_INPUT")
            with httpx.Client(timeout=20, follow_redirects=False) as client:
                phase = "request"
                response = client.post(EXCHANGE, json={"tokenValue": ott})
                if response.status_code != 200:
                    print(json.dumps({"connected": False, "http_status": response.status_code}))
                    return 1
                phase = "store_response"
                store(response.json())
                if command == "exchange-staged":
                    INBOX.unlink()
            print(json.dumps({"connected": True, "expires_at": load()["accessToken"]["expiresAt"]}))
        elif command == "headers":
            body = validate(load())
            print(json.dumps({"Authorization": "Bearer " + body["accessToken"]["tokenValue"]}))
        elif command == "status":
            if not STORE.exists():
                print('{"connected":false,"reason":"NOT_CONNECTED"}')
            else:
                body = load()
                print(json.dumps({"connected": expiry(body["accessToken"]["expiresAt"]) > datetime.now(timezone.utc),
                                  "expires_at": body["accessToken"]["expiresAt"]}))
        else:
            raise ValueError("UNKNOWN_COMMAND")
        return 0
    except Exception as exc:
        # Never echo remote response bodies or token-bearing exception text.
        print(f"PlayMCP authentication unavailable: {phase}/{type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
