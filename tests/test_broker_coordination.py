"""Only fake issuer/transports and private temporary coordination directories."""
import asyncio
import fcntl
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from backend.app.broker_coordination import (
    BrokerCoordinator,
    CoordinationDeadline,
    CoordinationError,
    credential_fingerprint,
)

FP = credential_fingerprint("fake-client", "fake-secret")
URL = "https://openapi.tossinvest.com/api/v1/test"


@pytest.fixture
def factory(tmp_path):
    opened = []

    async def issuer():
        return httpx.Response(200, json={"access_token": "fake-token", "expires_in": 3600})

    def make(**overrides):
        options = dict(root=tmp_path / "coord", fingerprint=FP, boot_id="boot-test",
                       issuer=issuer, group_intervals={"AUTH": 0, "READ": 0, "ORDER": 0},
                       global_interval=0, refresh_margin=0)
        options.update(overrides)
        result = BrokerCoordinator(**options)
        opened.append(result)
        return result

    yield make
    for result in opened:
        result.close()


def deadline(seconds=2):
    return time.monotonic() + seconds


async def test_singleflight_and_private_cache(factory):
    count = 0

    async def issuer():
        nonlocal count
        count += 1
        await asyncio.sleep(0.03)
        return httpx.Response(200, json={"access_token": "secret-value", "expires_in": 3600})

    first, second = factory(issuer=issuer), factory(issuer=issuer)
    a, b = await asyncio.gather(first.get_token(deadline=deadline()), second.get_token(deadline=deadline()))
    assert count == 1 and a.generation == b.generation
    assert "secret-value" not in repr(a)
    assert stat.S_IMODE(first.root.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in first.root.iterdir())
    assert not list(first.root.glob("*.foreground-*"))


async def test_delayed_invalidation_preserves_new_generation(factory):
    c = factory()
    old = await c.get_token(deadline=deadline())
    late = asyncio.Event()

    async def delayed_401():
        await late.wait()
        return await c.invalidate_if_generation(old.generation, deadline=deadline())

    pending = asyncio.create_task(delayed_401())
    assert await c.invalidate_if_generation(old.generation, deadline=deadline())
    new = await c.get_token(deadline=deadline())
    late.set()
    assert not await pending
    assert new.generation != old.generation
    assert (await c.get_token(deadline=deadline())).generation == new.generation


async def test_boot_change_discards_monotonic_cache(factory):
    first = await factory().get_token(deadline=deadline())
    second = await factory(boot_id="new-boot").get_token(deadline=deadline())
    assert first.generation != second.generation


async def test_post_gate_after_permit_and_never_retry(factory):
    c = factory(global_interval=0.08)
    await c.get_token(deadline=deadline())
    allowed, calls = True, []

    async def send(request):
        calls.append(request)
        return httpx.Response(503)

    request = httpx.Request("POST", URL)
    task = asyncio.create_task(c.send_once(request, send, group="ORDER", deadline=deadline(),
                                          before_send=lambda: allowed))
    await asyncio.sleep(0.02)
    allowed = False
    with pytest.raises(CoordinationError, match="PRE_DISPATCH_REJECTED"):
        await task
    assert calls == [] and not request.extensions.get("broker_dispatched")
    allowed = True
    response = await c.send_once(request, send, group="ORDER", deadline=deadline(),
                                 before_send=lambda: allowed)
    assert response.status_code == 503 and len(calls) == 1
    with pytest.raises(CoordinationError, match="ALREADY_DISPATCHED"):
        await c.send_once(request, send, group="ORDER", deadline=deadline(), before_send=lambda: True)
    assert len(calls) == 1


