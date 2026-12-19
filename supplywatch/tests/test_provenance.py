"""Task 3: snapshots record when, from which sources, under which rules and
with what evidence; dates are UTC dates. Offline, no database."""

import re
from datetime import datetime, timezone
from pathlib import Path

from core.clock import utc_today
from signals.models import MaterialSignal
from snapshot.jobs import collect_evidence, source_status

APP_ROOT = Path(__file__).resolve().parents[1]

STORY = {"title": "Gallium export controls widen", "link": "https://example.com/a",
         "publisher": "Reuters", "published": "2026-12-18T11:00:00+00:00"}


def _signals():
    return [
        MaterialSignal(material="Gallium", source="usgs", price_delta=14,
                       metadata={"fetched_at": "2026-12-19T06:00:00+00:00"}),
        MaterialSignal(material="Gallium", source="sanctions", export_mentions=3,
                       metadata={"fetched_at": "2026-12-19T06:00:01+00:00", "evidence": [STORY]}),
        MaterialSignal(material="Gallium", source="comtrade", trade_hhi=8500),
    ]


def test_source_status_lists_every_expected_source():
    assert source_status(_signals()) == {
        "usgs": {"status": "ok", "fetched_at": "2026-12-19T06:00:00+00:00"},
        "comtrade": {"status": "ok", "fetched_at": None},
        "sanctions": {"status": "ok", "fetched_at": "2026-12-19T06:00:01+00:00"},
    }
    assert source_status(_signals()[:1])["sanctions"] == {"status": "missing", "fetched_at": None}


def test_evidence_comes_from_the_news_signal():
    assert collect_evidence(_signals()) == [STORY]
    assert collect_evidence(_signals()[:1]) == []


def test_utc_today_is_the_utc_calendar_date():
    assert utc_today() == datetime.now(timezone.utc).date()


def test_no_host_local_dates_left_in_app_code():
    offenders = []
    for path in APP_ROOT.rglob("*.py"):
        if "tests" in path.parts or ".venv" in str(path):
            continue
        if re.search(r"\bdate\.today\(\)", path.read_text(encoding="utf-8")):
            offenders.append(str(path.relative_to(APP_ROOT)))
    assert offenders == []
