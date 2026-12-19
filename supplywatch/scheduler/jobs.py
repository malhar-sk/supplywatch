import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from alerts.dispatcher import AlertDispatcher, build_alert_message, risk_band
from core.clock import utc_today
from core.config import get_settings
from core.database import AlertHistory, AlertSubscription, AsyncSessionLocal, DisruptionScore, Material, RawSignal
from core.limits import fetch_slot
from ingest.comtrade import ComtradeIngestor
from ingest.sanctions import SanctionsIngestor
from ingest.usgs import USGSIngestor
from signals.models import MaterialSignal, missing_sources
from signals.scorer import DisruptionScorer
from snapshot.guest import run_guest_snapshot
from snapshot.jobs import collect_evidence, run_daily_snapshot, summarize


async def _fetch_material_raw(material_name: str) -> list[tuple[str, dict, MaterialSignal]]:
    """Network-bound only: no DB access, so this is safe to run concurrently
    across materials (unlike the DB writes in run_pipeline below, which must
    stay on the single shared AsyncSession)."""
    fetched: list[tuple[str, dict, MaterialSignal]] = []

    async def _one(cls):
        ingestor = cls(material_name)
        try:
            async with fetch_slot():  # at most MAX_CONCURRENT_FETCHES at once
                raw = await ingestor.fetch()
            signal = await ingestor.normalize(raw)
            return ingestor.source_name, raw, signal
        except Exception as exc:
            print(f"[warn] {ingestor.source_name} failed for {material_name}: {exc}")
            return None

    for result in await asyncio.gather(*(_one(cls) for cls in (USGSIngestor, ComtradeIngestor, SanctionsIngestor))):
        if result is not None:
            fetched.append(result)
    return fetched


# A subscription gets at most one alert per this window, whatever happens.
ALERT_COOLDOWN = timedelta(hours=24)
# A failed alert is retried on later runs, up to this many attempts in total.
MAX_SEND_ATTEMPTS = 5


def should_alert(previous: int | None, score: int, threshold: int) -> bool:
    """Pure: fire on crossing, not on every run.

    True when the new score is at or above the threshold and either the
    previous score was below it (or there is none) or the 40/70 band
    changed. A score that stays above the threshold in the same band does
    not alert again.
    """
    if score < threshold:
        return False
    if previous is None or previous < threshold:
        return True
    return risk_band(previous) != risk_band(score)


