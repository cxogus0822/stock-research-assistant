"""Offline service-level checks for the final manual broker dispatch callback."""

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.app.discord_commands import read_json, write_private_json
from backend.app.korean_manual_broker import OrderRejected, OrderUncertain
from backend.app.korean_research import instant
from tests.test_korean_manual_orders import setup as kr_setup


def journal(service):
    return read_json(service.directory / "manual-orders.json")


def refresh_snapshot(broker, now):
    snapshot = deepcopy(broker.snapshot.return_value)
    snapshot["prices"][0]["timestamp"] = now.isoformat()
    snapshot["book"]["timestamp"] = now.isoformat()
    snapshot["cash_at"] = now.isoformat()
    if "limits" in snapshot:
        snapshot["limits"]["timestamp"] = now.isoformat()
    broker.snapshot.return_value = snapshot
    return snapshot


def make_service(tmp_path):
    context, broker, service = kr_setup(tmp_path)
    now = [service.clock()]
    service.clock = lambda: now[0]
    broker.supports_dispatch_guard = True
    return context, broker, service, now


async def preview_order(service, context):
    result = await service.handle("매수검토", context, code="005930", quantity=2, limit="10000")
    assert result["status"] == "PREVIEW"
    return next(reversed(journal(service)["orders"]))


def capture_ledger(service, monkeypatch):
    capture = SimpleNamespace(data=None)
    original = service.ledger

    @contextmanager
    def ledger():
        with original() as (data, save):
            capture.data = data
            yield data, save

    monkeypatch.setattr(service, "ledger", ledger)
    return capture


def guarded_broker_call(broker, service, review_id, *, action="submit", mutate=None):
    """Stand in for auth/rate waits; only record wire work after the final gate."""
    probe = SimpleNamespace(checks=[], sent=[], after_wait_bytes=None)

    async def call(value, *, before_send=None):
        assert callable(before_send), "A coordinated manual broker needs the service dispatch guard"
        row = journal(service)["orders"][review_id]
        assert row["status"] == ("SUBMITTING" if action == "submit" else "CANCEL_SUBMITTING")
        if action == "submit":
            assert value["clientOrderId"] == row["client_id"]
            assert value["symbol"] == row["code"]
            assert value["price"] == row["limit"]
            assert value["quantity"] == str(row["quantity"])
        else:
            assert value == row["broker_id"]
            assert row["cancel_interactions"]
        probe.checks.append(before_send())
        assert probe.checks[-1] is True, "The freshly persisted, checked intent should initially be valid"
        await asyncio.sleep(0)
        if mutate:
            mutate()
        probe.after_wait_bytes = (service.directory / "manual-orders.json").read_bytes()
        probe.checks.append(before_send())
        if probe.checks[-1] is not True:
            raise OrderRejected("PRE_DISPATCH_REJECTED")
        probe.sent.append(deepcopy(value))
        return {"orderId": "broker-order" if action == "submit" else "cancel-order"}

    setattr(broker, action, AsyncMock(side_effect=call))
    return probe


@pytest.mark.asyncio
async def test_confirm_uses_latest_checked_snapshot_not_old_preview(tmp_path):
    context, broker, service, now = make_service(tmp_path)
    review_id = await preview_order(service, context)
    old_quote = journal(service)["orders"][review_id]["quote_at"]
    now[0] += timedelta(seconds=60)
    refresh_snapshot(broker, now[0])
    probe = guarded_broker_call(broker, service, review_id)

    result = await service.handle("실주문확인", context, review_id=review_id, confirmation="실제매수")

    assert (now[0] - instant(old_quote)).total_seconds() > 30
    assert result["status"] == "ACCEPTED"
    assert probe.checks == [True, True]
    assert len(probe.sent) == 1
    assert broker.snapshot.await_count == 2
    broker.submit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["preview_expiry", "quote_age", "book_age", "cash_age", "market_close", "clock_backwards"])
