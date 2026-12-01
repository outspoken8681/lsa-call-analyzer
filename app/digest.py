"""
app/digest.py — the client email digest.

A plain-text summary of a client's new leads, emailed to the client's portal
users (the people who sign in by email link). Each client chooses 'off',
'daily' (yesterday's leads, sent at 8 AM Eastern; skipped when there were
none) or 'weekly' (the last 7 days, sent Monday 8 AM Eastern, also when
there were none, since "no leads this week" is worth knowing).

call_date is stored as naive UTC; periods are Eastern calendar days, converted
to UTC for the query and back to Eastern for display.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app import alerts
from app.database import (get_all_clients, get_leads_between, list_portal_users, log_activity,
                          mark_digest_sent)

logger = logging.getLogger(__name__)
_EASTERN = ZoneInfo("America/New_York")
FREQUENCIES = ("off", "daily", "weekly")
TOP_LEADS = 5


def period(frequency: str, now: datetime) -> tuple[datetime, datetime, str]:
    """(start, end) in Eastern and a label: yesterday, or the 7 days before today."""
    today = now.astimezone(_EASTERN).replace(hour=0, minute=0, second=0, microsecond=0)
    if frequency == "daily":
        return today - timedelta(days=1), today, "yesterday"
    return today - timedelta(days=7), today, "this past week"


def _utc_text(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def _eastern(call_date: str) -> datetime | None:
    try:
        return datetime.fromisoformat(call_date[:19]).replace(tzinfo=timezone.utc).astimezone(_EASTERN)
    except (TypeError, ValueError):
        return None


def build(client: dict, leads: list[dict], label: str, portal_url: str) -> tuple[str, str]:
    """Subject and plain-text body for one client's digest."""
    real = [l for l in leads if (l.get("spam_score") or 0) < 70]
    spam = len(leads) - len(real)
    calls = [l for l in real if (l.get("lead_type") or "phone") != "message"]
    answered = sum(1 for l in calls if l.get("is_answered") == 1)
    missed = sum(1 for l in calls if l.get("is_answered") == 0)
    messages = len(real) - len(calls)
    charged = sum(1 for l in leads if l.get("charge_status") == "Charged")

    n = len(real)
    subject = (f"{client['name']}: {n} new lead{'s' if n != 1 else ''} {label}" if leads
               else f"{client['name']}: no new leads {label}")
    lines = [f"Here's what came in from Google Local Services Ads {label}.", ""]
    if not leads:
        lines += ["No new leads. If that's unexpected, check that your ads are running in Google.", ""]
    else:
        lines += [f"New leads: {n}",
                  f"  Calls answered: {answered}" + (f"   Missed calls: {missed}" if missed else ""),
                  f"  Messages: {messages}"]
        if charged:
            lines.append(f"  Charged by Google: {charged}")
        if spam:
            lines.append(f"Flagged as likely spam: {spam}")
        top = sorted((l for l in real if (l.get("qualification_score") or 0) >= 4),
                     key=lambda l: (-(l.get("qualification_score") or 0), l.get("call_date") or ""))[:TOP_LEADS]
        if top:
            lines += ["", "Best leads:"]
            for l in top:
                try:
                    service = (json.loads(l.get("analysis_json") or "{}").get("service_requested") or "").strip()
                except ValueError:
                    service = ""
                when = _eastern(l.get("call_date") or "")
                who = (l.get("contact_name") or l.get("caller_name") or "Unknown caller").strip()
                parts = [who, when.strftime("%a %-I:%M %p") if when else None, service or l.get("job_type"),
                         f"{l['qualification_score']}/5"]
                lines.append("  - " + ", ".join(p for p in parts if p))
                lines.append(f"    {portal_url}/leads/{l['id']}")
        if missed:
            lines += ["", f"You missed {missed} call{'s' if missed != 1 else ''}; calling back quickly wins more jobs."]
    lines += ["", f"See every lead, with recordings: {portal_url}/leads", "",
              "You're getting this because you have access to this lead portal from Triple Take Marketing. "
              "To stop these emails, reply and let us know."]
    return subject, "\n".join(lines)


async def send_for_client(client: dict, frequency: str, base_url: str, now: datetime,
                          to: list[str] | None = None) -> str:
    """Build and send one digest. `to` overrides the recipients (previews). Returns a status line."""
    start, end, label = period(frequency, now)
    leads = [l for l in await get_leads_between(client["id"], _utc_text(start), _utc_text(end))
             if l.get("analysis_status") == "completed" or l.get("lead_type") == "message"]
    if frequency == "daily" and not leads and to is None:
        return "skipped: no leads yesterday"
    recipients = to or [u["email"] for u in await list_portal_users(client["id"]) if u["is_active"]]
    if not recipients:
        return "skipped: no portal users"
    subject, body = build(client, leads, label, f"{base_url}/portal/{client['slug']}")
    await alerts.send_email_to(recipients, subject, body, alerts.client_sender(), alerts.client_reply_to())
    return f"sent to {len(recipients)}: {subject}"


async def run(base_url: str, now: datetime | None = None) -> None:
    """Daily at 8 AM Eastern: send each client's daily digest, and weekly ones on Mondays. Never raises."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(_EASTERN).date()
    try:
        clients = await get_all_clients()
    except Exception as e:
        logger.exception(f"[digest] could not load clients: {e}")
        return
    for c in clients:
        freq = c.get("digest_frequency") or "off"
        if (freq not in ("daily", "weekly") or c.get("is_demo") or not c.get("is_active", 1)
                or c.get("offboarded_at") or (freq == "weekly" and today.weekday() != 0)):
            continue
        last = c.get("digest_last_sent")
        if last and last.astimezone(_EASTERN).date() == today:
            continue   # already sent today (e.g. after a restart)
        try:
            status = await send_for_client(c, freq, base_url, now)
            logger.info(f"[digest] {c['name']}: {status}")
            if status.startswith("sent"):
                await mark_digest_sent(c["id"])
                await log_activity(None, "Automatic digest", f"Sent {freq} lead digest", client_id=c["id"],
                                   detail=status)
        except Exception as e:
            logger.error(f"[digest] {c['name']}: failed: {e}")
