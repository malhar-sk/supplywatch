"""One definition of "today" for the whole app.

The scheduler runs in UTC, so snapshot dates, trend windows and backfills
use the UTC calendar date. The stdlib local-date call would use the host's date,
which differs from UTC for part of every day outside UTC.
"""

from __future__ import annotations

from datetime import date, datetime, timezone


def utc_today() -> date:
    return datetime.now(timezone.utc).date()