async def test_auth_wait_cannot_outlive_freshness_or_authorization(tmp_path, boundary):
    context, broker, service, now = make_service(tmp_path)
    review_id = await preview_order(service, context)
    if boundary == "preview_expiry":
        now[0] += timedelta(seconds=119)
    snapshot = refresh_snapshot(broker, now[0])
    if boundary in {"quote_age", "book_age", "cash_age"}:
        stamp = (now[0] - timedelta(seconds=29)).isoformat()
        if boundary == "quote_age":
            snapshot["prices"][0]["timestamp"] = stamp
        elif boundary == "book_age":
            snapshot["book"]["timestamp"] = stamp
        else:
            snapshot["cash_at"] = stamp
    if boundary == "market_close":
        day = snapshot["calendar"]["today"]
        session = day["integrated"]["regularMarket"]
        session["endTime"] = (now[0] + timedelta(seconds=1)).isoformat()
        session["singlePriceAuctionStartTime"] = session["endTime"]

    def advance():
        now[0] += timedelta(seconds=-1 if boundary == "clock_backwards" else 2)

    probe = guarded_broker_call(broker, service, review_id, mutate=advance)
    result = await service.handle("실주문확인", context, review_id=review_id, confirmation="실제매수")

    assert result["status"] == "REJECTED"
    assert journal(service)["orders"][review_id]["status"] == "REJECTED"
    assert probe.checks == [True, False]
    assert probe.sent == []
    # A definitive rejection must not be promoted back to a confirmable preview.
    again = await service.handle("실주문확인", context, review_id=review_id, confirmation="실제매수")
    assert again["status"] == "REJECTED"
    broker.submit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "disabled", "account", "owner_context", "channel_context", "configured_owner",
    "canonical_row_replaced", "ledger_mapping_replaced", "memory_quantity", "durable_limit",
    "other_unknown_order", "daily_budget",
])
async def test_final_submit_gate_rechecks_controls_identity_and_ledger(tmp_path, monkeypatch, change):
    context, broker, service, _ = make_service(tmp_path)
    capture = capture_ledger(service, monkeypatch)
    review_id = await preview_order(service, context)

    def mutate():
        orders = capture.data["orders"]
        row = orders[review_id]
        if change in {"disabled", "account"}:
            path = service.directory / "manual-live.json"
            controls = read_json(path)
            controls["enabled" if change == "disabled" else "account_fingerprint"] = (
                False if change == "disabled" else "b" * 64
            )
            write_private_json(path, controls)
        elif change == "owner_context":
            context["user_id"] = "1554000000000000099"
        elif change == "channel_context":
            context["channel_id"] = "1554000000000000099"
        elif change == "configured_owner":
            service.config["owner_user_id"] = "1554000000000000099"
        elif change == "canonical_row_replaced":
            orders[review_id] = deepcopy(row)
        elif change == "ledger_mapping_replaced":
            capture.data["orders"] = deepcopy(orders)
        elif change == "memory_quantity":
            row["quantity"] = 3
        elif change == "durable_limit":
            disk = journal(service)
            disk["orders"][review_id]["limit"] = "10010"
            write_private_json(service.directory / "manual-orders.json", disk)
        else:
            other = {
                **deepcopy(row), "id": "f" * 16, "client_id": "manual-" + "b" * 24,
                "request_id": "1554000000000000099",
                "status": "UNKNOWN" if change == "other_unknown_order" else "FILLED",
            }
            if change == "daily_budget":
                other["required"] = "2000000"
            orders[other["id"]] = other
            write_private_json(service.directory / "manual-orders.json", capture.data)

    probe = guarded_broker_call(broker, service, review_id, mutate=mutate)
    ledger_change = change in {
        "canonical_row_replaced", "ledger_mapping_replaced", "memory_quantity", "durable_limit",
        "other_unknown_order", "daily_budget",
    }
    if ledger_change:
        with pytest.raises(ValueError, match="^MANUAL_LEDGER_CHANGED$"):
            await service.handle("실주문확인", context, review_id=review_id, confirmation="실제매수")
        assert (service.directory / "manual-orders.json").read_bytes() == probe.after_wait_bytes
    else:
        result = await service.handle("실주문확인", context, review_id=review_id, confirmation="실제매수")
        assert result["status"] == "REJECTED"
    assert probe.checks == [True, False]
    assert probe.sent == []
    broker.submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_uses_latest_lookup_and_remains_available_after_disable(tmp_path):
    context, broker, service, now = make_service(tmp_path)
    review_id = await preview_order(service, context)
    guarded_broker_call(broker, service, review_id)
    assert (await service.handle("실주문확인", context, review_id=review_id, confirmation="실제매수"))["status"] == "ACCEPTED"
    now[0] += timedelta(minutes=5)
    await service.handle("실주문중지", context)
    assert read_json(service.directory / "manual-live.json")["enabled"] is False
    broker.lookup.reset_mock()
    probe = guarded_broker_call(broker, service, review_id, action="cancel")

    result = await service.handle("실주문취소", context, review_id=review_id, confirmation="잔량취소")

    assert result["status"] == "CANCEL_SENT"
    broker.lookup.assert_awaited_once_with("broker-order")
    assert journal(service)["orders"][review_id]["last_checked_at"] == now[0].isoformat()
    assert probe.checks == [True, True]
    assert probe.sent == ["broker-order"]
    broker.cancel.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "lookup_stale", "broker_id", "owner", "canonical_row_replaced", "ledger_mapping_replaced", "durable_broker_id",
])
async def test_cancel_final_gate_requires_fresh_lookup_and_unchanged_owned_order(tmp_path, monkeypatch, change):
    context, broker, service, now = make_service(tmp_path)
    capture = capture_ledger(service, monkeypatch)
    review_id = await preview_order(service, context)
    guarded_broker_call(broker, service, review_id)
    await service.handle("실주문확인", context, review_id=review_id, confirmation="실제매수")

    def mutate():
        row = capture.data["orders"][review_id]
        if change == "lookup_stale":
            now[0] += timedelta(seconds=31)
        elif change == "broker_id":
            row["broker_id"] = "different-order"
        elif change == "owner":
            row["owner"] = "1554000000000000099"
        elif change == "canonical_row_replaced":
            capture.data["orders"][review_id] = deepcopy(row)
        elif change == "ledger_mapping_replaced":
            capture.data["orders"] = deepcopy(capture.data["orders"])
        else:
            disk = journal(service)
            disk["orders"][review_id]["broker_id"] = "different-order"
            write_private_json(service.directory / "manual-orders.json", disk)

    probe = guarded_broker_call(broker, service, review_id, action="cancel", mutate=mutate)
    if change == "lookup_stale":
        result = await service.handle("실주문취소", context, review_id=review_id, confirmation="잔량취소")
        assert result["status"] == "CANCEL_REJECTED"
    else:
        with pytest.raises(ValueError, match="^MANUAL_LEDGER_CHANGED$"):
            await service.handle("실주문취소", context, review_id=review_id, confirmation="잔량취소")
        assert (service.directory / "manual-orders.json").read_bytes() == probe.after_wait_bytes
    assert probe.checks == [True, False]
    assert probe.sent == []
    broker.cancel.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["submit", "cancel"])
