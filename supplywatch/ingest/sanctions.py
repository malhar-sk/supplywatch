"""Export-restriction / disruption headline signal via the free Google News
RSS search endpoint — no API key required.

Counts unique stories, not headlines: the same story reposted by several
outlets counts once, and items that do not name the material are ignored
(parse_news_rss). The counted stories' title, link, publisher and date are
kept so the snapshot can show what was counted.

A network failure raises SourceUnavailable instead of returning 0 mentions:
"no data" is not the same as "no news", and a failed fetch scored as zero
would read as low risk. The pipelines drop the source and skip the material
for that run (signals.models.missing_sources); a real count of 0 is still a
valid reading.

Paid/free alternatives (NewsAPI, Currents, Marketaux) were evaluated and
rejected: all are more request-limited than this free, unlimited RSS feed,
and NewsAPI's free tier explicitly bans this kind of production use. The
result is cached (core/cache.py) since the daily job only needs a fresh
count once a day.
"""

from __future__ import annotations

import asyncio
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

from core.cache import cached_call
from ingest.base import BaseIngestor, SourceUnavailable
from signals.models import MaterialSignal

log = logging.getLogger(__name__)


# How many counted stories to keep as evidence for the snapshot/dashboard.
EVIDENCE_LIMIT = 3

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def _normalise_title(title: str, publisher: str) -> str:
    """Lowercase, drop the " - Publisher" suffix Google News appends, and
    collapse whitespace, so the same story from several outlets (or listed
    twice) gives one key."""
    t = title.strip()
    if publisher and t.lower().endswith(f" - {publisher.lower()}"):
        t = t[: -(len(publisher) + 3)]
    elif " - " in t:
        t = t.rsplit(" - ", 1)[0]
    return _SPACE_RE.sub(" ", t).strip().lower().rstrip(".!?:;,")


def parse_news_rss(content: bytes, material: str, cutoff: datetime) -> dict:
    """Pure: turn a Google News RSS document into a count of unique stories.

    Counts an item only if it was published after `cutoff`, names the
    material in its title or snippet (unrelated hits for the query words do
    not count), and its normalised title has not been seen already. Returns
    {"mentions": <unique story count>, "stories": [<up to EVIDENCE_LIMIT
    most recent counted stories: title, link, publisher, published>]}.

    Note: this is still a proxy. The backtest's export factor comes from a
    dated ledger of real policy actions (snapshot/backtest.py EVENTS), not
    headline counts. Counting unique stories instead of every headline
    lowers live export counts compared with the old count; it does not make
    the two inputs the same measurement.
    """
    root = ET.fromstring(content)
    needle = material.lower()
    seen: set[str] = set()
    stories: list[dict] = []
    for item in root.findall(".//item"):
        try:
            pub_dt = parsedate_to_datetime(item.findtext("pubDate", ""))
        except Exception:
            continue
        if pub_dt is None or pub_dt <= cutoff:
            continue
        title = item.findtext("title", "") or ""
        publisher = item.findtext("source", "") or ""
        snippet = _TAG_RE.sub(" ", item.findtext("description", "") or "")
        if needle not in title.lower() and needle not in snippet.lower():
            continue
        key = _normalise_title(title, publisher)
        if not key or key in seen:
            continue
        seen.add(key)
        stories.append({
            "title": title.strip(),
            "link": (item.findtext("link", "") or "").strip(),
            "publisher": publisher.strip(),
            "published": pub_dt.astimezone(timezone.utc).isoformat(),
        })
    stories.sort(key=lambda st: st["published"], reverse=True)
    return {"mentions": len(stories), "stories": stories[:EVIDENCE_LIMIT]}


def _fetch_news_sync(material: str, days: int = 7) -> dict:
    """Blocking Google News RSS call, run via asyncio.to_thread."""
    query = f"{material} export controls OR supply disruption OR sanctions OR price spike"
    url = f"https://news.google.com/rss/search?q={requests.utils.quote(query)}&hl=en-US&gl=US&ceid=US:en"
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": "SupplyWatch/1.0"})
        r.raise_for_status()
        return parse_news_rss(r.content, material, cutoff)
    except Exception as exc:
        log.warning("Google News RSS error for %s: %s", material, exc)
        raise SourceUnavailable(f"Google News RSS unavailable for {material}") from exc


class SanctionsIngestor(BaseIngestor):
    source_name = "sanctions"

    def __init__(self, material: str):
        self.material = material

    async def fetch(self) -> dict:
        # A failure raises (SourceUnavailable) and is not cached.
        return await cached_call(
            f"news:{self.material}",
            lambda: asyncio.to_thread(_fetch_news_sync, self.material),
        )

    async def normalize(self, raw: dict) -> MaterialSignal:
        return MaterialSignal(
            material=self.material,
            source=self.source_name,
            export_mentions=int(raw.get("mentions", 0)),
            metadata={"evidence": list(raw.get("stories", []))},
        )
