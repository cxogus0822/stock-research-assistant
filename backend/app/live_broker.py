"""Toss order writes: no automatic retries, exact official v1.2.17 contract."""

import asyncio
import inspect
import re
import time
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from backend.app.toss import BrokerError


class WriteRejected(BrokerError):
    """A definitive validation/permission rejection, not an ambiguous timeout."""


def decimal(value):
    try:
        d = Decimal(str(value))
        if not d.is_finite() or d < 0:
            raise ValueError("INVALID_BROKER_NUMBER")
        return d
    except (InvalidOperation, TypeError):
        raise ValueError("INVALID_BROKER_NUMBER") from None


class TossExecution:
    def __init__(self, client, gate):
        self.client, self.gate = client, gate

    async def _post(self, path, payload, intent, action):
        if getattr(self.client, "_coordinated_http", None) is not None:
            response = await self._coordinated_post(path, payload, intent, action)
        else:
            token = await self.client.token()
            # Check after awaiting auth, immediately before dispatch. Cancellation uses ownership,
            # submission additionally requires an active user-authorized session.
            headers = {"Authorization": "Bearer " + token, "X-Tossinvest-Account": self.client.c.toss_account_seq}
            async with self.client._request_lock:
                await asyncio.sleep(max(0, self.client._next - time.monotonic()))
                if not self.gate(intent, action):
                    raise WriteRejected("LIVE_NOT_AUTHORIZED")
                try:
                    response = await self.client.http.post("/api/v1/" + path, json=payload, headers=headers)
                finally:
                    self.client._next = time.monotonic() + 0.4
        if response.status_code in (400, 401, 403, 404, 422, 429):
            raise WriteRejected(f"ORDER_HTTP_{response.status_code}")
        # 409 can be an idempotency conflict: don't assert that no order exists.
        if response.status_code != 200:
            raise BrokerError(f"ORDER_OUTCOME_UNKNOWN_{response.status_code}")
        result = response.json().get("result", {})
        if not isinstance(result.get("orderId"), str) or not result["orderId"]:
            raise BrokerError("ORDER_RESPONSE_UNKNOWN")
        return result

    async def _coordinated_post(self, path, payload, intent, action):
        # The transport owns shared authentication and pacing. Authorization
        # must cover the exact intent/account used to build this one request.
        from backend.app.broker_coordination import CoordinationError

        client, gate = self.client, self.gate
        shared, http = client._coordinated_http, client.http
        account, frozen_intent = client.c.toss_account_seq, deepcopy(intent)
        deadline = shared.deadline()

        def bindings_match():
            return (self.client is client and self.gate is gate
                    and client._coordinated_http is shared and client.http is http
                    and isinstance(account, str) and bool(account)
                    and client.c.toss_account_seq == account and intent == frozen_intent)

        def before_send():
            try:
                if not bindings_match():
                    return False
                allowed = gate(intent, action)
                if inspect.isawaitable(allowed):
                    if inspect.iscoroutine(allowed):
                        allowed.close()
                    return False
                # A buggy gate must not approve a different intent/account by
                # changing either while it checks authorization.
                return allowed is True and bindings_match()
            except Exception:
                return False

        if not before_send():
            raise WriteRejected("LIVE_NOT_AUTHORIZED")
        request = http.build_request(
            "POST", "/api/v1/" + path, json=payload,
            headers={"X-Tossinvest-Account": account},
            extensions={"broker_before_send": before_send, "broker_deadline": deadline})
        try:
            return await http.send(request)
        except CoordinationError as exc:
            if not request.extensions.get("broker_dispatched"):
                raise WriteRejected(str(exc)) from None
            # A lost/invalid response after dispatch can still mean acceptance.
            # No retry, fallback client, or independent token issuance is safe.
            raise BrokerError("ORDER_OUTCOME_UNKNOWN") from None

    async def submit(self, intent):
        q, price = decimal(intent["quantity"]), decimal(intent["limit_price"])
        key = intent["client_order_id"]
        if (
            intent["symbol"] != "SOXL"
            or intent["side"] not in ("BUY", "SELL")
            or q <= 0
            or q != q.to_integral()
            or price < 1
            or price != price.quantize(Decimal("0.01"))
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,36}", key)
        ):
            raise WriteRejected("INVALID_LIVE_LIMIT_ORDER")
        body = {
            "clientOrderId": key,
            "symbol": "SOXL",
            "side": intent["side"],
            "orderType": "LIMIT",
            "timeInForce": "DAY",
            "quantity": str(int(q)),
            "price": str(price),
            "confirmHighValueOrder": False,
        }
        return await self._post("orders", body, intent, "submit")

    async def cancel(self, intent):
        path = "orders/" + quote(intent["broker_order_id"], safe="") + "/cancel"
        return await self._post(path, {}, intent, "cancel")