async def _previous_score(db: AsyncSession, material_id: int) -> int | None:
    row = (
        await db.execute(
            select(DisruptionScore.score)
            .where(DisruptionScore.material_id == material_id)
            .order_by(DisruptionScore.computed_at.desc(), DisruptionScore.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return row


async def _in_cooldown(db: AsyncSession, subscription_id: int, now: datetime) -> bool:
    row = (
        await db.execute(
            select(AlertHistory.id)
            .where(AlertHistory.subscription_id == subscription_id, AlertHistory.sent_at > now - ALERT_COOLDOWN)
            .limit(1)
        )
    ).scalar_one_or_none()
    return row is not None


async def run_pipeline(db: AsyncSession | None = None, dispatcher: AlertDispatcher | None = None):
    owns_session = db is None
    if owns_session:
        async with AsyncSessionLocal() as owned_db:
            return await run_pipeline(owned_db, dispatcher)

    await queue_alerts(db)
    await send_pending_alerts(db, dispatcher or AlertDispatcher())


async def queue_alerts(db: AsyncSession) -> None:
    """Score every material and queue alerts, in one transaction.

    Alerts are written as "pending" rows (outbox) in the same commit as the
    scores; nothing is sent here. A crash before the commit leaves neither
    scores nor alerts, so the next run sees the same crossing and queues it
    once; a crash after it leaves pending rows for the sender.
    """
    materials = (await db.execute(select(Material))).scalars().all()
    dashboard_url = get_settings().dashboard_url
    now = datetime.now(timezone.utc)
    today = utc_today()

    # Same split as snapshot/jobs.py: fetch every material's raw signals
    # concurrently (pure network I/O), then write to the shared DB session
    # sequentially.
    all_raw = await asyncio.gather(*(_fetch_material_raw(m.name) for m in materials))

    for material, fetched in zip(materials, all_raw):
        collected: list[MaterialSignal] = []
        for source_name, raw, signal in fetched:
            db.add(RawSignal(material_id=material.id, source=source_name, raw_data=raw))
            collected.append(signal)
        # A failed source is not a zero reading: with one missing, scoring
        # would read its factor as 0, i.e. the failure as "no risk". Skip the
        # score and its alerts for this run; the raw rows that did arrive
        # are kept.
        missing = missing_sources(collected)
        if missing:
            print(f"[warn] skipping score and alerts for {material.name}: no data from {', '.join(missing)}")
            continue
        score, factors = DisruptionScorer.score(collected)
        previous = await _previous_score(db, material.id)
        db.add(DisruptionScore(material_id=material.id, score=score, factors=factors))

        subs = (
            await db.execute(select(AlertSubscription).where(AlertSubscription.material_id == material.id))
        ).scalars().all()
        for sub in subs:
            if not should_alert(previous, score, sub.threshold):
                continue
            if await _in_cooldown(db, sub.id, now):
                continue
            message = build_alert_message(
                material_name=material.name, score=score, previous=previous, threshold=sub.threshold,
                as_of=today.isoformat(), summary=summarize(material.name, score, factors),
                evidence=collect_evidence(collected), dashboard_url=dashboard_url,
            )
            stmt = pg_insert(AlertHistory).values(
                subscription_id=sub.id, material_id=material.id, alert_date=today, band=risk_band(score),
                score_at_trigger=score, message=message, status="pending", attempts=0, sent_at=now,
            ).on_conflict_do_nothing(index_elements=["subscription_id", "material_id", "alert_date", "band"])
            await db.execute(stmt)
    await db.commit()


async def send_pending_alerts(db: AsyncSession, dispatcher: AlertDispatcher) -> None:
    """Sender step: send pending and failed rows, then mark each one.

    Each row is marked and committed right after its own send, so a crash
    only ever leaves the one in-flight row unmarked. That row is sent again
    on the next run (at-least-once): a crash between a successful send and
    its commit is the one case that can still repeat an alert.
    """
    rows = (
        await db.execute(
            select(AlertHistory, AlertSubscription, Material)
            .join(AlertSubscription, AlertSubscription.id == AlertHistory.subscription_id)
            .join(Material, Material.id == AlertHistory.material_id)
            .where(AlertHistory.status.in_(("pending", "failed")), AlertHistory.attempts < MAX_SEND_ATTEMPTS)
            .order_by(AlertHistory.id)
        )
    ).all()
    for alert, sub, material in rows:
        alert.attempts = (alert.attempts or 0) + 1
        try:
            await dispatcher.deliver(sub, material_name=material.name, score=alert.score_at_trigger,
                                     band=alert.band or risk_band(alert.score_at_trigger), message=alert.message)
        except Exception as exc:
            print(f"[warn] alert {alert.id} for {material.name} failed (attempt {alert.attempts}): {exc}")
            alert.status = "failed"
        else:
            alert.status = "sent"
            alert.sent_at = datetime.now(timezone.utc)
        await db.commit()


async def run_pipeline_once() -> None:
    """Convenience wrapper for isolated smoke testing of the scheduler pipeline."""
    await run_pipeline()


async def generate_digest(db: AsyncSession, api_key_id: int):
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    rows = (
        await db.execute(
            select(DisruptionScore, Material)
            .join(Material, DisruptionScore.material_id == Material.id)
            .where(DisruptionScore.computed_at >= cutoff)
            .order_by(DisruptionScore.computed_at)
        )
    ).all()
    by_mat = defaultdict(list)
    for score, material in rows:
        by_mat[material.name].append(score.score)
    deltas = sorted(
        [(name, vals[-1] - vals[0]) for name, vals in by_mat.items() if len(vals) > 1],
        key=lambda x: abs(x[1]),
        reverse=True,
    )[:3]
    text = "Weekly SupplyWatch Digest\n" + "\n".join([f"{name}: delta {delta}" for name, delta in deltas])
    html = "<h1>Weekly SupplyWatch Digest</h1>" + "".join([f"<p>{name}: delta {delta}</p>" for name, delta in deltas])
    return {"api_key_id": api_key_id, "text": text, "html": html}


def build_scheduler(session_factory):
    scheduler = AsyncIOScheduler(timezone="UTC")

    async def _job():
        async with session_factory() as db:
            await run_pipeline(db)

    async def _digest_job():
        async with session_factory() as db:
            print(await generate_digest(db, 1))

    async def _snapshot_job():
        async with session_factory() as db:
            await run_daily_snapshot(db)

    async def _guest_snapshot_job():
        await run_guest_snapshot()  # owns its own session; isolated from the block above

    scheduler.add_job(_job, "interval", hours=6)
    scheduler.add_job(_digest_job, "cron", day_of_week="mon", hour=8, minute=0)
    scheduler.add_job(_snapshot_job, "cron", hour=6, minute=0)
    scheduler.add_job(_guest_snapshot_job, "cron", hour=6, minute=5)
    return scheduler
