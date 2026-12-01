"""
app/alerts.py — find problems that would otherwise fail silently, and email them.

Why: in Nov 2026 Railway deploys failed for two months and OpenAI ran out of
credits for two weeks before anyone noticed. These checks run every 30 minutes
(and after each auto-sync) and email the team when something is wrong:

  openai_credits    OpenAI refused work for lack of credits / bad key
  stuck_leads       recent leads not analyzed after STUCK_AFTER_HOURS
  sync_error:<id>   a client's last sync failed (Google Ads API error, expired login)
  sync_stale        the scheduled auto-sync stopped running
  client_stale:<id> one client hasn't synced in over a day
  quiet:<id>        a normally busy account has had no leads for QUIET_DAYS
  ipqs_credits      IPQS phone lookups paused for lack of credits
  openai_budget_*   OpenAI spend this month past 80% / 100% of the Costs page budget

One email per run lists new problems, daily reminders for ongoing ones, and
problems that cleared. State lives in app_settings ("alert_state"), so
restarts don't resend. Nothing here raises: alerting must never break syncing.

Email:
  ALERT_EMAIL_TO         comma-separated recipients
  ALERT_EMAIL_FROM       sender, e.g. "LSA Analyzer <flo@tripletakemarketing.com>"
  POSTMARK_SERVER_TOKEN  send through Postmark's HTTPS API (preferred). Railway
                         blocks outbound SMTP ports on non-Pro plans, so SMTP
                         times out there. If SMTP_HOST is smtp.postmarkapp.com,
                         SMTP_PASSWORD (the Server API token) is used the same way.
  SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASSWORD   any other SMTP server
Failed deploys and the whole app being down can't be detected from inside the
app: use Railway's deploy notifications and an uptime monitor on /health.
"""

import asyncio
import httpx
import json
import logging
import os
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from app import phone_lookup
from app.timeutil import lead_time, utc_floor
from app import usage
from app.database import get_openai_cost_since
from app.database import (get_client_lead_activity, get_setting, get_unfinished_recent_leads,
                          set_setting)

logger = logging.getLogger(__name__)
_EASTERN = ZoneInfo("America/New_York")

STATE_KEY = "alert_state"
SYNC_ERROR_PREFIX = "sync_error:"
LAST_AUTO_SYNC_KEY = "last_auto_sync_at"
STUCK_AFTER_HOURS = 3
QUIET_DAYS = 3
QUIET_MIN_LEADS_30D = 15
REMIND_AFTER = timedelta(hours=24)
# Process start: "no auto-sync recorded yet" only counts as a problem once the
# app has been up long enough for a scheduled sync to have run.
STARTED_AT = datetime.now(timezone.utc)

_CREDIT_MARKERS = ("insufficient_quota", "credit_balance_exhausted", "no credits remaining",
                   "incorrect api key", "invalid_api_key")


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def recipients() -> list[str]:
    return [a.strip() for a in _env("ALERT_EMAIL_TO").split(",") if a.strip()]


def _postmark_token() -> str:
    token = _env("POSTMARK_SERVER_TOKEN")
    if not token and _env("SMTP_HOST").lower().endswith("postmarkapp.com"):
        token = _env("SMTP_PASSWORD")   # Postmark's SMTP password is the Server API token
    return token


def _smtp_configured() -> bool:
    return bool(_env("SMTP_HOST") and _env("SMTP_USER") and _env("SMTP_PASSWORD"))


def email_configured() -> bool:
    return bool(recipients() and sending_configured())


def sending_configured() -> bool:
    """Can send email at all (to anyone), regardless of the alert recipient list."""
    return bool(_postmark_token() or _smtp_configured())


def client_sender() -> str:
    """From address for email to clients (sign-in links, digests)."""
    return _env("CLIENT_EMAIL_FROM") or _sender()


def client_reply_to() -> str:
    """Where clients' replies go: CLIENT_REPLY_TO, else the first alert recipient
    (never the From address, which may be an internal inbox such as flo@)."""
    return _env("CLIENT_REPLY_TO") or (recipients()[0] if recipients() else "")


def _sender() -> str:
    return _env("ALERT_EMAIL_FROM") or _env("SMTP_USER")


