"""Task 4: alerts fire on crossing, respect a 24-hour cooldown, go through
an outbox so a crash neither loses nor doubles them, and say what a team
needs to act. The pipeline tests need Postgres (local throwaway database)."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete, select

from alerts.dispatcher import AlertDispatcher, build_alert_message, risk_band
from core.database import (AlertHistory, AlertSubscription, ApiKey, AsyncSessionLocal, Base, DisruptionScore,
                           Material, RawSignal, engine)
from scheduler import jobs
from signals.models import MaterialSignal

MATERIAL = "ZzAlertTestium"
STORY = {"title": "ZzAlertTestium export ban", "link": "https://example.com/s1",
         "publisher": "Wire", "published": "2026-12-18T00:00:00+00:00"}


# --- pure rules ---------------------------------------------------------------

def test_fires_only_on_crossing():
    assert jobs.should_alert(None, 55, 50)       # first reading above
    assert jobs.should_alert(45, 55, 50)         # crossed up
    assert not jobs.should_alert(55, 58, 50)     # stayed above, same band
    assert not jobs.should_alert(55, 45, 50)     # below threshold
    assert jobs.should_alert(65, 72, 50)         # stayed above, band moderate -> elevated
    assert not jobs.should_alert(30, 35, 50)


def test_bands_match_the_app():
    assert (risk_band(39), risk_band(40), risk_band(69), risk_band(70)) == ("low", "moderate", "moderate", "elevated")


def test_message_has_name_score_band_change_evidence_date_and_link():
    msg = build_alert_message(material_name="Gallium", score=72, previous=61, threshold=60, as_of="2026-12-19",
                              summary="Gallium: elevated disruption risk.", evidence=[STORY],
                              dashboard_url="https://dash.example.com")
    for part in ("Gallium", "72/100", "elevated", "+11 since the last reading (61)", "2026-12-19 (UTC)",
                 "https://example.com/s1", "Dashboard: https://dash.example.com"):
        assert part in msg
    assert "material_id" not in msg


def test_webhook_payload_has_text_and_one_bounded_retry():
    dispatcher = AlertDispatcher()
    sub = MagicMock(email=None, webhook_url="https://hooks.example.com/x")
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(side_effect=[RuntimeError("503"), RuntimeError("503")])
    with patch("alerts.dispatcher.httpx.AsyncClient", return_value=client), \
         patch("alerts.dispatcher.WEBHOOK_RETRY_DELAY_SECONDS", 0):
        with pytest.raises(RuntimeError):
            asyncio.run(dispatcher.deliver(sub, material_name="Gallium", score=72, band="elevated", message="hi"))
    assert client.post.await_count == 2  # one try + one retry, no more
    payload = client.post.await_args.kwargs["json"]
    assert payload["text"] == "hi" and payload["material"] == "Gallium"


# --- pipeline against Postgres -----------------------------------------------

class _Recorder:
    """Stands in for AlertDispatcher.deliver; can be told to fail."""

    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def deliver(self, sub, *, material_name, score, band, message):
        if self.fail:
            raise RuntimeError("smtp down")
        self.sent.append((material_name, score, band, message))


async def _fetch(name):
    if name != MATERIAL:
        return []  # other materials in the table are skipped (missing sources)
    return [
        ("usgs", {}, MaterialSignal(material=name, source="usgs", price_delta=1)),
        ("comtrade", {}, MaterialSignal(material=name, source="comtrade", trade_hhi=100)),
        ("sanctions", {}, MaterialSignal(material=name, source="sanctions", metadata={"evidence": [STORY]})),
    ]


async def _setup(threshold=50) -> int:
    await engine.dispose()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _cleanup()
    async with AsyncSessionLocal() as db:
        m = Material(name=MATERIAL, symbol="Zz", category="test", primary_producers=[])
        k = ApiKey(key_hash="zz-alert-test-hash", company_name="test")
        db.add_all([m, k])
        await db.flush()
        db.add(AlertSubscription(api_key_id=k.id, material_id=m.id, threshold=threshold, email="t@example.com"))
        await db.commit()
        return m.id


async def _cleanup():
    async with AsyncSessionLocal() as db:
        mid = (await db.execute(select(Material.id).where(Material.name == MATERIAL))).scalar_one_or_none()
        if mid is not None:
            sub_ids = select(AlertSubscription.id).where(AlertSubscription.material_id == mid)
            await db.execute(delete(AlertHistory).where(AlertHistory.subscription_id.in_(sub_ids)))
            await db.execute(delete(AlertSubscription).where(AlertSubscription.material_id == mid))
            await db.execute(delete(DisruptionScore).where(DisruptionScore.material_id == mid))
            await db.execute(delete(RawSignal).where(RawSignal.material_id == mid))
            await db.execute(delete(Material).where(Material.id == mid))
        await db.execute(delete(ApiKey).where(ApiKey.key_hash == "zz-alert-test-hash"))
        await db.commit()


async def _run(score, recorder, **kw):
    with patch.object(jobs, "_fetch_material_raw", new=_fetch), \
         patch.object(jobs.DisruptionScorer, "score", return_value=(score, {"price": score, "export": 0, "trade": 0})):
        async with AsyncSessionLocal() as db:
            await jobs.run_pipeline(db, recorder, **kw)


async def _history():
    async with AsyncSessionLocal() as db:
        mid = (await db.execute(select(Material.id).where(Material.name == MATERIAL))).scalar_one()
        return (await db.execute(select(AlertHistory).where(AlertHistory.material_id == mid))).scalars().all()


def _in_db(coro_fn):
    async def _wrapper():
        try:
            await coro_fn()
        finally:
            await _cleanup()
    asyncio.run(_wrapper())


def test_a_score_that_stays_above_threshold_alerts_once():
    async def body():
        await _setup()
        rec = _Recorder()
        with patch.object(jobs, "ALERT_COOLDOWN", timedelta(0)):  # isolate the crossing rule
            for score in (55, 58, 60, 57, 59, 56, 58):  # a week of 6-hourly-ish runs above 50, same band
                await _run(score, rec)
        assert len(rec.sent) == 1
        name, score, band, message = rec.sent[0]
        assert (name, score, band) == (MATERIAL, 55, "moderate")
        assert MATERIAL in message and "https://example.com/s1" in message
    _in_db(body)


def test_cooldown_blocks_a_second_crossing_within_24_hours():
    async def body():
        await _setup()
        rec = _Recorder()
        for score in (55, 45, 56):  # up, down, up again the same day
            await _run(score, rec)
        assert len(rec.sent) == 1
    _in_db(body)


def test_crash_before_commit_loses_nothing_and_doubles_nothing():
    async def body():
        await _setup()
        rec = _Recorder()
        real_commit = type(AsyncSessionLocal()).commit
        calls = {"n": 0}

        async def _crash_first_commit(self):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("crash before commit")
            return await real_commit(self)

        with patch.object(type(AsyncSessionLocal()), "commit", _crash_first_commit):
            with pytest.raises(RuntimeError):
                await _run(55, rec)
        assert rec.sent == []          # nothing was sent before the commit
        assert await _history() == []  # and nothing was recorded

        await _run(55, rec)            # next run sees the same crossing
        await _run(55, rec)            # and a further run does not repeat it
        assert len(rec.sent) == 1
        assert [(h.status, h.attempts) for h in await _history()] == [("sent", 1)]
    _in_db(body)


def test_crash_after_queueing_sends_on_next_run_exactly_once():
    async def body():
        await _setup()
        with patch.object(jobs, "_fetch_material_raw", new=_fetch), \
             patch.object(jobs.DisruptionScorer, "score", return_value=(55, {"price": 55, "export": 0, "trade": 0})):
            async with AsyncSessionLocal() as db:
                await jobs.queue_alerts(db)  # committed, then the process "dies" before sending
                await jobs.queue_alerts(db)  # a rerun of the same step cannot queue it twice
        assert [h.status for h in await _history()] == ["pending"]
        rec = _Recorder()
        await _run(55, rec)
        await _run(55, rec)
        assert len(rec.sent) == 1
    _in_db(body)


def test_failed_send_is_retried_on_the_next_run():
    async def body():
        await _setup()
        await _run(55, _Recorder(fail=True))
        assert [(h.status, h.attempts) for h in await _history()] == [("failed", 1)]
        rec = _Recorder()
        await _run(55, rec)
        assert len(rec.sent) == 1
        assert [(h.status, h.attempts) for h in await _history()] == [("sent", 2)]
    _in_db(body)
