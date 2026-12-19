"""Cache correctness (Part 1, Pareto item #3): a cached call must not
re-invoke its function while fresh, and must expire correctly."""

import asyncio

from core.cache import cached_call, clear, get, set


def test_cached_call_only_invokes_function_once_while_fresh():
    clear()
    calls = {"count": 0}

    async def _fn():
        calls["count"] += 1
        return "value"

    async def _run():
        first = await cached_call("k", _fn, ttl_seconds=60)
        second = await cached_call("k", _fn, ttl_seconds=60)
        return first, second

    first, second = asyncio.run(_run())
    assert first == second == "value"
    assert calls["count"] == 1


def test_cached_call_reinvokes_after_expiry():
    clear()
    calls = {"count": 0}

    async def _fn():
        calls["count"] += 1
        return calls["count"]

    async def _run():
        first = await cached_call("k2", _fn, ttl_seconds=0)  # expires immediately
        second = await cached_call("k2", _fn, ttl_seconds=0)
        return first, second

    first, second = asyncio.run(_run())
    assert first == 1
    assert second == 2  # re-invoked, not served stale


def test_different_keys_do_not_collide():
    clear()
    set("a", "value-a")
    set("b", "value-b")
    assert get("a") == "value-a"
    assert get("b") == "value-b"


def test_concurrent_misses_share_one_in_flight_call():
    """Single-flight: ten callers missing the same key at once trigger one
    fetch, and all get its value."""
    clear()
    calls = {"count": 0}

    async def _fn():
        calls["count"] += 1
        await asyncio.sleep(0.01)
        return "value"

    async def _run():
        return await asyncio.gather(*(cached_call("sf", _fn, ttl_seconds=60) for _ in range(10)))

    assert asyncio.run(_run()) == ["value"] * 10
    assert calls["count"] == 1


def test_concurrent_callers_share_a_failure_and_it_is_not_cached():
    clear()
    calls = {"count": 0}

    async def _fail():
        calls["count"] += 1
        await asyncio.sleep(0.01)
        raise RuntimeError("source down")

    async def _ok():
        return "recovered"

    async def _run():
        results = await asyncio.gather(*(cached_call("sf2", _fail, ttl_seconds=60) for _ in range(5)),
                                       return_exceptions=True)
        after = await cached_call("sf2", _ok, ttl_seconds=60)
        return results, after

    results, after = asyncio.run(_run())
    assert calls["count"] == 1
    assert all(isinstance(r, RuntimeError) for r in results)
    assert after == "recovered"


def test_ttl_has_plus_minus_ten_percent_jitter():
    from core import cache

    clear()
    ttls = []
    real_set = cache.set
    with __import__("unittest.mock").mock.patch.object(cache, "set", side_effect=lambda k, v, t: ttls.append(t) or real_set(k, v, t)):
        async def _fn():
            return 1

        async def _run():
            for i in range(200):
                await cached_call(f"j{i}", _fn, ttl_seconds=100)

        asyncio.run(_run())
    assert all(90 <= t <= 110 for t in ttls)
    assert len({round(t, 6) for t in ttls}) > 1  # actually varies
    clear()
