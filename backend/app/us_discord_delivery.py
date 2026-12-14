"""Resumable US briefing delivery; never resend an accepted or ambiguous page."""

import asyncio
import hashlib
import json
import math
from datetime import timedelta

import httpx

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_research import instant


def digest(pages):
    return hashlib.sha256(json.dumps(pages, ensure_ascii=False).encode()).hexdigest()


def retry_delay(response):
    try:
        body = response.json()
        if not isinstance(body, dict):
            body = {}
    except ValueError:
        body = {}
    try:
        delay = float(response.headers.get("Retry-After", body.get("retry_after", 5)))
        return delay if math.isfinite(delay) and delay >= 0 else 5
    except (TypeError, ValueError):
        return 5


async def reconcile(http, config, row):
    """A matching own message proves acceptance; absence does not prove rejection."""
    try:
        response = await http.get(f"channels/{config['us_channel_id']}/messages", params={"limit": 100})
        response.raise_for_status()
        messages = response.json()
        if not isinstance(messages, list):
            return False
        matches = [
            m
            for m in messages
            if isinstance(m, dict)
            and str(m.get("nonce")) == row["nonce"]
            and str(m.get("channel_id")) == config["us_channel_id"]
            and str((m.get("author") or {}).get("id")) == config.get("bot_id", config["application_id"])
            and isinstance(m.get("content"), str)
            and m["content"].strip() == row["content"].strip()
            and m.get("id")
        ]
        if len(matches) != 1:
            return False
        row.update(status="ACCEPTED", message_id=matches[0]["id"], reconciled=True)
        return True
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        return False


async def post_us_pages(http, config, pages, path, *, key, kind, clock, deadline, sleep=asyncio.sleep):
    if config.get("live_trading_enabled") is not False or config.get("us_send_enabled") is not True:
        raise ValueError("US_DELIVERY_NOT_AUTHORIZED")
    if path.exists():
        ledger = read_json(path)
        if ledger.get("status") == "SENT":
            return "SENT"
        # Older receipts cannot prove the frozen payload; preserve their no-resend rule.
        if ledger.get("version") != 2:
            if ledger.get("status") in ("SENDING", "UNCERTAIN"):
                return ledger["status"]
            raise ValueError("US_LEGACY_RECEIPT_REVIEW_REQUIRED")
        if (
            ledger.get("key") != key
            or ledger.get("channel_id") != config["us_channel_id"]
            or ledger.get("kind") != kind
            or ledger.get("payload_sha256") != digest(ledger["pages"])
        ):
            raise ValueError("US_DELIVERY_RECEIPT_MISMATCH")
    else:
        # Freeze all payloads before the first POST so later retries cannot mix reports.
        payloads = [
            {
                "index": i,
                "nonce": str(int(hashlib.sha256(f"{key}:{i}".encode()).hexdigest()[:15], 16)),
                "content": p.strip() + (f"\n\n-# {i + 1}/{len(pages)} 페이지" if len(pages) > 1 else ""),
            }
            for i, p in enumerate(pages)
        ]
        if not payloads or any(len(p["content"].encode("utf-16-le")) // 2 > 2000 for p in payloads):
            raise ValueError("US_MESSAGE_TOO_LONG")
        ledger = {
            "version": 2,
            "key": key,
            "kind": kind,
            "channel_id": config["us_channel_id"],
            "pages": payloads,
            "payload_sha256": digest(payloads),
            "progress": [],
            "status": "PENDING",
            "started_at": clock().isoformat(),
        }
        write_private_json(path, ledger)

    def save(status):
        ledger.update(status=status, updated_at=clock().isoformat())
        write_private_json(path, ledger)
        return status

    for payload in ledger["pages"]:
        index = payload["index"]
        if index < len(ledger["progress"]):
            row = ledger["progress"][index]
            if row["status"] == "ACCEPTED":
                continue
            if row["status"] in ("RESERVED", "UNCERTAIN"):
                matched = {**payload, **row}
                if await reconcile(http, config, matched):
                    row.update(status="ACCEPTED", message_id=matched["message_id"], reconciled=True)
                    save("SENDING")
                    continue
                return save("UNCERTAIN")
        else:
            row = {"index": index, "status": "PENDING"}
            ledger["progress"].append(row)
        if row["status"] in ("RESERVED", "UNCERTAIN"):
            return save("UNCERTAIN")
        for attempt in range(3):
            if clock() >= deadline:
                return save("WINDOW_EXPIRED")
            if row.get("retry_at"):
                delay = max(0, (instant(row["retry_at"]) - clock()).total_seconds())
                if delay > 30 or clock() + timedelta(seconds=delay) >= deadline:
                    return save("RETRY_WAIT")
                if delay:
                    await sleep(delay)
            if clock() >= deadline:
                return save("WINDOW_EXPIRED")
            # Persist the ambiguous state BEFORE sending. A crash requires GET reconciliation.
            row.clear()
            row.update(index=index, status="RESERVED")
            save("SENDING")
            try:
                response = await http.post(
                    f"channels/{config['us_channel_id']}/messages",
                    json={
                        "content": payload["content"],
                        "nonce": payload["nonce"],
                        "enforce_nonce": True,
                        "allowed_mentions": {"parse": []},
                        "flags": 4,
                    },
                )
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                # No HTTP request reached the server. A later scheduled attempt is safe.
                row.update(status="REJECTED", error_type="CONNECT_FAILED")
                return save("REJECTED")
            except httpx.HTTPError:
                row.update(status="UNCERTAIN", error_type="RESPONSE_UNKNOWN")
                return save("UNCERTAIN")
            row["http_status"] = response.status_code
            if response.status_code == 200:
                try:
                    message = response.json()
                    if str(message.get("channel_id")) != config["us_channel_id"] or not message.get("id"):
                        raise ValueError("INVALID_RESPONSE")
                    row.update(status="ACCEPTED", message_id=message["id"])
                    save("SENDING")
                    break
                except (ValueError, TypeError, AttributeError):
                    row["status"] = "UNCERTAIN"
                    return save("UNCERTAIN")
            try:
                body = response.json()
                if isinstance(body, dict):
                    row["api_error_code"] = body.get("code") if isinstance(body.get("code"), int) else None
            except ValueError:
                pass
            if response.status_code == 429:
                row.update(
                    status="REJECTED",
                    retry_at=(clock() + timedelta(seconds=retry_delay(response))).isoformat(),
                )
                save("RETRY_WAIT")
                continue
            if response.status_code in (400, 401, 403, 404, 413):
                row["status"] = "REJECTED"
                return save("REJECTED")
            row["status"] = "UNCERTAIN"
            return save("UNCERTAIN")
        else:
            return save("RETRY_WAIT")
    ledger["finished_at"] = clock().isoformat()
    return save("SENT")