@pytest.mark.parametrize("outcome", ["accepted", "rejected", "uncertain"])
async def test_broker_response_cannot_overwrite_durable_changes_after_dispatch(tmp_path, action, outcome):
    context, broker, service, _ = make_service(tmp_path)
    review_id = await preview_order(service, context)
    if action == "cancel":
        guarded_broker_call(broker, service, review_id)
        await service.handle("실주문확인", context, review_id=review_id, confirmation="실제매수")
    probe = SimpleNamespace(after_response_bytes=None, checks=[])

    async def late_response(value, *, before_send=None):
        assert callable(before_send)
        probe.checks.append(before_send())
        await asyncio.sleep(0)
        probe.checks.append(before_send())
        assert probe.checks == [True, True]
        # An external reconciliation writes after the final check but before
        # the response. Even a definite broker response must preserve that file.
        disk = journal(service)
        row = disk["orders"][review_id]
        assert row["status"] == ("SUBMITTING" if action == "submit" else "CANCEL_SUBMITTING")
        row["status"] = "UNKNOWN" if action == "submit" else "CANCEL_UNKNOWN"
        row["blockers"] = ["External reconciliation in progress"]
        write_private_json(service.directory / "manual-orders.json", disk)
        probe.after_response_bytes = (service.directory / "manual-orders.json").read_bytes()
        if outcome == "rejected":
            raise OrderRejected("TEST_BROKER_REJECTED")
        if outcome == "uncertain":
            raise OrderUncertain("TEST_RESPONSE_LOST")
        return {"orderId": "broker-order" if action == "submit" else "cancel-order"}

    setattr(broker, action, AsyncMock(side_effect=late_response))
    command = "실주문확인" if action == "submit" else "실주문취소"
    confirmation = "실제매수" if action == "submit" else "잔량취소"
    with pytest.raises(ValueError, match="^MANUAL_LEDGER_CHANGED$"):
        await service.handle(command, context, review_id=review_id, confirmation=confirmation)

    assert probe.checks == [True, True]
    assert (service.directory / "manual-orders.json").read_bytes() == probe.after_response_bytes
    getattr(broker, action).assert_awaited_once()