async def _send_postmark(subject: str, body: str, to: list[str], sender: str, reply_to: str = "") -> None:
    async with httpx.AsyncClient(timeout=20) as http:
        r = await http.post("https://api.postmarkapp.com/email", headers={
            "Accept": "application/json", "Content-Type": "application/json",
            "X-Postmark-Server-Token": _postmark_token(),
        }, json={
            "From": sender, "To": ", ".join(to), "Subject": subject, "TextBody": body,
            "MessageStream": "outbound",
            **({"ReplyTo": reply_to} if reply_to else {}),
            # So mail systems treat it as automatic mail (no auto-replies back).
            "Headers": [{"Name": "Auto-Submitted", "Value": "auto-generated"}],
        })
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code != 200 or j.get("ErrorCode", 0) != 0:
        raise RuntimeError(f"Postmark refused the email: {j.get('Message') or r.text[:200]} (HTTP {r.status_code})")


def _send_sync(subject: str, body: str, to: list[str], sender: str, reply_to: str = "") -> None:
    msg = EmailMessage()
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg.set_content(body)
    host, port = _env("SMTP_HOST"), int(_env("SMTP_PORT", "587"))
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) as s:
            s.login(_env("SMTP_USER"), _env("SMTP_PASSWORD"))
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as s:
            s.starttls(context=ctx)
            s.login(_env("SMTP_USER"), _env("SMTP_PASSWORD"))
            s.send_message(msg)


async def send_email(subject: str, body: str) -> None:
    """Send one email to the team (ALERT_EMAIL_TO). Raises on failure (callers decide)."""
    if not email_configured():
        raise RuntimeError("Alert email isn't configured (ALERT_EMAIL_TO plus POSTMARK_SERVER_TOKEN or SMTP_*).")
    await send_email_to(recipients(), subject, body, _sender())


async def send_email_to(to: list[str], subject: str, body: str, sender: str | None = None,
                        reply_to: str = "") -> None:
    """Send one email to the given addresses. Raises on failure."""
    if not sending_configured():
        raise RuntimeError("Email isn't configured (POSTMARK_SERVER_TOKEN or SMTP_*).")
    if not to:
        raise RuntimeError("No recipients.")
    sender = sender or _sender()
    if _postmark_token():
        await _send_postmark(subject, body, to, sender, reply_to)
    else:
        await asyncio.to_thread(_send_sync, subject, body, to, sender, reply_to)


# ── Sync bookkeeping (called from the sync code) ──────────────────────────────

async def note_sync_error(client: dict, error: str) -> None:
    try:
        await set_setting(f"{SYNC_ERROR_PREFIX}{client['id']}", json.dumps({
            "client": client.get("name"), "error": str(error)[:400],
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}))
    except Exception as e:
        logger.warning(f"[alerts] could not record sync error: {e}")


async def clear_sync_error(client: dict) -> None:
    try:
        if await get_setting(f"{SYNC_ERROR_PREFIX}{client['id']}"):
            await set_setting(f"{SYNC_ERROR_PREFIX}{client['id']}", None)
    except Exception as e:
        logger.warning(f"[alerts] could not clear sync error: {e}")


