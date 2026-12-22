import time
import asyncio
from contextlib import suppress
from dataclasses import dataclass
from uuid import uuid4
from fastapi import Request
from fastapi.responses import JSONResponse
from ..config import get_settings
from prometheus_client import Counter


def _get_redis():
    try:
        from ..main import redis as _r  # type: ignore
        return _r
    except Exception:
        return None

async def check_rate_limit(request: Request):
    settings = get_settings()
    if not settings.RATE_LIMIT_ENABLED:
        return None
    redis = _get_redis()
    if redis is None:
        return None

    # Identify caller by API key prefix or client IP
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer ") and len(auth.split(" ", 1)[1]) >= 8:
        identifier = auth.split(" ", 1)[1][:8]
    else:
        identifier = request.client.host if request.client else "unknown"

    now_sec = int(time.time())
    key = f"rl:{identifier}:{now_sec}"
    try:
        # Optional sliding-window limiter
        if settings.RATE_LIMIT_WINDOW_SEC and settings.RATE_LIMIT_MAX_REQUESTS:
            now_ms = int(time.time() * 1000)
            window_ms = settings.RATE_LIMIT_WINDOW_SEC * 1000
            zkey = f"rl:sw:{identifier}"
            # remove old entries
            await redis.zremrangebyscore(zkey, 0, now_ms - window_ms)
            # count within window
            count = await redis.zcard(zkey)
            if count is not None and int(count) >= int(settings.RATE_LIMIT_MAX_REQUESTS):
                RL_BLOCKED.labels(type="window").inc()
                return JSONResponse(status_code=429, content={"error": "rate limit exceeded (window)"})
            # add current request, member unique by ns
            member = str(time.time_ns())
            await redis.zadd(zkey, {member: now_ms})
            # ensure key expires slightly after window
            await redis.expire(zkey, settings.RATE_LIMIT_WINDOW_SEC * 2)

        current = await redis.incr(key)
        if current == 1:
            # first hit this second, set short TTL
            await redis.expire(key, 2)
        allowed = settings.RATE_LIMIT_RPS + settings.RATE_LIMIT_BURST
        if current > allowed:
            RL_BLOCKED.labels(type="bucket").inc()
            return JSONResponse(status_code=429, content={"error": "rate limit exceeded"})
        RL_ALLOWED.inc()
    except Exception:
        # fail-open on Redis issues
        return None

    return None


# Each stream has its own expiring member. A delayed close must never
# decrement a newer request's slot after the original lease has expired.
_CLAIM = """
local stamp = redis.call('TIME')
local now = stamp[1] * 1000 + math.floor(stamp[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
redis.call('ZADD', KEYS[1], now + ARGV[2], ARGV[3])
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return 1
"""
_RENEW = """
if not redis.call('ZSCORE', KEYS[1], ARGV[2]) then return 0 end
local stamp = redis.call('TIME')
local now = stamp[1] * 1000 + math.floor(stamp[2] / 1000)
redis.call('ZADD', KEYS[1], now + ARGV[1], ARGV[2])
redis.call('PEXPIRE', KEYS[1], ARGV[1])
return 1
"""


@dataclass
class StreamSlot:
    key: str
    member: str
    heartbeat: asyncio.Task | None = None


async def _renew(redis, slot: StreamSlot, ttl_ms: int):
    while True:
        await asyncio.sleep(ttl_ms / 3000)
        try:
            if not await redis.eval(_RENEW, 1, slot.key, ttl_ms, slot.member):
                return
        except Exception:
            # Preserve the gateway's fail-open behavior during a Redis outage.
            continue


async def acquire_stream_slot(identifier: str, ttl_sec: int = 300) -> StreamSlot | None:
    """Return None only for a rejected request. Untracked requests have no heartbeat."""
    settings = get_settings()
    redis = _get_redis()
    slot = StreamSlot(f"rl:streams:{identifier}", uuid4().hex)
    if not settings.CONCURRENCY_LIMIT_ENABLED or redis is None:
        return slot
    ttl_ms = int(ttl_sec * 1000)
    try:
        if not await redis.eval(_CLAIM, 1, slot.key, settings.MAX_CONCURRENT_STREAMS_PER_ID, ttl_ms, slot.member):
            return None
    except Exception:
        return slot
    slot.heartbeat = asyncio.create_task(_renew(redis, slot, ttl_ms))
    return slot


async def release_stream_slot(slot: StreamSlot):
    if slot.heartbeat is None:
        return
    slot.heartbeat.cancel()
    with suppress(asyncio.CancelledError):
        await slot.heartbeat
    redis = _get_redis()
    if redis is not None:
        with suppress(Exception):
            await redis.zrem(slot.key, slot.member)


# Prometheus counters
RL_BLOCKED = Counter("gateway_ratelimit_blocked_total", "Requests blocked by rate limiter", ["type"]) 
RL_ALLOWED = Counter("gateway_ratelimit_allowed_total", "Requests allowed by rate limiter") 
