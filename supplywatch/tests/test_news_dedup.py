"""Task 2: the export signal counts unique stories that name the material,
and keeps the evidence it counted. Offline: uses a fixture RSS file."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from core import cache
from ingest.sanctions import SanctionsIngestor, parse_news_rss

FIXTURE = (Path(__file__).parent / "fixtures" / "news_rss_sample.xml").read_bytes()
CUTOFF = datetime(2026, 12, 12, tzinfo=timezone.utc)


def test_duplicates_unrelated_and_old_items_are_not_counted():
    result = parse_news_rss(FIXTURE, "Gallium", CUTOFF)
    # 9 items: 3 copies of one story (count 1), 1 story naming gallium only in
    # the snippet (counts), 1 unrelated (no), 2 more gallium stories (count),
    # 1 older than the cutoff (no), 1 with an unreadable date (no).
    assert result["mentions"] == 4


def test_top_three_most_recent_stories_are_kept_as_evidence():
    stories = parse_news_rss(FIXTURE, "Gallium", CUTOFF)["stories"]
    assert [s["link"] for s in stories] == [
        "https://example.com/e1",
        "https://example.com/d1",
        "https://example.com/b1",
    ]
    assert stories[0] == {
        "title": "Gallium supply disruption feared - Nikkei",
        "link": "https://example.com/e1",
        "publisher": "Nikkei",
        "published": "2026-12-18T11:00:00+00:00",
    }


def test_first_copy_of_a_reposted_story_is_the_one_kept():
    with patch("ingest.sanctions.EVIDENCE_LIMIT", 10):
        links = {s["link"] for s in parse_news_rss(FIXTURE, "Gallium", CUTOFF)["stories"]}
    assert "https://example.com/a1" in links
    assert not {"https://example.com/a2", "https://example.com/a3"} & links


def test_material_match_is_case_insensitive_and_other_materials_do_not_match():
    assert parse_news_rss(FIXTURE, "gallium", CUTOFF)["mentions"] == 4
    assert parse_news_rss(FIXTURE, "Cobalt", CUTOFF) == {"mentions": 0, "stories": []}


def test_ingestor_puts_count_and_evidence_on_the_signal():
    cache.clear()
    raw = parse_news_rss(FIXTURE, "Gallium", CUTOFF)
    with patch("ingest.sanctions._fetch_news_sync", return_value=raw):
        signal = asyncio.run(SanctionsIngestor("Gallium").run())
    cache.clear()
    assert signal.export_mentions == 4
    assert signal.metadata["evidence"] == raw["stories"]