async def note_auto_sync_finished() -> None:
    try:
        await set_setting(LAST_AUTO_SYNC_KEY, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    except Exception as e:
        logger.warning(f"[alerts] could not record auto-sync time: {e}")


# ── Checks ────────────────────────────────────────────────────────────────────

def _parse_naive(s: str | None, tz) -> datetime | None:
    """Stored timestamps are naive ISO strings: call_date and scraped_at in UTC, last_synced_at in Eastern."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s)[:19]).replace(tzinfo=tz)
    except ValueError:
        return None


def _p(key: str, title: str, detail: str, severity: str = "warning") -> dict:
    return {"key": key, "title": title, "detail": detail, "severity": severity}


async def collect_problems(sync_enabled: bool, now: datetime | None = None) -> list[dict]:
    """Every current problem, as {key, title, detail, severity}."""
    now = now or datetime.now(timezone.utc)
    now_et = now.astimezone(_EASTERN)
    problems: list[dict] = []

    # 1) Leads: credit/key errors and leads stuck unanalyzed.
    unfinished = await get_unfinished_recent_leads(utc_floor(now - timedelta(days=7)))
    credit = [l for l in unfinished if any(m in (l.get("error_message") or "").lower() for m in _CREDIT_MARKERS)]
    if credit:
        sample = credit[0]["error_message"][:160]
        problems.append(_p("openai_credits", "OpenAI is refusing work (out of credits or bad API key)",
                           f"{len(credit)} recent lead(s) failed with: {sample}. Add credits or fix the key at "
                           f"platform.openai.com; the leads retry on the next sync.", "critical"))
    stuck = []
    for l in unfinished:
        if l in credit:
            continue
        seen = _parse_naive(l.get("scraped_at"), timezone.utc) or _parse_naive(l.get("call_date"), timezone.utc)
        if seen and now - seen > timedelta(hours=STUCK_AFTER_HOURS):
            stuck.append(l)
    if stuck:
        by_error: dict[str, list[dict]] = {}
        for l in stuck:
            by_error.setdefault((l.get("error_message") or "no error recorded")[:120], []).append(l)
        lines = [f"- {len(v)} × {err}  (e.g. {v[0]['client_name']} lead {v[0]['id']})" for err, v in by_error.items()]
        problems.append(_p("stuck_leads", f"{len(stuck)} recent lead(s) not analyzed after {STUCK_AFTER_HOURS}+ hours",
                           "\n".join(lines)))

    # 2) Sync health.
    clients = await get_client_lead_activity(utc_floor(now - timedelta(days=30)))
    for c in clients:
        raw = await get_setting(f"{SYNC_ERROR_PREFIX}{c['id']}")
        if raw:
            try:
                err = json.loads(raw)
            except ValueError:
                err = {"error": raw}
            problems.append(_p(f"sync_error:{c['id']}", f"{c['name']}: last sync failed", err.get("error", ""),
                               "critical"))
    if sync_enabled:
        last = _parse_naive((await get_setting(LAST_AUTO_SYNC_KEY) or "")[:19], timezone.utc)
        in_hours = 9 <= now_et.hour < 22          # syncs run every 2h, 8 AM–8 PM Eastern
        limit = timedelta(hours=3) if in_hours else timedelta(hours=14)
        if last is None or now - last > limit:
            when = last.astimezone(_EASTERN).strftime("%b %-d %-I:%M %p ET") if last else "none since the app started"
            # "Never" only counts once the app has been up past a sync window,
            # so a fresh deploy between syncs isn't reported as broken.
            if last is not None or now - STARTED_AT > limit:
                problems.append(_p("sync_stale", "Scheduled auto-sync isn't running",
                                   f"Last completed auto-sync: {when}. Syncs should run every 2 hours, 8 AM–8 PM ET.",
                                   "critical"))
        for c in clients:
            if not (c.get("ads_customer_id") or c.get("lead_list_url")):
                continue
            synced = _parse_naive(c.get("last_synced_at"), _EASTERN)
            if synced and now - synced > timedelta(hours=26):
                problems.append(_p(f"client_stale:{c['id']}", f"{c['name']}: not synced in over a day",
                                   f"Last sync {synced.strftime('%b %-d %-I:%M %p ET')}."))

    # 3) Accounts that went quiet (ads paused, account moved, sync silently empty).
    for c in clients:
        newest = lead_time(c.get("newest_call"))
        if (c.get("leads_30d") or 0) >= QUIET_MIN_LEADS_30D and newest and now - newest > timedelta(days=QUIET_DAYS):
            problems.append(_p(f"quiet:{c['id']}", f"{c['name']}: no new leads in {QUIET_DAYS}+ days",
                               f"{c['leads_30d']} leads in the last 30 days, newest {newest.strftime('%b %-d')}. "
                               f"Check the campaign is running and the account still syncs."))

    # 4) IPQS phone lookups paused for credits.
    if phone_lookup.enabled() and phone_lookup.blocked():
        problems.append(_p("ipqs_credits", "IPQS phone reputation checks are paused",
                           f"IPQS said: {phone_lookup.block_reason() or 'quota reached'}. Spam scoring still runs "
                           f"on transcripts; number reputation is skipped until credits return."))

    # 5) OpenAI spend this month against the budget set on the Costs page.
    try:
        budget = (await usage.settings())["openai_monthly_budget"]
        spent = await get_openai_cost_since(now_et.date().replace(day=1))
    except Exception as e:
        logger.warning(f"[alerts] OpenAI budget check failed: {e}")
        budget = spent = 0
    if budget > 0 and spent >= 0.8 * budget:
        over = spent >= budget
        problems.append(_p("openai_budget_100" if over else "openai_budget_80",
                           f"OpenAI spend this month is {'over' if over else 'near'} budget "
                           f"(${spent:,.2f} of ${budget:,.2f})",
                           "Estimated from the app's own usage records. Check the Costs page for which client, "
                           "and that nothing is re-processing leads over and over. Raise the budget there "
                           "if the growth is expected.", "critical" if over else "warning"))
    return problems


# ── Run + notify ──────────────────────────────────────────────────────────────

def _email_body(new: list[dict], ongoing: list[dict], resolved: list[dict], base_url: str) -> str:
    out = []
    for heading, items in (("NEW PROBLEMS", new), ("STILL HAPPENING", ongoing), ("RESOLVED", resolved)):
        if items:
            out.append(heading)
            for p in items:
                out.append(f"* {p['title']}")
                if p.get("detail") and heading != "RESOLVED":
                    out.extend(f"    {line}" for line in p["detail"].splitlines())
            out.append("")
    if base_url:
        out.append(f"Agency dashboard: {base_url}/admin/dashboard")
    out.append("You get one email when a problem starts, a daily reminder while it lasts, and one when it clears.")
    return "\n".join(out)


def _subject(new: list[dict], ongoing: list[dict], resolved: list[dict]) -> str:
    if len(new) == 1 and not ongoing:
        return f"LSA Analyzer alert: {new[0]['title']}"
    if new or ongoing:
        parts = [f"{len(new)} new" if new else "", f"{len(ongoing)} ongoing" if ongoing else "",
                 f"{len(resolved)} resolved" if resolved else ""]
        return "LSA Analyzer alert: " + ", ".join(x for x in parts if x) + " problem(s)"
    if len(resolved) == 1:
        return f"LSA Analyzer resolved: {resolved[0]['title']}"
    return f"LSA Analyzer: {len(resolved)} problems resolved"


async def run_checks(sync_enabled: bool, base_url: str = "", now: datetime | None = None) -> list[dict]:
    """Collect problems, email what's new / still open (daily) / resolved. Never raises."""
    now = now or datetime.now(timezone.utc)
    try:
        problems = await collect_problems(sync_enabled, now)
    except Exception as e:
        logger.exception(f"[alerts] checks failed: {e}")
        return []
    try:
        state = json.loads(await get_setting(STATE_KEY) or "{}")
    except ValueError:
        state = {}
    current = {p["key"]: p for p in problems}
    new = [p for k, p in current.items() if k not in state]
    ongoing = [p for k, p in current.items()
               if k in state and now - datetime.fromisoformat(state[k]["last_sent"]) > REMIND_AFTER]
    resolved = [{"key": k, "title": v["title"]} for k, v in state.items() if k not in current]

    if new or ongoing or resolved:
        if not email_configured():
            # Don't record anything as sent: once email is set up, current
            # problems go out as new.
            logger.warning(f"[alerts] {len(problems)} problem(s), but alert email isn't configured.")
            return problems
        try:
            await send_email(_subject(new, ongoing, resolved), _email_body(new, ongoing, resolved, base_url))
            logger.info(f"[alerts] emailed {len(new)} new, {len(ongoing)} ongoing, {len(resolved)} resolved.")
        except Exception as e:
            # Leave state unchanged so the next run tries again.
            logger.error(f"[alerts] email failed: {e}")
            return problems
    sent_at = now.isoformat(timespec="seconds")
    new_state = {}
    for k, p in current.items():
        prev = state.get(k)
        resent = p in new or p in ongoing
        new_state[k] = {"title": p["title"], "since": prev["since"] if prev else sent_at,
                        "last_sent": sent_at if resent or not prev else prev["last_sent"]}
    try:
        await set_setting(STATE_KEY, json.dumps(new_state))
    except Exception as e:
        logger.warning(f"[alerts] could not save state: {e}")
    return problems
