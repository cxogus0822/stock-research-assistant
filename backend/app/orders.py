"""Persistent local idempotency outlives broker's ten-minute key TTL."""

from uuid import uuid4

TERMINAL = {"FILLED", "CANCELLED", "REJECTED"}
ACTIVE = {"CREATED", "SUBMITTING", "SUBMITTED", "OPEN", "PARTIALLY_FILLED", "CANCEL_PENDING", "UNKNOWN"}
TRANSITIONS = {
    "CREATED": {"SUBMITTING", "REJECTED", "CANCELLED"},
    "SUBMITTING": {"SUBMITTED", "REJECTED", "UNKNOWN"},
    "SUBMITTED": {"OPEN", "PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING", "UNKNOWN", "REJECTED"},
    "OPEN": {"PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING", "UNKNOWN", "REJECTED"},
    "PARTIALLY_FILLED": {"PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING", "UNKNOWN", "REJECTED"},
    "CANCEL_PENDING": {"CANCELLED", "FILLED", "PARTIALLY_FILLED", "SUBMITTED", "UNKNOWN"},
    "UNKNOWN": {"SUBMITTED", "PARTIALLY_FILLED", "FILLED", "CANCELLED", "REJECTED"},
}


def transition(order: dict, status: str):
    if status == order["status"]:
        return
    if status not in TRANSITIONS.get(order["status"], set()):
        raise ValueError(f"INVALID_TRANSITION:{order['status']}->{status}")
    order["status"] = status


def create_order(
    orders: list,
    side: str,
    qty: int,
    price: float,
    t: str,
    strategy: str,
    reason: list,
    key: str | None = None,
    limit=None,
) -> dict:
    key = key or str(uuid4())
    old = next((x for x in orders if x["client_order_id"] == key), None)
    if old:
        if old["side"] != side or old["quantity"] != qty or old["limit_price"] != limit:
            raise ValueError("IDEMPOTENCY_CONFLICT")
        return old
    if any(o["status"] in ACTIVE for o in orders):
        raise ValueError("PENDING_OR_UNKNOWN_ORDER")
    if qty <= 0 or side not in ("BUY", "SELL"):
        raise ValueError("INVALID_ORDER")
    order = {
        "id": str(uuid4()),
        "client_order_id": key,
        "broker_order_id": None,
        "symbol": "SOXL",
        "side": side,
        "quantity": qty,
        "filled": 0,
        "average_fill": 0.0,
        "status": "CREATED",
        "type": "LIMIT" if limit else "MARKET",
        "limit_price": limit,
        "requested_price": price,
        "created": t,
        "strategy": strategy,
        "reason": reason,
        "mode": "PAPER",
        "fees": 0.0,
        "slippage": 0.0,
    }
    orders.append(order)
    transition(order, "SUBMITTING")
    transition(order, "SUBMITTED")
    return order


class DurableSubmission:
    """Future adapter contract: persists BEFORE the call; timeout never retries."""

    def __init__(self, store):
        self.store = store

    async def submit(self, order: dict, broker):
        old = next(
            (
                o
                for o in self.store.records("broker_intents")
                if o["client_order_id"] == order["client_order_id"]
            ),
            None,
        )
        if old:
            return old
        transition(order, "SUBMITTING")
        self.store.record("broker_intents", order["client_order_id"], order)
        try:
            result = await broker.submit(order)
            order["broker_order_id"] = result["orderId"]
            transition(order, "SUBMITTED")
        except Exception:
            transition(order, "UNKNOWN")
        self.store.record("broker_intents", order["client_order_id"], order)
        return order

    async def reconcile(self, order: dict, broker):
        if not order.get("broker_order_id"):
            return order  # No unambiguous match: remain UNKNOWN, no resubmission.
        remote = await broker.order(order["broker_order_id"])
        mapping = {
            "PENDING": "SUBMITTED",
            "PARTIAL_FILLED": "PARTIALLY_FILLED",
            "FILLED": "FILLED",
            "CANCELED": "CANCELLED",
            "REJECTED": "REJECTED",
        }
        target = mapping.get(remote["status"], "UNKNOWN")
        if order["status"] not in TERMINAL:
            transition(order, target)
        order["filled"] = float(remote["execution"]["filledQuantity"])
        self.store.record("broker_intents", order["client_order_id"], order)
        return order
