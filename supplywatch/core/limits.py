"""Cap on concurrent outbound source fetches.

A slow source must not pile up open requests (Little's law): with ~8
materials x 3 sources fired at once, a stall would hold ~24 connections.
At most MAX_CONCURRENT_FETCHES ingestor fetches run at the same time; the
rest wait for a slot. Per-request timeouts stay in the ingestors.

One semaphore per running event loop, because an asyncio.Semaphore must not
be shared across loops (tests and scripts call asyncio.run more than once).
"""

from __future__ import annotations

import asyncio
import weakref

MAX_CONCURRENT_FETCHES = 4

_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def fetch_slot() -> asyncio.Semaphore:
    """The fetch semaphore for the running loop (created on first use)."""
    loop = asyncio.get_running_loop()
    sem = _semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(MAX_CONCURRENT_FETCHES)
        _semaphores[loop] = sem
    return sem
