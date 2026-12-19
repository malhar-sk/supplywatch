"""Minimal in-process TTL cache for free-API responses.

Deliberately not Redis or any external service: the daily snapshot job is
meant to run ~once/day, so real call volume is already small. The actual
problem this solves is redundant calls during testing, backfills, and
manual reruns within the same process/day -- a plain dict with timestamps
is the whole fix, with zero new infrastructure or moving parts.

Scope: process-local only. It does not persist across restarts and is not
shared between processes -- that's a deliberate simplicity tradeoff, not
an oversight, given the actual call volume this needs to absorb.
"""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Callable, Coroutine, TypeVar

T = TypeVar("T")

_store: dict[str, tuple[float, Any]] = {}

# Single-flight: one in-flight fetch per key. Other callers for the same key
# wait for that fetch instead of starting their own (no thundering herd when
# the snapshot job, guest job and pipeline miss the same key together).
_inflight: dict[str, asyncio.Future] = {}

# +/-10% random jitter on each TTL, so entries written together do not all
# expire together and refetch in one burst.
TTL_JITTER_FRACTION = 0.10

DEFAULT_TTL_SECONDS = 6 * 60 * 60  # 6 hours: shorter than a day so a genuinely
                                    # new signal during the day isn't hidden
                                    # for a full 24h, but long enough to absorb
                                    # repeated calls within one test/backfill run


def get(key: str) -> Any | None:
    entry = _store.get(key)
    if entry is None:
        return None
    expires_at, value = entry
    if time.monotonic() >= expires_at:
        _store.pop(key, None)
        return None
    return value


def set(key: str, value: Any, ttl_seconds: float = DEFAULT_TTL_SECONDS) -> None:
    _store[key] = (time.monotonic() + ttl_seconds, value)


def clear() -> None:
    """Test-only escape hatch -- production code never needs this."""
    _store.clear()
    _inflight.clear()


def _jittered(ttl_seconds: float) -> float:
    return ttl_seconds * random.uniform(1 - TTL_JITTER_FRACTION, 1 + TTL_JITTER_FRACTION)


async def cached_call(key: str, fn: Callable[[], Coroutine[Any, Any, T]], ttl_seconds: float = DEFAULT_TTL_SECONDS) -> T:
    """Await `fn()` and cache the result under `key`, or return the cached
    value if still fresh. `fn` is only called on a miss, and only once at a
    time per key: concurrent callers share the in-flight call's result (or
    its exception). Failures are never cached, and stale values are never
    served -- a stale value would hide a failed source from scoring."""
    cached = get(key)
    if cached is not None:
        return cached

    pending = _inflight.get(key)
    if pending is not None and pending.get_loop() is asyncio.get_running_loop():
        return await asyncio.shield(pending)

    future: asyncio.Future = asyncio.get_running_loop().create_future()
    _inflight[key] = future
    try:
        value = await fn()
    except asyncio.CancelledError:
        future.cancel()
        raise
    except Exception as exc:
        future.set_exception(exc)
        future.exception()  # mark retrieved, so no "never retrieved" warning when nobody waits
        raise
    else:
        set(key, value, _jittered(ttl_seconds))
        future.set_result(value)
        return value
    finally:
        if _inflight.get(key) is future:
            del _inflight[key]