@pytest.mark.parametrize("auth", [True, False])
async def test_new_foreground_marker_before_raw_send_yields_without_dispatch(factory, monkeypatch, auth):
    calls = []

    async def issuer():
        calls.append("auth")
        return httpx.Response(200, json={"access_token": "fake-token", "expires_in": 3600})

    async def send(request):
        calls.append("request")
        return httpx.Response(200)

    c = factory(issuer=issuer)
    if not auth:
        await c.get_token(deadline=deadline())
        calls.clear()
    release, started = asyncio.Event(), asyncio.Event()
    holders = []
    original = c._exchange

    async def foreground():
        async with c.foreground_operation(deadline=deadline()):
            started.set()
            await release.wait()

    async def intercept(callback, expires):
        if not holders:
            holders.append(asyncio.create_task(foreground()))
            await started.wait()
        return await original(callback, expires)

    monkeypatch.setattr(c, "_exchange", intercept)
    operation = (c.get_token(deadline=deadline(), priority="background") if auth else
                 c.send_once(httpx.Request("GET", URL), send, group="READ",
                             deadline=deadline(), priority="background"))
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.sleep(0.03)
        assert calls == [] and not task.done()
        release.set()
        await asyncio.wait_for(task, timeout=1)
        assert calls == ["auth" if auth else "request"]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, *holders, return_exceptions=True)


async def test_final_gate_inside_exchange_callback(factory, monkeypatch):
    c = factory()
    await c.get_token(deadline=deadline())
    allowed, calls = True, []
    original = c._exchange

    async def revoke_before_callback(callback, expires):
        nonlocal allowed
        allowed = False
        await asyncio.sleep(0)
        return await original(callback, expires)

    async def send(request):
        calls.append(request)
        return httpx.Response(200)

    monkeypatch.setattr(c, "_exchange", revoke_before_callback)
    request = httpx.Request("POST", URL)
    with pytest.raises(CoordinationError, match="PRE_DISPATCH_REJECTED"):
        await c.send_once(request, send, group="ORDER", deadline=deadline(), before_send=lambda: allowed)
    assert calls == [] and not request.extensions.get("broker_dispatched")


async def test_concurrent_reuse_of_post_request_dispatches_once(factory):
    c, calls = factory(), []

    async def send(request):
        calls.append(request)
        await asyncio.sleep(0.03)
        return httpx.Response(200)

    request = httpx.Request("POST", URL)

    async def attempt():
        return await c.send_once(request, send, group="ORDER", deadline=deadline(), before_send=lambda: True)

    results = await asyncio.gather(attempt(), attempt(), return_exceptions=True)
    assert len(calls) == 1
    assert sum(isinstance(result, httpx.Response) for result in results) == 1
    errors = [result for result in results if isinstance(result, CoordinationError)]
    assert len(errors) == 1 and "ALREADY_DISPATCHED" in str(errors[0])


async def test_request_policy_denies_before_auth(factory):
    calls = []

    async def issuer():
        calls.append("auth")
        raise AssertionError

    async def send(_):
        calls.append("send")
        raise AssertionError

    c = factory(issuer=issuer)
    with pytest.raises(CoordinationError, match="POST_REQUIRES"):
        await c.send_once(httpx.Request("POST", URL), send, group="ORDER", deadline=deadline())
    with pytest.raises(CoordinationError, match="NOT_ALLOWED"):
        await c.send_once(httpx.Request("GET", "https://example.test/api/v1/x"), send, group="READ", deadline=deadline())
    assert calls == []


async def test_401_invalidates_without_retry(factory):
    c, calls = factory(), []
    old = await c.get_token(deadline=deadline())

    async def send(request):
        calls.append(request)
        return httpx.Response(401)

    request = httpx.Request("GET", URL)
    result = await c.send_once(request, send, group="READ", deadline=deadline())
    assert result.status_code == 401 and len(calls) == 1
    assert request.extensions["broker_token_generation"] == old.generation
    assert (await c.get_token(deadline=deadline())).generation != old.generation


async def test_429_group_cooldown_persists_without_retry(factory):
    c, other, calls = factory(), factory(), []

    async def send(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "1", "X-RateLimit-Reset": "2",
                                            "X-RateLimit-Remaining": "0"})

    await c.send_once(httpx.Request("GET", URL), send, group="READ", deadline=deadline())
    with pytest.raises(CoordinationDeadline):
        await other.send_once(httpx.Request("GET", URL), send, group="READ", deadline=deadline(0.05))
    assert len(calls) == 1
    await other.send_once(httpx.Request("POST", URL), send, group="ORDER", deadline=deadline(), before_send=lambda: True)
    assert len(calls) == 2


