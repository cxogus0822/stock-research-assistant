import asyncio

import httpx
import pytest

from backend.app import noise_actions_collection as collection
from tests.test_noise_actions_collection import DAY, setup


@pytest.mark.asyncio
async def test_total_capture_budget_stops_next_body_before_sink(monkeypatch):
    transport, requests, derived, expected, _ = setup(monkeypatch)
    monkeypatch.setattr(collection, 'MAX_TOTAL_BYTES', len(expected[0][0]) + 1)
    saved = []

    async def sink(item):
        saved.append(item)

    with pytest.raises(collection.ActionsCollectionError, match='_SIZE$'):
        await collection.collect_target_actions(day=DAY, transport=transport, on_capture=sink)
    assert len(requests) == 2 and len(saved) == 1 and not derived and transport.closed


@pytest.mark.asyncio
@pytest.mark.parametrize('stall', ['body', 'sink'])
async def test_overall_monotonic_deadline_cancels_awaited_body_or_sink(monkeypatch, stall):
    started = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.append('body')
            await asyncio.Event().wait()
            yield b'unreachable'

    def alter(index, request, response, clock):
        if stall == 'body':
            return httpx.Response(200, headers=response.headers, stream=Body())
        return response

    transport, requests, derived, _, _ = setup(monkeypatch, alter=alter)
    monkeypatch.setattr(collection, 'MAX_DURATION_SECONDS', 0.2)

    async def sink(item):
        started.append('sink')
        await asyncio.Event().wait()

    with pytest.raises(TimeoutError):
        await collection.collect_target_actions(day=DAY, transport=transport, on_capture=sink)
    assert started == [stall] and len(requests) == 1 and not derived and transport.closed
