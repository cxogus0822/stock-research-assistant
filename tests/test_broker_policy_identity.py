"""Policy identity checks use only isolated files and synthetic broker transports."""

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import backend.app.broker_http as http_module
import backend.app.broker_runtime as runtime_module
from backend.app.broker_coordination import (
    BrokerCoordinator,
    CoordinationError,
    coordination_policy_identity,
    credential_fingerprint,
)
from backend.app.toss import BrokerError
from tests.test_broker_runtime import broker as broker
from tests.test_broker_runtime import config as config
from tests.test_broker_runtime import fake_os as fake_os


def test_policy_identity_normalizes_numbers_and_mapping_order():
    integer = coordination_policy_identity({"AUTH": 0, "READ": 1}, 0, 60)
    floating = coordination_policy_identity({"READ": 1.0, "AUTH": -0.0}, 0.0, 60.0)
    assert re.fullmatch(r"[a-f0-9]{64}", integer)
    assert integer == floating


@pytest.mark.parametrize("change", ["group", "global", "refresh", "revision"])
def test_each_policy_dimension_changes_identity(change):
    options = dict(group_intervals={"AUTH": 0, "READ": 1}, global_interval=0, refresh_margin=60,
                   protocol_revision="coordination-v2")
    expected = coordination_policy_identity(**options)
    if change == "group":
        options["group_intervals"]["READ"] = 2
    elif change == "global":
        options["global_interval"] = .4
    elif change == "refresh":
        options["refresh_margin"] = 61
    else:
        options["protocol_revision"] = "coordination-v3"
    assert coordination_policy_identity(**options) != expected


@pytest.mark.parametrize("field,value", [
    ("group_intervals", {}), ("group_intervals", {"AUTH": True}),
    ("group_intervals", {"AUTH": float("nan")}), ("group_intervals", {"AUTH": float("inf")}),
    ("group_intervals", {"AUTH": -1}), ("group_intervals", {"AUTH": 0, "BAD\nGROUP": 0}),
    ("global_interval", True), ("global_interval", float("nan")),
    ("global_interval", float("inf")), ("global_interval", -1),
    ("refresh_margin", True), ("refresh_margin", float("nan")),
    ("refresh_margin", float("inf")), ("refresh_margin", -1),
    ("protocol_revision", ""), ("protocol_revision", None), ("protocol_revision", True),
    ("protocol_revision", "bad\nrevision"), ("protocol_revision", "x" * 129),
])
def test_invalid_policy_values_are_rejected(field, value):
    options = dict(group_intervals={"AUTH": 0}, global_interval=0, refresh_margin=60,
                   protocol_revision="coordination-v2")
    options[field] = value
    with pytest.raises(CoordinationError, match="INVALID_COORDINATION_CONFIG"):
        coordination_policy_identity(**options)


@pytest.fixture
def coordinators(tmp_path):
    opened = []
    clock = [1000.0]
    issuer = AsyncMock(side_effect=lambda: httpx.Response(
        200, json={"access_token": "synthetic-token", "expires_in": 3600},
    ))
    fingerprint = credential_fingerprint("synthetic-client", "synthetic-secret")

    def make(**changes):
        options = dict(root=tmp_path / "coord", fingerprint=fingerprint, boot_id="synthetic-boot",
                       issuer=issuer, group_intervals={"AUTH": 0, "READ": 0, "ORDER": 0},
                       global_interval=0, refresh_margin=60, clock=lambda: clock[0],
                       protocol_revision="coordination-v2")
        options.update(changes)
        coordinator = BrokerCoordinator(**options)
        opened.append(coordinator)
        return coordinator

    yield SimpleNamespace(make=make, issuer=issuer, clock=clock,
                          deadline=lambda: clock[0] + 1,
                          token_path=tmp_path / "coord" / (fingerprint + ".token.json"),
                          rate_path=tmp_path / "coord" / (fingerprint + ".rate.json"))
    for coordinator in opened:
        coordinator.close()


async def token_from(coordinator, deadline, entry):
    if entry == "token":
        return await coordinator.get_token(deadline=deadline)
    async with coordinator.handshake_token(deadline=deadline) as token:
        return token


@pytest.mark.asyncio
async def test_semantically_equal_policy_reuses_cached_generation_without_auth(coordinators):
    first = coordinators.make()
    token = await first.get_token(deadline=coordinators.deadline())
    second = coordinators.make(group_intervals={"ORDER": 0.0, "READ": 0.0, "AUTH": 0.0},
                               global_interval=0.0, refresh_margin=60.0)
    assert (await second.get_token(deadline=coordinators.deadline())).generation == token.generation
    coordinators.issuer.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["refresh", "revision"])
@pytest.mark.parametrize("token_state", ["valid", "expired"])
@pytest.mark.parametrize("entry", ["token", "handshake"])
async def test_incompatible_policy_cannot_reuse_token_or_reauthenticate(coordinators, change, token_state, entry):
    first = coordinators.make()
    await first.get_token(deadline=coordinators.deadline())
    token_bytes = coordinators.token_path.read_bytes()
    rate_bytes = coordinators.rate_path.read_bytes()
    if token_state == "expired":
        coordinators.clock[0] += 3601
    changes = {"refresh_margin": 61} if change == "refresh" else {"protocol_revision": "coordination-v3"}

    with pytest.raises(CoordinationError, match="POLICY"):
        second = coordinators.make(**changes)
        await token_from(second, coordinators.deadline(), entry)

    coordinators.issuer.assert_awaited_once()
    assert coordinators.token_path.read_bytes() == token_bytes
    assert coordinators.rate_path.read_bytes() == rate_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "wrong_boot"])