async def test_incompatible_rate_policy_fails_closed(factory):
    c = factory()
    await c.get_token(deadline=deadline())
    other = factory(global_interval=0.01)

    async def send(_):
        raise AssertionError("must not dispatch")

    with pytest.raises(CoordinationError, match="POLICY"):
        await other.send_once(httpx.Request("GET", URL), send, group="READ", deadline=deadline())


async def test_concurrent_foreground_lifetimes_and_cancellation(factory):
    c = factory()
    started, release = [asyncio.Event(), asyncio.Event()], [asyncio.Event(), asyncio.Event()]

    async def hold(index):
        async with c.foreground_operation(deadline=deadline()):
            started[index].set()
            await release[index].wait()

    holders = [asyncio.create_task(hold(i)) for i in range(2)]
    background = None
    try:
        await asyncio.gather(*(event.wait() for event in started))
        background = asyncio.create_task(c.get_token(deadline=deadline(), priority="background"))
        await asyncio.sleep(0.03)
        assert not background.done()
        holders[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await holders[0]
        await asyncio.sleep(0.03)
        assert not background.done()
        assert len(list(c.root.glob("*.foreground-*"))) == 1
        release[1].set()
        await holders[1]
        await background
        assert not list(c.root.glob("*.foreground-*"))
    finally:
        for task in [*holders, background]:
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(t for t in [*holders, background] if t is not None), return_exceptions=True)


async def test_foreground_deadline_cleans_marker(factory):
    c = factory()
    with pytest.raises(CoordinationDeadline):
        async with c.foreground_operation(deadline=deadline(0.03)):
            await asyncio.sleep(1)
    assert not list(c.root.glob("*.foreground-*"))
    await c.get_token(deadline=deadline(), priority="background")


async def test_background_releases_token_lock_for_foreground(factory, monkeypatch):
    from contextlib import asynccontextmanager
    c = factory()
    await c.get_token(deadline=deadline())
    external = c._open(c._name("dispatch.lock"), create=True)
    fcntl.flock(external, fcntl.LOCK_EX | fcntl.LOCK_NB)
    reached_dispatch, original = asyncio.Event(), c._lock

    @asynccontextmanager
    async def tracked(suffix, *, deadline, priority):
        if suffix == "dispatch.lock" and priority == "background":
            reached_dispatch.set()
        async with original(suffix, deadline=deadline, priority=priority):
            yield

    async def send(_):
        return httpx.Response(200)

    monkeypatch.setattr(c, "_lock", tracked)
    background = asyncio.create_task(c.send_once(httpx.Request("GET", URL), send,
                                    group="READ", deadline=deadline(), priority="background"))
    try:
        await reached_dispatch.wait()
        await asyncio.wait_for(c.get_token(deadline=deadline()), timeout=0.5)
        fcntl.flock(external, fcntl.LOCK_UN)
        assert (await background).status_code == 200
    finally:
        os.close(external)
        if not background.done():
            background.cancel()
        await asyncio.gather(background, return_exceptions=True)


async def test_expiry_during_permit_wait_refreshes_before_send(factory):
    now, issued = [1.0], []

    async def issuer():
        issued.append(len(issued) + 1)
        return httpx.Response(200, json={"access_token": f"fake-{len(issued)}",
                                        "expires_in": 0.1 if len(issued) == 1 else 100})

    c = factory(clock=lambda: now[0], issuer=issuer)
    await c.get_token(deadline=3.0)
    state = c._rate()
    state["global_next"] = 1.2
    c._write("rate.json", state)
    sent = []

    async def send(request):
        sent.append(request.headers["Authorization"])
        return httpx.Response(200)

    task = asyncio.create_task(c.send_once(httpx.Request("GET", URL), send, group="READ", deadline=3.0))
    await asyncio.sleep(0.03)
    now[0] = 1.2
    await asyncio.wait_for(task, timeout=1)
    assert len(issued) == 2 and sent == ["Bearer fake-2"]