@pytest.mark.asyncio
async def test_snapshot_wait_cannot_overwrite_changed_ledger_before_submitting_intent(tmp_path):
    context, broker, service, _ = make_service(tmp_path)
    review_id = await preview_order(service, context)
    probe = SimpleNamespace(external_bytes=None)

    async def snapshot_with_external_write(code):
        assert code == "005930"
        disk = journal(service)
        disk["orders"][review_id]["blockers"] = ["External reconciliation owns this review"]
        write_private_json(service.directory / "manual-orders.json", disk)
        probe.external_bytes = (service.directory / "manual-orders.json").read_bytes()
        return deepcopy(broker.snapshot.return_value)

    broker.snapshot.side_effect = snapshot_with_external_write
    with pytest.raises(ValueError, match="^MANUAL_LEDGER_CHANGED$"):
        await service.handle("실주문확인", context, review_id=review_id, confirmation="실제매수")

    assert probe.external_bytes is not None
    assert (service.directory / "manual-orders.json").read_bytes() == probe.external_bytes
    assert journal(service)["orders"][review_id]["status"] == "PREVIEW"
    broker.submit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["delete", "appear", "modify"])
async def test_ledger_save_preserves_external_file_presence_and_content(tmp_path, change):
    context, broker, service, _ = make_service(tmp_path)
    if change != "appear":
        await preview_order(service, context)
    path = service.directory / "manual-orders.json"
    with service.ledger() as (data, save):
        data["attempted_update"] = "must never overwrite an external change"
        if change == "delete":
            path.unlink()
            external_bytes = None
        elif change == "appear":
            assert not path.exists()
            write_private_json(path, {"mode": "HUMAN_CONFIRMED_LIVE", "orders": {}, "external_owner": True})
            external_bytes = path.read_bytes()
        else:
            disk = read_json(path)
            disk["external_owner"] = True
            write_private_json(path, disk)
            external_bytes = path.read_bytes()

        with pytest.raises(ValueError, match="^MANUAL_LEDGER_CHANGED$"):
            save()

    if external_bytes is None:
        assert not path.exists()
    else:
        assert path.read_bytes() == external_bytes
        assert "attempted_update" not in read_json(path)
    broker.submit.assert_not_awaited()


def test_ledger_compare_before_save_accepts_successive_own_writes(tmp_path):
    _, broker, service, _ = make_service(tmp_path)
    path = service.directory / "manual-orders.json"
    assert not path.exists()
    with service.ledger() as (data, save):
        save()
        assert read_json(path) == data
        data["revision"] = 1
        save()
        assert read_json(path)["revision"] == 1
        data["revision"] = 2
        save()
        assert read_json(path)["revision"] == 2
    broker.submit.assert_not_awaited()