async def test_cached_token_without_matching_rate_state_fails_closed(coordinators, damage):
    first = coordinators.make()
    await first.get_token(deadline=coordinators.deadline())
    token_bytes = coordinators.token_path.read_bytes()
    if damage == "missing":
        coordinators.rate_path.unlink()
        rate_bytes = None
    else:
        rate = json.loads(coordinators.rate_path.read_bytes())
        rate["boot_id"] = "other-boot"
        coordinators.rate_path.write_text(json.dumps(rate))
        rate_bytes = coordinators.rate_path.read_bytes()

    with pytest.raises(CoordinationError, match="POLICY|RATE"):
        await coordinators.make().get_token(deadline=coordinators.deadline())

    coordinators.issuer.assert_awaited_once()
    assert coordinators.token_path.read_bytes() == token_bytes
    assert (coordinators.rate_path.read_bytes() if coordinators.rate_path.exists() else None) == rate_bytes


@pytest.mark.parametrize("rules", ["static", "dynamic", "writes"])
def test_actual_routing_rules_change_routing_and_shared_identity(monkeypatch, rules):
    revision, shared = http_module.routing_revision(), http_module.shared_policy_identity()
    if rules == "static":
        monkeypatch.setattr(http_module, "_READS", {**http_module._READS, "synthetic/read": "ACCOUNT"})
        request = httpx.Request("GET", "https://openapi.tossinvest.com/api/v1/synthetic/read")
        expected_group = "ACCOUNT"
    elif rules == "dynamic":
        monkeypatch.setattr(http_module, "_DYNAMIC_READS", (
            *http_module._DYNAMIC_READS, (r"synthetic/[^/]+/read", "ACCOUNT"),
        ))
        request = httpx.Request("GET", "https://openapi.tossinvest.com/api/v1/synthetic/one/read")
        expected_group = "ACCOUNT"
    else:
        monkeypatch.setattr(http_module, "_WRITES", (*http_module._WRITES, r"synthetic/write"))
        request = httpx.Request("POST", "https://openapi.tossinvest.com/api/v1/synthetic/write")
        expected_group = "ORDER"
    assert http_module.routing_revision() != revision
    assert http_module.shared_policy_identity() != shared
    assert http_module.rate_group(request) == expected_group


@pytest.mark.parametrize("constant", ["GROUP_INTERVALS", "GLOBAL_INTERVAL", "REFRESH_MARGIN"])
def test_shared_policy_identity_reads_current_numeric_constants(monkeypatch, constant):
    expected = http_module.shared_policy_identity()
    value = getattr(http_module, constant)
    if constant == "GROUP_INTERVALS":
        value = {**value, "AUTH": value["AUTH"] + 1}
    else:
        value += 1
    monkeypatch.setattr(http_module, constant, value)
    assert http_module.shared_policy_identity() != expected


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["intervals", "global", "refresh", "routing"])
async def test_runtime_refuses_global_policy_changes_before_client_creation(
        tmp_path, config, fake_os, broker, monkeypatch, change):
    clients = []

    def factory(settings, **kwargs):
        client = runtime_module.TossClient(settings, transport=broker.transport(), **kwargs)
        clients.append(client)
        return client

    async with runtime_module.BrokerRuntime(tmp_path / "shared", config) as runtime:
        if change == "intervals":
            monkeypatch.setattr(http_module, "GROUP_INTERVALS", {**http_module.GROUP_INTERVALS, "AUTH": 1})
        elif change == "global":
            monkeypatch.setattr(http_module, "GLOBAL_INTERVAL", .1)
        elif change == "refresh":
            monkeypatch.setattr(http_module, "REFRESH_MARGIN", http_module.REFRESH_MARGIN + 1)
        else:
            monkeypatch.setattr(http_module, "_WRITES", (*http_module._WRITES, r"synthetic/write"))
        with pytest.raises(BrokerError, match="BINDING_CHANGED|POLICY_CHANGED"):
            async with runtime.session(config, client_factory=factory):
                pytest.fail("A runtime admitted a different global coordination policy")
        assert clients == []
        assert broker.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["intervals", "global", "refresh", "revision", "stored_hash"])
async def test_runtime_attests_actual_client_policy_before_authentication(
        tmp_path, config, fake_os, broker, change):
    clients = []

    def factory(settings, **kwargs):
        client = runtime_module.TossClient(settings, transport=broker.transport(), **kwargs)
        clients.append(client)
        coordinator = client._coordinated_http.coordinator
        if change == "intervals":
            coordinator.intervals["AUTH"] += 1
        elif change == "global":
            coordinator.global_interval += 1
        elif change == "refresh":
            coordinator.refresh_margin += 1
        elif change == "revision":
            coordinator.protocol_revision += ":changed"
        else:
            coordinator.policy = "f" * 64
        return client

    async with runtime_module.BrokerRuntime(tmp_path / "shared", config) as runtime:
        with pytest.raises(BrokerError, match="CLIENT_NOT_COORDINATED"):
            async with runtime.session(config, client_factory=factory):
                pytest.fail("A factory returned an incompatible concrete coordinator")
        assert broker.calls == []
        assert clients[0].http.is_closed
        assert clients[0]._coordinated_http._closed
        assert not runtime._sessions