async def test_cancelled_dispatch_is_uncertain_and_releases_locks(factory):
    c, entered, calls = factory(), asyncio.Event(), []

    async def send(request):
        calls.append(request)
        entered.set()
        await asyncio.Event().wait()

    request = httpx.Request("POST", URL)
    task = asyncio.create_task(c.send_once(request, send, group="ORDER", deadline=deadline(), before_send=lambda: True))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert request.extensions["broker_dispatched"] and len(calls) == 1
    assert not list(c.root.glob("*.foreground-*"))
    await c.get_token(deadline=deadline())
    with pytest.raises(CoordinationError, match="ALREADY_DISPATCHED"):
        await c.send_once(request, send, group="ORDER", deadline=deadline(), before_send=lambda: True)


async def test_cancelled_lock_wait_cleans_marker(factory):
    c = factory()
    fd = c._open(c._name("token.lock"), create=True)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    task = asyncio.create_task(c.get_token(deadline=deadline()))
    try:
        await asyncio.sleep(0.03)
        assert list(c.root.glob("*.foreground-*"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not list(c.root.glob("*.foreground-*"))
    finally:
        os.close(fd)
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    await c.get_token(deadline=deadline(), priority="background")


async def test_symlinks_and_insecure_directory_fail_closed(factory, tmp_path):
    bad = tmp_path / "bad"
    bad.mkdir(mode=0o755)
    with pytest.raises(CoordinationError, match="UNSAFE_COORDINATION_DIRECTORY"):
        factory(root=bad)
    c = factory()
    target = tmp_path / "unrelated"
    target.write_text("unchanged")
    (c.root / f"{FP}.token.json").symlink_to(target)
    with pytest.raises(CoordinationError, match="UNSAFE_COORDINATION_FILE"):
        await c.get_token(deadline=deadline())
    assert target.read_text() == "unchanged"


def test_real_subprocess_singleflight(tmp_path):
    script = '''
import asyncio, os, sys, time
import httpx
from backend.app.broker_coordination import BrokerCoordinator, credential_fingerprint
async def issuer():
    fd = os.open(sys.argv[2], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, b"x")
    finally:
        os.close(fd)
    await asyncio.sleep(0.1)
    return httpx.Response(200, json={"access_token": "fake-child", "expires_in": 3600})
async def main():
    with BrokerCoordinator(sys.argv[1], fingerprint=credential_fingerprint("fake-client", "fake-secret"),
            boot_id="boot-test", issuer=issuer, group_intervals={"AUTH": 0, "READ": 0, "ORDER": 0},
            global_interval=0, refresh_margin=0) as c:
        token = await c.get_token(deadline=time.monotonic() + 5)
        print(token.generation)
asyncio.run(main())
'''
    root, count = tmp_path / "process-coord", tmp_path / "fake-issue-count"
    command = [sys.executable, "-B", "-c", script, str(root), str(count)]
    processes = [subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
    try:
        results = [process.communicate(timeout=10) for process in processes]
        assert all(process.returncode == 0 for process in processes), results
        assert results[0][0].strip() == results[1][0].strip()
        assert len(results[0][0].strip()) == 32
        assert count.read_bytes() == b"x"
        assert not list(root.glob("*.foreground-*"))
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2)


@pytest.mark.parametrize("value", ["", "한글-token", "line\nbreak", "token;bad", "="])
async def test_invalid_bearer_token_never_reaches_request(factory, value):
    calls = []

    async def issuer():
        return httpx.Response(200, json={"access_token": value, "expires_in": 3600})

    async def send(request):
        calls.append(request)
        return httpx.Response(200)

    c = factory(issuer=issuer)
    request = httpx.Request("POST", URL)
    with pytest.raises(CoordinationError, match="INVALID_BROKER_AUTH_RESPONSE"):
        await c.send_once(request, send, group="ORDER", deadline=deadline(), before_send=lambda: True)
    assert calls == [] and not request.extensions.get("broker_dispatched")
