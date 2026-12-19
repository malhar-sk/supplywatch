"""Alert delivery (email via Resend, and a webhook).

Messages say what a procurement team needs to act: material name, score,
band, change since the last reading, top evidence links, as-of date and a
dashboard link. Delivery raises on failure so the outbox
(scheduler/jobs.py send_pending_alerts) can record it and retry the row on
the next run.
"""

from __future__ import annotations

import asyncio

import httpx
import resend

from core.config import get_settings

# Score bands used across the app (snapshot/jobs.py summarize, dashboard).
BAND_MODERATE = 40
BAND_ELEVATED = 70

# One bounded retry for the webhook, nowhere else in delivery.
WEBHOOK_RETRY_DELAY_SECONDS = 2.0


def risk_band(score: int) -> str:
    if score >= BAND_ELEVATED:
        return "elevated"
    if score >= BAND_MODERATE:
        return "moderate"
    return "low"


def build_alert_message(
    *,
    material_name: str,
    score: int,
    previous: int | None,
    threshold: int,
    as_of: str,
    summary: str = "",
    evidence: list[dict] | None = None,
    dashboard_url: str = "",
) -> str:
    """Pure: the plain-text alert body (also the webhook's `text`)."""
    band = risk_band(score)
    if previous is None:
        change = "first reading"
    else:
        delta = score - previous
        change = f"{'+' if delta >= 0 else ''}{delta} since the last reading ({previous})"
    lines = [
        f"SupplyWatch alert: {material_name} is at {score}/100 ({band} risk), at or above your threshold of {threshold}.",
        f"Change: {change}.",
        f"As of {as_of} (UTC).",
    ]
    if summary:
        lines.append(summary)
    links = [s for s in (evidence or []) if s.get("link")][:3]
    if links:
        lines.append("Top news counted:")
        lines.extend(f"- {s.get('title', '').strip()} {s['link']}" for s in links)
    if dashboard_url:
        lines.append(f"Dashboard: {dashboard_url}")
    return "\n".join(lines)


class AlertDispatcher:
    def __init__(self) -> None:
        self.settings = get_settings()
        resend.api_key = self.settings.resend_api_key

    async def send_email(self, to: str, subject: str, body: str):
        if not self.settings.resend_api_key:
            print(f"[warn] resend key missing; skipping email to {to}")
            return
        resend.Emails.send({"from": self.settings.resend_from_email, "to": [to], "subject": subject, "text": body})

    async def send_webhook(self, url: str, payload: dict):
        """POST the payload; one bounded retry; raises if both attempts fail."""
        for attempt in (1, 2):
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.post(url, json=payload)
                    response.raise_for_status()
                return
            except Exception:
                if attempt == 2:
                    raise
                await asyncio.sleep(WEBHOOK_RETRY_DELAY_SECONDS)

    async def deliver(self, subscription, *, material_name: str, score: int, band: str, message: str) -> None:
        """Send one alert on every channel the subscription has. Raises on failure."""
        if subscription.email:
            await self.send_email(subscription.email, f"SupplyWatch: {material_name} {band} risk ({score}/100)", message)
        if subscription.webhook_url:
            # Slack and Teams incoming webhooks display `text`.
            await self.send_webhook(
                subscription.webhook_url,
                {"text": message, "message": message, "material": material_name, "score": score, "band": band},
            )

    async def dispatch(self, subscription, score: int, *, material_name: str | None = None, **context) -> str:
        """Build the message and send it now (kept for callers outside the
        outbox; the pipeline queues alerts instead)."""
        name = material_name or f"material {subscription.material_id}"
        message = build_alert_message(material_name=name, score=score, threshold=subscription.threshold,
                                      dashboard_url=self.settings.dashboard_url, **context)
        await self.deliver(subscription, material_name=name, score=score, band=risk_band(score), message=message)
        return message
