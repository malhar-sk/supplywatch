"""Task 2 source hardening: at most 4 outbound fetches at once, and one
bounded retry in the snapshot job's per-source runner (nowhere else)."""

import asyncio
from unittest.mock import patch

import pytest

from core.limits import MAX_CONCURRENT_FETCHES, fetch_slot
from ingest.base import SourceUnavailable
from signals.models import MaterialSignal
from snapshot import jobs as snapshot_jobs


def test_fetch_cap_is_four():
    assert MAX_CONCURRENT_FETCHES == 4


def test_no_more_than_four_fetches_run_at_once():
    state = {"now": 0, "peak": 0}

    async def _fetch():
        async with fetch_slot():
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            await asyncio.sleep(0.01)
            state["now"] -= 1

    async def _run():
        await asyncio.gather(*(_fetch() for _ in range(20)))

    asyncio.run(_run())
    assert state["peak"] == 4


def test_fetch_slot_works_across_separate_event_loops():
    async def _use():
        async with fetch_slot():
            return True

    assert asyncio.run(_use()) and asyncio.run(_use())


class _Flaky:
    source_name = "flaky"
    calls = 0
    fail_times = 1

    def __init__(self, material):
        self.material = material

    async def fetch(self):
        type(self).calls += 1
        if type(self).calls <= type(self).fail_times:
            raise SourceUnavailable("down")
        return {"ok": True}

    async def normalize(self, raw):
        return MaterialSignal(material=self.material, source="usgs", price_delta=1.0)


@pytest.fixture(autouse=True)
def _no_retry_wait():
    with patch.object(snapshot_jobs, "RETRY_DELAY_SECONDS", 0):
        yield


def test_one_failure_is_retried_once_and_recovers():
    _Flaky.calls, _Flaky.fail_times = 0, 1
    signal = asyncio.run(snapshot_jobs._run_one_ingestor(_Flaky, "Cobalt"))
    assert signal is not None
    assert _Flaky.calls == 2


def test_retry_is_bounded_to_one():
    _Flaky.calls, _Flaky.fail_times = 0, 99
    assert asyncio.run(snapshot_jobs._run_one_ingestor(_Flaky, "Cobalt")) is None
    assert _Flaky.calls == 2
