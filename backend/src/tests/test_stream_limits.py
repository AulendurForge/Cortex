"""Stream limits with a real Redis on the disposable stack and simulated outages."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from src.middleware import ratelimit as limits


def configure(monkeypatch, redis):
    monkeypatch.setattr(limits, "_get_redis", lambda: redis)
    monkeypatch.setattr(limits, "get_settings", lambda: SimpleNamespace(
        CONCURRENCY_LIMIT_ENABLED=True, MAX_CONCURRENT_STREAMS_PER_ID=2))


@pytest.mark.asyncio
async def test_untracked_stream_does_not_release_another_slot(monkeypatch):
    redis = AsyncMock()
    redis.eval.side_effect = ConnectionError()
    configure(monkeypatch, redis)
    slot = await limits.acquire_stream_slot("offline")
    assert slot is not None
    await limits.release_stream_slot(slot)
    redis.zrem.assert_not_called()


@pytest.mark.integration
@pytest.mark.skipif(os.getenv("CORTEX_TEST_ISOLATED") != "1" or not os.getenv("REDIS_URL"),
                    reason="requires isolated Redis")
@pytest.mark.asyncio
async def test_concurrent_streams_expiry_and_recovery(monkeypatch):
    name = "test-" + uuid4().hex
    async with Redis.from_url(os.environ["REDIS_URL"]) as redis:
        configure(monkeypatch, redis)
        slots = []
        try:
            results = await asyncio.gather(*(limits.acquire_stream_slot(name, ttl_sec=2) for _ in range(12)))
            slots.extend(slot for slot in results if slot is not None)
            assert len(slots) == 2
            key = slots[0].key
            await asyncio.sleep(2.2)
            assert await redis.zcard(key) == 2  # Both long streams renewed.
            await redis.delete(key)  # Simulate loss of state while streams remain open.
            replacement = await limits.acquire_stream_slot(name, ttl_sec=2)
            assert replacement is not None
            slots.append(replacement)
            await limits.release_stream_slot(slots[0])
            assert await redis.zcard(key) == 1
            assert await redis.zscore(key, replacement.member) is not None
        finally:
            for slot in slots:
                await limits.release_stream_slot(slot)
        assert not await redis.exists(key)
