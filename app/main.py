import base64
import httpx
import json
import logging
import os
import re
import sys
from contextlib import asynccontextmanager
from datetime import datetime as _datetime, timedelta, timezone as _timezone
from zoneinfo import ZoneInfo

_EASTERN = ZoneInfo("America/New_York")
from pathlib import Path
from urllib.parse import quote, urlencode

import bcrypt
from dotenv import load_dotenv

load_dotenv()

from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Request, Response
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.analyzer import analyze_transcript
from app.database import (
    close_db,
    create_client,
    create_webhook_delivery,
    delete_client,
    delete_lead,
    get_all_clients,
    get_all_leads,
    get_client,
    get_client_by_slug,
    get_failed_webhook_count,
    get_lead,
    get_leads_count,
    get_pending_webhook_retries,
    get_webhook_deliveries_for_lead,
    get_webhook_delivery,
    get_setting_updated_at,
    get_setting,
    set_setting,
    get_daily_metrics,
    get_all_caller_phones,
    find_cached_phone_lookup,
    add_account_note,
    get_account_notes,
    delete_account_note,
    get_agency_stats,
    convert_demo_call_dates_to_utc,
    backfill_api_usage,
    get_api_usage,
    get_lead_counts_since,
    get_openai_cost_since,
    get_phone_checks_by_day,
    get_max_lead_date,
    shift_client_dates,
    init_db,
    update_client,
    update_lead,
    update_webhook_delivery,
    upsert_daily_metric,
    upsert_lead,
    set_client_offboarding,
    get_client_setup_stats,
    list_portal_users,
    get_portal_user,
    find_portal_user,
    create_portal_user,
    update_portal_user,
    touch_portal_login,
    create_portal_login_link,
    peek_portal_login_link,
    consume_portal_login_link,
    delete_old_portal_login_links,
    list_admin_users,
    get_admin_user,
    get_admin_user_by_email,
    create_admin_user,
    update_admin_user,
    touch_admin_login,
    log_activity,
    list_activity,
)
from app.webhook import deliver as webhook_deliver
from app.phone_lookup import lookup_phone_reputation, normalize_phone, to_json as phone_lookup_to_json
from app import ads_api
from app import lead_feedback
from app import alerts
from app import retention
from app import digest
from app import usage
from app.timeutil import fmt_lead_time, lead_day, lead_time, utc_floor
from app.r2 import delete_audio as r2_delete
from app.r2 import get_audio_bytes as r2_get_audio, upload_audio as r2_upload
from app.tokens import verify_audio_token
from app.transcriber import transcribe_audio

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)
logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"

SECRET_KEY = os.getenv("SECRET_KEY", "change-me")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
BASE_URL = os.getenv("BASE_URL", "").rstrip("/")
SYNC_ENABLED = os.getenv("SYNC_ENABLED", "false").lower() == "true"
_signer = URLSafeTimedSerializer(SECRET_KEY)

# Pre-hash admin password at startup
_admin_hash = bcrypt.hashpw(ADMIN_PASSWORD.encode(), bcrypt.gensalt()) if ADMIN_PASSWORD else b""

# ── Scan-all state (in-memory, single-process) ────────────────────────────────
_scan_state: dict = {"running": False, "current": "", "done": [], "total": 0}

# ── Webhook constants ─────────────────────────────────────────────────────────
MAX_WEBHOOK_ATTEMPTS  = 5
WEBHOOK_RETRY_MINUTES = 10


# ── Login rate limiting (in-memory, single-process) ───────────────────────────
import time as _time

_LOGIN_MAX_ATTEMPTS = 5          # failures allowed within the window
_LOGIN_WINDOW_SEC   = 300        # rolling window for counting failures
_LOGIN_LOCKOUT_SEC  = 900        # lockout duration once tripped
_login_failures: dict[str, list[float]] = {}
_login_locked:   dict[str, float]       = {}


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _login_lockout_remaining(key: str) -> int:
    """Return seconds remaining on an active lockout for *key*, else 0."""
    until = _login_locked.get(key)
    if until and until > _time.time():
        return int(until - _time.time())
    if until:
        _login_locked.pop(key, None)  # expired
    return 0


def _record_login_failure(key: str) -> None:
    now = _time.time()
    fails = [t for t in _login_failures.get(key, []) if now - t < _LOGIN_WINDOW_SEC]
    fails.append(now)
    _login_failures[key] = fails
    if len(fails) >= _LOGIN_MAX_ATTEMPTS:
        _login_locked[key] = now + _LOGIN_LOCKOUT_SEC
        _login_failures.pop(key, None)
        logger.warning(f"[login] {key} locked out for {_LOGIN_LOCKOUT_SEC}s after {len(fails)} failures.")


def _clear_login_failures(key: str) -> None:
    _login_failures.pop(key, None)
    _login_locked.pop(key, None)


# ── CSRF protection (double-submit cookie) ────────────────────────────────────
import hmac as _hmac
import secrets as _secrets

CSRF_COOKIE = "csrf_token"


def _csrf_valid(request: Request, submitted: str | None) -> bool:
    cookie = request.cookies.get(CSRF_COOKIE)
    return bool(cookie and submitted and _hmac.compare_digest(cookie, submitted))


async def _csrf_header(request: Request) -> None:
    """CSRF guard for fetch()/XHR calls — token travels in the X-CSRF-Token header."""
    if not _csrf_valid(request, request.headers.get("x-csrf-token")):
        raise HTTPException(status_code=403, detail="CSRF validation failed")


async def _csrf_form(request: Request, csrf_token: str = Form("")) -> None:
    """CSRF guard for HTML <form> posts — token travels in a hidden csrf_token field."""
    if not _csrf_valid(request, csrf_token):
        raise HTTPException(status_code=403, detail="CSRF validation failed")


def _sign(value: str) -> str:
    return _signer.dumps(value)


def _unsign(token: str | None, max_age: int = 86400 * 30) -> str | None:
    if not token:
        return None
    try:
        return _signer.loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None


def _get_admin_client_id(request: Request) -> int | None:
    token = request.cookies.get("admin_client_id")
    if not token:
        return None
    val = _unsign(token)
    try:
        return int(val) if val else None
    except (TypeError, ValueError):
        return None


# ── Admin identity ────────────────────────────────────────────────────────────
# Each person signs in with "Sign in with Google"; only emails on the Team list
# (admin_users table) get in. The shared ADMIN_PASSWORD only works while nobody
# is on the Team list or Google sign-in isn't configured yet (first-time setup),
# or when ADMIN_RECOVERY=true is set to get back in after a lockout.
# The session cookie carries "u:<user id>:<session_version>"; bumping the
# version (deactivate, "sign out everywhere") signs that person out everywhere.
GOOGLE_LOGIN_CLIENT_ID = os.getenv("GOOGLE_LOGIN_CLIENT_ID", "").strip()
GOOGLE_LOGIN_CLIENT_SECRET = os.getenv("GOOGLE_LOGIN_CLIENT_SECRET", "").strip()
# Active users are cached in memory (single process) so _is_admin stays sync.
ADMIN_RECOVERY = os.getenv("ADMIN_RECOVERY", "").lower() == "true"
_SHARED_SESSION = "shared"
_admin_users: dict[int, dict] = {}       # id -> {id, name, email, session_version}
_admin_users_loaded = False
# Secure cookies in production (Railway serves HTTPS); plain HTTP locally.
_COOKIE_SECURE = bool(os.getenv("RAILWAY_ENVIRONMENT"))


async def _reload_admin_users() -> None:
    global _admin_users_loaded
    users = await list_admin_users()
    _admin_users.clear()
    for u in users:
        if u["is_active"]:
            _admin_users[u["id"]] = {k: u[k] for k in ("id", "name", "email", "session_version")}
    _admin_users_loaded = True


def _google_login_configured() -> bool:
    return bool(GOOGLE_LOGIN_CLIENT_ID and GOOGLE_LOGIN_CLIENT_SECRET)


def _shared_login_allowed() -> bool:
    # Never lock everyone out: the shared password keeps working until there is
    # both someone on the Team list and a working Google sign-in.
    return ADMIN_RECOVERY or not _google_login_configured() or (_admin_users_loaded and not _admin_users)


def _current_admin(request: Request) -> dict | None:
    """The signed-in person ({id, name, email}), or None if not signed in."""
    val = _unsign(request.cookies.get("admin_session"))
    if not val:
        return None
    if val == _SHARED_SESSION:
        return {"id": None, "name": "Shared admin login", "email": None} if _shared_login_allowed() else None
    try:
        _, uid, ver = val.split(":")
        user = _admin_users.get(int(uid))
    except (ValueError, TypeError):
        return None
    if not user or user["session_version"] != int(ver):
        return None
    return {k: user[k] for k in ("id", "name", "email")}


def _is_admin(request: Request) -> bool:
    return _current_admin(request) is not None


async def _log(request: Request, action: str, client_id: int | None = None,
               lead_id: str | None = None, detail: str | None = None, who: dict | None = None) -> None:
    """Record an admin action. Never raises: logging must not break the action.
    Pass `who` when the action itself changes the person's session (team changes)."""
    try:
        who = who or _current_admin(request) or {}
        await log_activity(who.get("id"), who.get("name"), action, client_id, lead_id, detail)
    except Exception as e:
        logger.warning(f"[activity] could not record {action}: {e}")


# ── Client portal identity ────────────────────────────────────────────────────
# Clients' people sign in with a one-time link emailed to them (portal_users).
# Their cookie carries "pu:<user id>:<session_version>". A client with no portal
# users still uses its shared portal password (cookie = the client's slug); once
# it has one, the shared password and old shared sessions stop working.
_portal_users: dict[int, dict] = {}   # active users: id -> {id, client_id, client_slug, client_name, name, email, session_version}
_portal_user_slugs: set[str] = set()  # clients that have at least one active portal user
PORTAL_LINK_MINUTES = 20


async def _reload_portal_users() -> None:
    users = await list_portal_users()
    _portal_users.clear()
    _portal_user_slugs.clear()
    for u in users:
        if u["is_active"]:
            _portal_users[u["id"]] = {k: u[k] for k in ("id", "client_id", "client_slug", "client_name",
                                                         "name", "email", "session_version")}
            _portal_user_slugs.add(u["client_slug"])


def _current_portal_user(request: Request) -> dict | None:
    val = _unsign(request.cookies.get("portal_session")) or ""
    if not val.startswith("pu:"):
        return None
    try:
        _, uid, ver = val.split(":")
        user = _portal_users.get(int(uid))
    except (ValueError, TypeError):
        return None
    return user if user and user["session_version"] == int(ver) else None


def _portal_slug(request: Request) -> str | None:
    """The client slug this browser is signed in to, or None."""
    val = _unsign(request.cookies.get("portal_session"))
    if not val:
        return None
    if val.startswith("pu:"):
        user = _current_portal_user(request)
        return user["client_slug"] if user else None
    # Shared-password session: only valid while the client has no portal users.
    return None if val in _portal_user_slugs else val


_scheduler = AsyncIOScheduler()


async def _scheduled_sync():
    """Every 2 hours, 8 AM–8 PM Eastern: syncs every active client from the Google Ads API."""
    if _scan_state["running"]:
        logger.info("[scheduler] Auto-sync skipped — scan already in progress.")
        return
    if not SYNC_ENABLED:
        return
    clients = await get_all_clients()
    eligible = [c for c in clients if _can_sync(c)]
    if not eligible:
        logger.info("[scheduler] Auto-sync skipped — no clients configured.")
        return
    logger.info(f"[scheduler] Auto-sync starting for {len(eligible)} client(s)...")
    await _scan_all_clients_task(eligible)
    # Spend any leftover daily IPQS quota rating historical caller numbers.
    await _drip_phone_lookups()
    await alerts.note_auto_sync_finished()
    await _run_alert_checks()


async def _run_digests() -> None:
    await digest.run(BASE_URL)


async def _run_retention() -> None:
    result = await retention.run()
    try:
        await delete_old_portal_login_links()
    except Exception as e:
        logger.warning(f"[retention] could not clear old sign-in links: {e}")
    for name in result["deleted_clients"]:
        try:
            if alerts.email_configured():
                await alerts.send_email(f"LSA Analyzer: {name}'s data was deleted",
                                        f"{name} was offboarded 30+ days ago. Its leads, recordings, notes and "
                                        f"metrics have now been permanently deleted.\n\nIf you haven't already, "
                                        f"unlink its account from the Google Ads manager account.")
        except Exception as e:
            logger.warning(f"[retention] deletion email failed: {e}")


async def _run_alert_checks() -> None:
    """Every 30 min and after each auto-sync: email new / ongoing / resolved problems."""
    await alerts.run_checks(SYNC_ENABLED, BASE_URL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await _reload_admin_users()
    await _reload_portal_users()

    # Webhook retry checker — always active (works on Railway and locally)
    _scheduler.add_job(
        _process_webhook_retries, "interval", minutes=5,
        id="webhook_retries", misfire_grace_time=60,
    )
    _scheduler.add_job(
        _run_alert_checks, "interval", minutes=30,
        id="alert_checks", misfire_grace_time=600,
    )
    # Client email digests: daily ones every morning, weekly ones on Mondays.
    _scheduler.add_job(
        _run_digests, CronTrigger(hour=8, minute=0, timezone=_EASTERN),
        id="digests", misfire_grace_time=3600,
    )
    # Retention (13 months) + deleting offboarded clients after 30 days.
    _scheduler.add_job(
        _run_retention, CronTrigger(hour=3, minute=0, timezone=_EASTERN),
        id="retention", misfire_grace_time=3600,
    )
    if SYNC_ENABLED:
        # Every 2 hours, 8am–8pm Eastern (8,10,12,14,16,18,20 = 7 runs/day).
        # Pinned to Eastern because the server (Railway) runs in UTC.
        _scheduler.add_job(
            _scheduled_sync,
            CronTrigger(hour="8-20/2", minute=0, timezone=_EASTERN),
            id="auto_sync", misfire_grace_time=300,
        )
        logger.info("[scheduler] Auto-sync scheduled every 2 hours, 8 am–8 pm Eastern.")

    # Demo accounts: slide synthetic dates forward so they always look current.
    _scheduler.add_job(
        _roll_demo_dates,
        CronTrigger(hour=1, minute=0, timezone=_EASTERN),
        id="demo_roll", misfire_grace_time=3600,
    )
    _scheduler.start()
    logger.info("[scheduler] Webhook retry checker active (every 5 min).")
    from app import phone_lookup as _pl
    if _pl.enabled():
        logger.info("[phone-lookup] IPQS enabled — caller reputation checks active.")
    else:
        logger.warning("[phone-lookup] IPQS_API_KEY not set in this environment — "
                       "caller reputation checks are DISABLED.")
    await _roll_demo_dates()   # also catch up immediately on boot
    try:
        n = await backfill_api_usage(
            utc_floor(_datetime.now(_EASTERN).date() - timedelta(days=90)),
            {"transcribe_min": usage.TRANSCRIBE_PER_MIN, "mini_in": usage.MINI_IN_PER_TOKEN,
             "mini_out": usage.MINI_OUT_PER_TOKEN})
        if n:
            logger.info(f"[usage] Estimated {n} day(s) of past API usage from stored leads.")
    except Exception as e:
        logger.warning(f"[usage] Backfill failed: {e}")
    yield
    if _scheduler.running:
        _scheduler.shutdown(wait=False)
    await close_db()


app = FastAPI(title="Triple Take", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


@app.middleware("http")
async def _ensure_csrf_cookie(request: Request, call_next):
    """Issue a CSRF token cookie (readable by JS) whenever one isn't present."""
    response = await call_next(request)
    if not request.cookies.get(CSRF_COOKIE):
        response.set_cookie(
            CSRF_COOKIE, _secrets.token_urlsafe(32),
            samesite="lax", max_age=86400 * 30, path="/",
        )
    return response


def _fmt_call_date(date_str: str | None) -> str:
    """Format a call_date string (ISO or legacy) as 'Thu, May 22 at 3:14 PM'."""
    if not date_str:
        return "—"
    formats = [
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%m/%d/%y %I:%M %p",
        "%B %d, %Y %I:%M %p",  # after stripping " at "
        "%b %d, %Y %I:%M %p",  # abbreviated month (detail-page fallback)
    ]
    dt = None
    for fmt in formats:
        s = date_str.replace(" at ", " ")
        try:
            dt = _datetime.strptime(s, fmt)
            break
        except ValueError:
            continue
    if dt is None:
        return date_str  # fallback: show raw string
    day = dt.strftime("%a")
    month_day = dt.strftime("%b ") + str(dt.day)
    time = dt.strftime("%I:%M %p").lstrip("0")
    return f"{day}, {month_day} at {time}"


templates.env.filters["fmt_call_date"] = _fmt_call_date   # naive-Eastern timestamps
templates.env.filters["fmt_lead_time"] = fmt_lead_time    # naive-UTC: call_date, webhook attempts


def _fmt_activity_time(dt) -> str:
    """Activity-log timestamps (timestamptz) shown in Eastern, e.g. 'Dec 1, 3:20 PM'."""
    if not dt:
        return ""
    return dt.astimezone(_EASTERN).strftime("%b %-d, %-I:%M %p")


templates.env.filters["fmt_activity_time"] = _fmt_activity_time


def _google_account_id(lead_list_url: str | None) -> str | None:
    """Extract the Google customer ID (cid) from a client's lead list URL."""
    if not lead_list_url:
        return None
    from urllib.parse import parse_qs, urlparse
    cid = (parse_qs(urlparse(lead_list_url).query).get("cid") or [None])[0]
    return cid


templates.env.filters["google_account_id"] = _google_account_id


# ── Shared template context helpers ──────────────────────────────────────────

async def _admin_context(request: Request) -> dict:
    """Base context injected into every admin page."""
    clients = await get_all_clients()
    client_id = _get_admin_client_id(request)
    if not client_id and clients:
        client_id = clients[0]["id"]
    current_client = next((c for c in clients if c["id"] == client_id), None)
    current_admin = _current_admin(request)
    base = BASE_URL or str(request.base_url).rstrip("/")
    return {
        "all_clients": clients,
        "current_client": current_client,
        "portal_mode": False,
        "base_url": base,
        "sync_enabled": SYNC_ENABLED,
        "current_admin": current_admin,
        "portal_user_slugs": _portal_user_slugs,
        # Signed in with the shared password: nudge toward personal logins.
        "shared_admin_session": bool(current_admin) and current_admin.get("id") is None,
    }


# ── Pipeline helpers ──────────────────────────────────────────────────────────

_UNKNOWN_NAMES = {"unknown caller", "unknown", ""}

def _best_caller_name(lead: dict) -> str | None:
    """
    Return the best Google-provided name for a lead, or None.
    - For phone leads: uses caller_name (rare) or skips — phone number is not a name.
    - For message leads: uses caller_name (new scraper) or falls back to caller_phone
      (old scraper stored name there by mistake).
    """
    name = (lead.get("caller_name") or "").strip()
    if name and name.lower() not in _UNKNOWN_NAMES:
        return name
    # Legacy: message leads scraped before the fix had name stored in caller_phone
    if lead.get("lead_type") == "message":
        phone_field = (lead.get("caller_phone") or "").strip()
        if phone_field and any(c.isalpha() for c in phone_field):
            return phone_field
    return None


# Plain-English descriptions of what the AI flagged, keyed by spam_type.
_SPAM_TYPE_PHRASES = {
    "robocall":      "this sounds like an automated robocall or recorded message",
    "solicitor":     "the caller was selling a product or service to the business, not requesting help",
    "scam":          "the conversation shows signs of a scam attempt",
    "wrong_number":  "the caller appears to have reached the wrong number",
    "wrong_contact": "the caller appears to have reached the wrong number",
    "dead_air":      "the call had no meaningful conversation (dead air or immediate hang-up)",
    "gibberish":     "the message content was gibberish or nonsensical",
}


def _spam_verdict(score) -> str | None:
    """Short plain-English verdict from a spam_score (0-100)."""
    if score is None:
        return None
    if score >= 70:
        return "Likely spam"
    if score >= 40:
        return "Possibly spam"
    return "Looks legitimate"


templates.env.filters["spam_verdict"] = _spam_verdict


def _from_json(text):
    """Parse a JSON string stored on a lead; returns None when absent/invalid."""
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


templates.env.filters["from_json"] = _from_json


@usage.for_client
async def _score_spam(client_id: int, lead_id: str) -> None:
    """
    Best-effort caller/spam rating for an analysed lead. Never raises.

    Blends three signals into a 0-100 spam_score (+ human-readable reasons):
      1. AI transcript classification (spam_likelihood in analysis_json)
      2. IPQS caller-number reputation (skipped for Google tracking numbers)
      3. Cross-account history — the same caller hitting multiple unrelated
         client accounts is a near-certain spam signal unique to our data.
    """
    try:
        lead = await get_lead(client_id, lead_id)
        if not lead:
            return
        client = await get_client(client_id)
        if client and client.get("is_demo"):
            # Demo accounts carry curated spam scores from the seeder. Their
            # fictional 555-01xx numbers are unroutable, so IPQS rates them
            # fraud_score 100 — which would flag nearly every demo lead and
            # waste real lookup quota.
            return
        reasons: list[str] = []
        signals: list[dict] = []       # every check we ran, pass or fail
        score = 0

        # 1) AI transcript signal (primary evidence when a transcript exists)
        try:
            ad = json.loads(lead.get("analysis_json") or "{}")
        except Exception:
            ad = {}
        ai_spam = ad.get("spam_likelihood")
        if isinstance(ai_spam, (int, float)):
            score = max(score, int(ai_spam))
            if ai_spam >= 50:
                reasons.append(_SPAM_TYPE_PHRASES.get(
                    ad.get("spam_type"),
                    "the conversation reads like spam rather than a genuine inquiry"))
                signals.append({"check": "Conversation analysis", "status": "flag",
                                "detail": _SPAM_TYPE_PHRASES.get(ad.get("spam_type"), "reads like spam")})
            else:
                signals.append({"check": "Conversation analysis", "status": "pass",
                                "detail": "reads like a genuine inquiry"})
        elif lead.get("transcript"):
            signals.append({"check": "Conversation analysis", "status": "skip",
                            "detail": "not evaluated (analysed before spam detection was added)"})
        else:
            signals.append({"check": "Conversation analysis", "status": "skip",
                            "detail": "no transcript available for this lead"})

        # 2) Caller-number reputation (cached on the lead row; one lookup ever)
        lookup = None
        updates: dict = {}
        if lead.get("phone_lookup_json"):
            try:
                lookup = json.loads(lead["phone_lookup_json"])
            except Exception:
                lookup = None
        elif lead.get("caller_phone"):
            # Same number already rated on another lead (any account)? Reuse it
            # — repeat callers must never cost a second API credit.
            digits, had_ext = normalize_phone(lead["caller_phone"])
            cached = await find_cached_phone_lookup(digits) if digits and not had_ext else None
            if cached:
                try:
                    lookup = json.loads(cached)
                    updates["phone_lookup_json"] = cached
                except Exception:
                    lookup = None
            if lookup is None:
                lookup = await lookup_phone_reputation(lead["caller_phone"])
                if lookup:
                    updates["phone_lookup_json"] = phone_lookup_to_json(lookup)
        # Does the lead itself look like a real inquiry? A usable service request
        # plus a non-bottom quality score is strong evidence of a genuine customer,
        # and must outweigh weak number-reputation signals — plenty of real people
        # call from VoIP/Google Voice numbers that IPQS rates high-risk.
        genuine_inquiry = bool(ad.get("service_requested")) and (lead.get("qualification_score") or 0) >= 2

        if lookup:
            carrier = lookup.get("carrier") or "unknown carrier"
            line = (lookup.get("line_type") or "").lower() or "unknown line"
            if lookup.get("spammer") or lookup.get("recent_abuse"):
                # Hard abuse flags: reliable in practice, keep them strong.
                score = max(score, 75)
                reasons.append("this phone number has a history of spam or abuse")
                signals.append({"check": "Caller number reputation", "status": "flag",
                                "detail": f"known for spam/abuse — {line} line, {carrier}"})
            elif (lookup.get("fraud_score") or 0) >= 85 and not genuine_inquiry:
                # Weak signal on its own — only counts when nothing about the
                # conversation says "real customer".
                score = max(score, 50)
                reasons.append("this phone number has a high fraud-risk rating")
                if lookup.get("voip"):
                    reasons.append("the call came from an internet (VoIP) line, common for spam")
                signals.append({"check": "Caller number reputation", "status": "flag",
                                "detail": f"high fraud-risk rating — {line} line, {carrier}"})
            elif (lookup.get("fraud_score") or 0) >= 85:
                signals.append({"check": "Caller number reputation", "status": "note",
                                "detail": f"rated high-risk ({line} line, {carrier}), but the "
                                          f"conversation shows a genuine service request"})
            else:
                signals.append({"check": "Caller number reputation", "status": "pass",
                                "detail": f"no spam history — {line} line, {carrier}"})
            if lookup.get("valid") is False and not genuine_inquiry:
                score = max(score, 60)
                reasons.append("the phone number appears invalid")
        elif lead.get("caller_phone"):
            _d, _had_ext = normalize_phone(lead["caller_phone"])
            signals.append({"check": "Caller number reputation", "status": "skip",
                            "detail": ("call came through a tracking number, so the caller's own "
                                       "number isn't available to check") if _had_ext
                                      else "number not checked yet"})
        else:
            signals.append({"check": "Caller number reputation", "status": "skip",
                            "detail": "no caller number available"})

        # 3) Cross-account repeat caller
        digits, had_ext = normalize_phone(lead.get("caller_phone"))
        if digits and not had_ext:
            others = set()
            for cid, phone in await get_all_caller_phones():
                d, _ = normalize_phone(phone)
                if d == digits and cid != client_id:
                    others.add(cid)
            if others:
                score = min(100, score + 25)
                n = len(others)
                reasons.append(f"this caller has contacted {n} other unrelated "
                               f"business{'es' if n != 1 else ''} we monitor")
                signals.append({"check": "Cross-account history", "status": "flag",
                                "detail": f"this number also contacted {n} other unrelated "
                                          f"business{'es' if n != 1 else ''} we monitor"})
            else:
                signals.append({"check": "Cross-account history", "status": "pass",
                                "detail": "not seen contacting any other business we monitor"})
        else:
            signals.append({"check": "Cross-account history", "status": "skip",
                            "detail": "no direct caller number to compare"})

        await update_lead(client_id, lead_id, {
            **updates,
            "spam_score": score,
            "spam_reasons": "; ".join(reasons) or None,
            "spam_signals": json.dumps(signals),
        })
        if score >= 50:
            logger.info(f"[spam] Lead {lead_id} scored {score}: {'; '.join(reasons)}")
    except Exception as e:
        logger.warning(f"[spam] Scoring failed for lead {lead_id}: {e}")


async def _roll_demo_dates() -> None:
    """
    Keep demo accounts looking live: slide every synthetic lead and impression
    day forward so the newest lead always lands on today. Runs at startup and
    once a day. No-op when already current. Never raises.
    """
    try:
        moved = await convert_demo_call_dates_to_utc()
        if moved:
            logger.info(f"[demo] Stored {moved} demo call time(s) in UTC, like real leads.")
        today = _datetime.now(_EASTERN).date()
        for client in await get_all_clients():
            if not client.get("is_demo"):
                continue
            newest = await get_max_lead_date(client["id"])
            if not newest:
                continue
            gap = (today - lead_day(newest)).days
            if gap <= 0:
                continue
            await shift_client_dates(client["id"], gap)
            await update_client(client["id"], {
                "last_synced_at": _datetime.now(_EASTERN).strftime("%Y-%m-%dT%H:%M:%S"),
                "r30_updated_at": _datetime.now(_EASTERN).strftime("%Y-%m-%dT%H:%M:%S"),
            })
            logger.info(f"[demo] Rolled {client['slug']} forward {gap} day(s).")
    except Exception as e:
        logger.warning(f"[demo] Date roll-forward failed: {e}")


async def _drip_phone_lookups(max_lookups: int = 20) -> None:
    """
    Spend leftover daily IPQS quota rating historical leads that never got a
    number lookup. Runs at most ONCE per calendar day, spends at most
    `max_lookups` attempts (the free tier is 35/day; the rest is left for new
    leads), and stops at the first sign of a quota/credit refusal. Newest calls
    first, across all clients. Self-healing: once history is covered this
    no-ops. Never raises.
    """
    from app import phone_lookup as _pl
    if not _pl.enabled() or _pl.blocked():
        return
    try:
        today = _datetime.now(_EASTERN).date().isoformat()
        if await get_setting("phone_drip_last_date") == today:
            return
        await set_setting("phone_drip_last_date", today)
        candidates: list[tuple[str, int, str]] = []  # (call_date, client_id, lead_id)
        for c in await get_all_clients():
            if c.get("is_demo") or not c.get("is_active", 1):
                continue  # skip synthetic demo numbers and dormant accounts
            for l in await get_all_leads(c["id"], limit=1000, offset=0):
                if l.get("phone_lookup_json"):
                    continue
                digits, ext = _pl.normalize_phone(l.get("caller_phone"))
                if not digits or ext:
                    continue
                candidates.append((l.get("call_date") or "", c["id"], l["id"]))
        if not candidates:
            return
        candidates.sort(reverse=True)  # newest first
        done = failures = 0
        # Hard cap on ATTEMPTS, not successes — a failed attempt still costs a
        # credit, so there is no such thing as free headroom.
        for _, cid, lid in candidates[:max_lookups]:
            if _pl.blocked() or failures >= 2:
                break
            await _score_spam(cid, lid)
            lead = await get_lead(cid, lid)
            if lead and lead.get("phone_lookup_json"):
                done += 1
                failures = 0
            else:
                failures += 1
        logger.info(f"[spam] Lookup drip: rated {done} historical number(s), "
                    f"{len(candidates) - done} still pending"
                    f"{' — paused (quota/credits)' if _pl.blocked() else ''}.")
    except Exception as e:
        logger.warning(f"[spam] Lookup drip failed: {e}")


@usage.for_client
async def _process_lead(client_id: int, lead_id: str):
    """Full pipeline: scrape → (transcribe if phone) → analyze."""
    lead = await get_lead(client_id, lead_id)
    if not lead:
        logger.error(f"Lead {lead_id} not found for client {client_id}")
        return

    client = await get_client(client_id)
    if not client:
        return

    is_message = lead.get("lead_type") == "message"

    # ── Scrape step ───────────────────────────────────────────────────────────
    # For phone leads: download audio. For message leads: extract conversation.
    audio_on_disk = lead.get("audio_path") and Path(lead["audio_path"]).exists()
    needs_scrape = lead.get("scrape_status") != "completed" or (not is_message and not audio_on_disk)
    if needs_scrape:
        await update_lead(client_id, lead_id, {"scrape_status": "in_progress"})
        if _uses_ads_api(client):
            try:
                recs = await ads_api.fetch_leads(ads_api.normalize_customer_id(client["ads_customer_id"]),
                                                 lead_id=lead_id)
                scrape_result = (await _materialize_api_lead(client, recs[0]) if recs else
                                 {"scrape_status": "failed", "error_message": "Lead not found in Google Ads"})
            except Exception as e:
                scrape_result = {"scrape_status": "failed", "error_message": str(e)[:300]}
            scrape_result.pop("id", None)
        else:
            scrape_result = {"scrape_status": "failed",
                             "error_message": "Client isn't linked to Google Ads: set its Google Ads account on the Clients page."}
        await update_lead(client_id, lead_id, scrape_result)
        if scrape_result.get("scrape_status") != "completed":
            return
        lead = await get_lead(client_id, lead_id)

    # ── Transcription step (phone leads only) ─────────────────────────────────
    if not is_message and (lead.get("transcription_status") != "completed" or not lead.get("transcript")):
        audio_path = lead.get("audio_path")
        if not audio_path:
            await update_lead(client_id, lead_id, {
                "transcription_status": "failed",
                "error_message": "No audio path",
            })
            return
        await update_lead(client_id, lead_id, {"transcription_status": "in_progress"})
        transcription_result = await transcribe_audio(audio_path, client.get("business_type"),
                                                    lead.get("call_duration_seconds"))
        await update_lead(client_id, lead_id, transcription_result)
        if transcription_result.get("transcription_status") != "completed":
            return
        lead = await get_lead(client_id, lead_id)

    # ── Analysis step ─────────────────────────────────────────────────────────
    if lead.get("analysis_status") != "completed":
        await update_lead(client_id, lead_id, {"analysis_status": "in_progress"})
        analysis_result = await analyze_transcript(lead.get("transcript", ""), lead)
        google_name = _best_caller_name(lead)
        if google_name:
            analysis_result["contact_name"] = google_name
        await update_lead(client_id, lead_id, analysis_result)
        if analysis_result.get("analysis_status") == "completed":
            await _score_spam(client_id, lead_id)
            await _trigger_webhook_for_lead(client_id, lead_id)


async def _persist_and_process_lead(client_id: int, lead: dict) -> None:
    """Save + process each lead the instant it is read, so a mid-sync crash
    never discards work already done. Shared by the scraper and the API source."""
    existing = await get_lead(client_id, lead["id"])
    already_done = existing and existing.get("analysis_status") == "completed"
    # If Google gave us a real name and contact_name not already set, copy it over
    google_name = _best_caller_name(lead)
    if google_name and not (existing and existing.get("contact_name")):
        lead["contact_name"] = google_name
    await upsert_lead(client_id, lead)
    if already_done:
        logger.info(f"Lead {lead['id']} already analyzed, skipping")
        return
    is_message = lead.get("lead_type") == "message"
    if lead.get("scrape_status") == "completed" and (lead.get("audio_path") or is_message):
        await _transcribe_and_analyze(client_id, lead["id"])
    elif lead.get("scrape_status") == "completed":
        # Missed calls (no audio, no transcript) skip the analyze pipeline and
        # thus never got spam-scored — but phone-reputation and cross-account
        # signals don't need a transcript, and these calls matter most. Score
        # them directly.
        await _score_spam(client_id, lead["id"])


# ── Google Ads API source (accounts Google moved to pay-per-lead PMax) ────────

def _uses_ads_api(client: dict) -> bool:
    """A client syncs from the Google Ads API once its Ads customer id is known.
    The API serves leads whether or not Google has moved the account to
    pay-per-lead yet, so it is the only path (the browser inbox scraper was
    retired in Dec 2026)."""
    return bool(ads_api.normalize_customer_id(client.get("ads_customer_id")))


def _can_sync(client: dict) -> bool:
    """Active, real clients sync from the Google Ads API. A client without an Ads
    customer id is still tried: it may be matched from its existing leads."""
    if client.get("is_demo") or not client.get("is_active", 1) or client.get("offboarded_at"):
        return False
    return ads_api.enabled()


# client_id → time of the last failed match, so a client whose leads aren't in
# any reachable account isn't re-searched across every account on every sync.
_ads_match_misses: dict[int, float] = {}


async def _try_match_ads_account(client: dict) -> bool:
    """
    Find the Google Ads account holding this client's leads (by looking its most
    recent lead ids up across the manager's accounts) and switch the client to
    the API for good. Mutates `client`. Returns True when the client uses the API.
    """
    if _uses_ads_api(client):
        return True
    if client.get("is_demo") or not ads_api.enabled():
        return False
    if _time.time() - _ads_match_misses.get(client["id"], 0) < 12 * 3600:
        return False
    recent = await get_all_leads(client["id"], limit=5, offset=0)
    ids = [str(l["id"]) for l in recent]
    try:
        cid = await ads_api.find_customer_for_leads(ids) if ids else None
    except Exception as e:
        logger.warning(f"[{client['slug']}] Google Ads account match failed: {e}")
        cid = None
    if not cid:
        _ads_match_misses[client["id"]] = _time.time()
        logger.info(f"[{client['slug']}] No Google Ads account holds this client's leads"
                    f"{'' if ids else ' (no leads stored yet)'}; pick its account on the Clients page.")
        return False
    await update_client(client["id"], {"ads_customer_id": cid})
    client["ads_customer_id"] = cid
    logger.info(f"[{client['slug']}] Matched to Google Ads account {cid} by lead id — "
                f"syncing from the Google Ads API from now on.")
    return True


async def _materialize_api_lead(client: dict, rec: dict) -> dict:
    """
    A normalized API lead → a full lead record, in the shape the scraper emits:
    phone leads get their recording downloaded (local disk + R2); calls with no
    recording are recorded as missed; message leads carry their thread as the
    transcript.
    """
    lead = {k: v for k, v in rec.items() if not k.startswith("_")}
    now = _datetime.now(_timezone.utc).replace(tzinfo=None).isoformat()
    if lead["lead_type"] == "message":
        if lead.get("transcript"):
            lead.update({"is_answered": 1, "scrape_status": "completed",
                         "transcription_status": "completed", "scraped_at": now})
        else:
            lead.update({"scrape_status": "failed", "error_message": "No message text in Google Ads yet"})
        return lead
    url = rec.get("_recording_url")
    if not url:
        lead.update({
            "is_answered": 0,
            "scrape_status": "completed",
            "transcription_status": "completed",
            "analysis_status": "completed",
            "call_summary": "Missed call — no recording available.",
            "scraped_at": now,
        })
        return lead
    try:
        audio = await ads_api.download_recording(url)
    except Exception as e:
        lead.update({"scrape_status": "failed", "error_message": str(e)[:300]})
        return lead
    audio_dir = Path(os.getenv("AUDIO_DIR", "audio")) / client["slug"]
    audio_dir.mkdir(parents=True, exist_ok=True)
    audio_path = audio_dir / f"{lead['id']}.mp3"
    audio_path.write_bytes(audio)
    r2_key = f"{client['slug']}/{lead['id']}.mp3"
    uploaded = await r2_upload(str(audio_path), r2_key)
    lead.update({
        "audio_url": r2_key if uploaded else None,
        "audio_path": str(audio_path),
        "is_answered": 1,
        "scrape_status": "completed",
        "transcription_status": "pending",
        "analysis_status": "pending",
        "scraped_at": now,
    })
    return lead


async def _sync_via_ads_api(client: dict, max_leads: int = 50, days: int = 30) -> None:
    """Read the client's leads from the Google Ads API, then transcribe + analyze."""
    client_id = client["id"]
    cid = ads_api.normalize_customer_id(client.get("ads_customer_id"))
    count_before = await get_leads_count(client_id)
    try:
        recs = await ads_api.fetch_leads(cid, days=days)
    except Exception as e:
        logger.error(f"[{client['slug']}] Google Ads API lead read failed: {e}")
        await alerts.note_sync_error(client, f"Google Ads API lead read failed: {e}")
        return
    await alerts.clear_sync_error(client)
    logger.info(f"[{client['slug']}] Google Ads API: {len(recs)} lead(s) in the last {days} days.")
    for rec in recs[:max_leads]:
        try:
            existing = await get_lead(client_id, rec["id"])
            if existing and existing.get("analysis_status") == "completed":
                # Done already — only keep Google's charge state and "rated"
                # flag current (charged → credited after a credit, a rating
                # made in the Google Ads Leads page, etc.).
                fresh = {k: rec[k] for k in ("charge_status", "google_feedback_submitted")
                         if rec.get(k) is not None and rec[k] != existing.get(k)}
                if fresh:
                    await update_lead(client_id, rec["id"], fresh)
                continue
            lead = await _materialize_api_lead(client, rec)
            if existing:
                # Keep anything the pipeline already finished for this lead.
                for k in ("transcription_status", "analysis_status"):
                    if existing.get(k) == "completed":
                        lead.pop(k, None)
            await _persist_and_process_lead(client_id, lead)
        except Exception as e:
            logger.exception(f"[{client['slug']}] Lead {rec.get('id')}: API sync error: {e}")
    new_leads = max(0, await get_leads_count(client_id) - count_before)
    logger.info(f"[{client['slug']}] Google Ads API sync complete. {new_leads} new lead(s).")
    await _finish_sync(client, new_leads)


async def _finish_sync(client: dict, new_leads: int) -> None:
    # Accumulate today's new leads across all syncs; reset if it's a new day
    today = _datetime.now(_EASTERN).strftime("%Y-%m-%d")
    fresh = await get_client(client["id"])
    last_date = (fresh.get("last_synced_at") or "")[:10]
    daily_total = ((fresh.get("last_sync_new_leads") or 0) + new_leads) if last_date == today else new_leads

    await update_client(client["id"], {
        "last_synced_at": _datetime.now(_EASTERN).strftime("%Y-%m-%dT%H:%M:%S"),
        "last_sync_new_leads": daily_total,
    })

    # Capture yesterday's ad-impressions count (a completed day) — best-effort.
    await _capture_impressions(client, _datetime.now(_EASTERN).date() - timedelta(days=1))
    # Refresh the rolling 30-day spend / charged-leads snapshot — best-effort.
    await _capture_account_summary(client)


async def _scrape_and_process_all(client: dict, max_leads: int = 50):
    """Sync a client's leads from the Google Ads API, then transcribe + analyze.
    (Name kept from the inbox-scraper days; that path was retired in Dec 2026.)"""
    if await _try_match_ads_account(client):
        return await _sync_via_ads_api(client, max_leads=max_leads)
    logger.info(f"[{client['slug']}] Skipped: not linked to a Google Ads account.")
    await alerts.note_sync_error(client, "Not synced: the client isn't linked to a Google Ads account. Link its "
                                         "account under the manager account, then pick it on the Clients page.")


async def _capture_impressions(client: dict, target_date) -> None:
    """Best-effort: scrape and store one day's ad impressions. Never raises."""
    if _uses_ads_api(client):
        # The API answers for a whole range at once, so refresh the last 14 days
        # (fills any day a failed sync missed). Days absent from the API had
        # zero impressions — Google omits all-zero rows.
        try:
            start = target_date - timedelta(days=13)
            m = await ads_api.fetch_metrics(ads_api.normalize_customer_id(client["ads_customer_id"]),
                                            start, target_date)
            for i in range(14):
                d = (start + timedelta(days=i)).isoformat()
                await upsert_daily_metric(client["id"], d, m["daily_impressions"].get(d, 0))
            logger.info(f"[{client['slug']}] Stored API impressions {start}..{target_date}.")
        except Exception as e:
            logger.warning(f"[{client['slug']}] API impressions capture failed: {e}")
        return


async def _capture_account_summary(client: dict) -> None:
    """Best-effort: refresh the rolling 30-day spend + charged-leads totals. Never raises."""
    if _uses_ads_api(client):
        try:
            cid = ads_api.normalize_customer_id(client["ads_customer_id"])
            end = _datetime.now(_EASTERN).date()
            m = await ads_api.fetch_metrics(cid, end - timedelta(days=29), end)
            leads = await ads_api.fetch_leads(cid, days=30)
            charged = sum(1 for l in leads if l.get("charge_status") == "Charged")
            await update_client(client["id"], {
                "r30_spend": m["cost"],
                "r30_leads": charged,
                "r30_updated_at": _datetime.now(_EASTERN).strftime("%Y-%m-%dT%H:%M:%S"),
            })
            logger.info(f"[{client['slug']}] Stored API 30-day summary: spend={m['cost']} leads={charged}.")
        except Exception as e:
            logger.warning(f"[{client['slug']}] API account-summary capture failed: {e}")
        return


@usage.for_client
async def _transcribe_and_analyze(client_id: int, lead_id: str):
    lead = await get_lead(client_id, lead_id)
    if not lead:
        return

    is_message = lead.get("lead_type") == "message"

    # Transcription — phone leads only
    if not is_message and (lead.get("transcription_status") != "completed" or not lead.get("transcript")):
        audio_path = lead.get("audio_path")
        if not audio_path:
            return
        client = await get_client(client_id)
        await update_lead(client_id, lead_id, {"transcription_status": "in_progress"})
        result = await transcribe_audio(audio_path, (client or {}).get("business_type"),
                                       lead.get("call_duration_seconds"))
        await update_lead(client_id, lead_id, result)
        if result.get("transcription_status") != "completed":
            return
        lead = await get_lead(client_id, lead_id)

    if lead.get("analysis_status") != "completed":
        await update_lead(client_id, lead_id, {"analysis_status": "in_progress"})
        result = await analyze_transcript(lead.get("transcript", ""), lead)
        google_name = _best_caller_name(lead)
        if google_name:
            result["contact_name"] = google_name
        await update_lead(client_id, lead_id, result)
        if result.get("analysis_status") == "completed":
            await _score_spam(client_id, lead_id)
            await _trigger_webhook_for_lead(client_id, lead_id)


def _enrich_leads(leads: list[dict]) -> list[dict]:
    for lead in leads:
        if lead.get("analysis_json"):
            try:
                lead["analysis_data"] = json.loads(lead["analysis_json"])
            except Exception:
                lead["analysis_data"] = {}
    return leads


async def _get_week_chart_data(client_id: int) -> tuple[str, str, bool]:
    """Return (chart_leads_json, weeks_json, has_impressions) for the past 6 Sun–Sat weeks."""
    today_et = _datetime.now(_EASTERN).date()
    days_since_sunday = (today_et.weekday() + 1) % 7
    week_start  = today_et - timedelta(days=days_since_sunday)   # Sunday of current week
    range_start = week_start - timedelta(weeks=5)                 # 6 weeks total
    range_end   = week_start + timedelta(days=6)

    all_recent = _enrich_leads(await get_all_leads(client_id, limit=500, offset=0))
    chart_leads = []
    for lead in all_recent:
        d = lead_day(lead.get("call_date"))
        if not d or not (range_start <= d <= range_end):
            continue
        ad = lead.get("analysis_data") or {}
        chart_leads.append({
            "id":           str(lead["id"]),
            "date":         d.isoformat(),
            "lead_type":    lead.get("lead_type") or "phone",
            "is_answered":  lead.get("is_answered"),
            "caller_name":  lead.get("caller_name") or "",
            "contact_name": lead.get("contact_name") or "",
            "service":      ad.get("service_requested") or "",
        })

    impressions = await get_daily_metrics(
        client_id, range_start.isoformat(), range_end.isoformat()
    )

    day_names = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    all_weeks = []
    for w in range(6):   # w=0 oldest (5 weeks ago), w=5 current week
        ws = week_start - timedelta(weeks=5 - w)
        we = ws + timedelta(days=6)
        days = []
        for i in range(7):
            d = ws + timedelta(days=i)
            days.append({
                "date":        d.isoformat(),
                "day":         day_names[i],
                "md":          f"{d.month}/{d.day}",
                "is_today":    d == today_et,
                "impressions": impressions.get(d.isoformat()),
            })
        all_weeks.append({
            "week_start": ws.isoformat(),
            "week_end":   we.isoformat(),
            "days":       days,
        })

    has_impressions = any(v is not None for v in impressions.values())
    return json.dumps(chart_leads), json.dumps(all_weeks), has_impressions


# ── Webhook helpers ───────────────────────────────────────────────────────────

async def _trigger_webhook_for_lead(client_id: int, lead_id: str) -> None:
    """Fire-and-record a webhook push for a freshly analysed lead."""
    client = await get_client(client_id)
    if not client or not (client.get("webhook_url") or "").strip():
        return  # not configured

    # No duplicates — skip if a successful or in-flight delivery already exists
    existing = await get_webhook_delivery(client_id, lead_id)
    if existing and existing["status"] in ("success", "pending", "retrying"):
        logger.info(f"[webhook] Lead {lead_id}: delivery already '{existing['status']}', skipping.")
        return

    delivery = await create_webhook_delivery(client_id, lead_id)
    lead = await get_lead(client_id, lead_id)
    if not lead:
        return
    if lead.get("analysis_json"):
        try:
            lead["analysis_data"] = json.loads(lead["analysis_json"])
        except Exception:
            lead["analysis_data"] = {}

    base = BASE_URL or ""
    success, code, msg = await webhook_deliver(delivery["id"], lead, client, base)
    now_utc = _datetime.now(_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

    if success:
        await update_webhook_delivery(delivery["id"], {
            "status": "success", "attempts": 1,
            "last_attempt_at": now_utc, "response_code": code,
        })
        logger.info(f"[webhook] Lead {lead_id} → DELIVERED (HTTP {code}).")
    else:
        next_at = (_datetime.now(_timezone.utc) + timedelta(minutes=WEBHOOK_RETRY_MINUTES)).strftime("%Y-%m-%dT%H:%M:%S")
        await update_webhook_delivery(delivery["id"], {
            "status": "retrying", "attempts": 1,
            "last_attempt_at": now_utc, "response_code": code,
            "error_message": msg, "next_attempt_at": next_at,
        })
        logger.warning(f"[webhook] Lead {lead_id} → FAILED attempt 1: {msg}. Retry at {next_at}.")


async def _process_webhook_retries() -> None:
    """APScheduler job — retry webhook deliveries that are past due."""
    pending = await get_pending_webhook_retries()
    if not pending:
        return
    logger.info(f"[webhook] Processing {len(pending)} retry delivery(ies)...")
    for delivery in pending:
        client = await get_client(delivery["client_id"])
        lead   = await get_lead(delivery["client_id"], delivery["lead_id"])
        if not lead or not client:
            await update_webhook_delivery(delivery["id"], {
                "status": "failed", "error_message": "Lead or client no longer exists.",
            })
            continue
        if lead.get("analysis_json"):
            try:
                lead["analysis_data"] = json.loads(lead["analysis_json"])
            except Exception:
                lead["analysis_data"] = {}

        base    = BASE_URL or ""
        success, code, msg = await webhook_deliver(delivery["id"], lead, client, base)
        new_attempts = delivery["attempts"] + 1
        now_utc      = _datetime.now(_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

        if success:
            await update_webhook_delivery(delivery["id"], {
                "status": "success", "attempts": new_attempts,
                "last_attempt_at": now_utc, "response_code": code, "error_message": None,
            })
            logger.info(f"[webhook] Lead {delivery['lead_id']} → DELIVERED on attempt {new_attempts}.")
        elif new_attempts >= MAX_WEBHOOK_ATTEMPTS:
            await update_webhook_delivery(delivery["id"], {
                "status": "failed", "attempts": new_attempts,
                "last_attempt_at": now_utc, "response_code": code,
                "error_message": msg, "next_attempt_at": None,
            })
            logger.error(
                f"[webhook] Lead {delivery['lead_id']} → PERMANENTLY FAILED "
                f"after {new_attempts} attempts: {msg}"
            )
        else:
            next_at = (_datetime.now(_timezone.utc) + timedelta(minutes=WEBHOOK_RETRY_MINUTES)).strftime("%Y-%m-%dT%H:%M:%S")
            await update_webhook_delivery(delivery["id"], {
                "status": "retrying", "attempts": new_attempts,
                "last_attempt_at": now_utc, "response_code": code,
                "error_message": msg, "next_attempt_at": next_at,
            })
            logger.warning(
                f"[webhook] Lead {delivery['lead_id']} → FAILED attempt {new_attempts}, "
                f"retry at {next_at}."
            )


# ── Admin auth routes ─────────────────────────────────────────────────────────
# "Sign in with Google" (OpenID Connect, authorization-code flow). Google proves
# who the person is; the Team list (admin_users) decides whether they get in.

_GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
_OAUTH_STATE_COOKIE = "g_oauth"


def _google_redirect_uri(request: Request) -> str:
    base = BASE_URL or str(request.base_url).rstrip("/")
    return f"{base}/admin/auth/google/callback"


def _login_page(request: Request, error: str | None = None, status_code: int = 200):
    return templates.TemplateResponse(request, "admin_login.html", {
        "error": error,
        "shared_login": _shared_login_allowed(),
        "google_login": _google_login_configured(),
    }, status_code=status_code)


@app.get("/admin/login", response_class=HTMLResponse)
async def admin_login_page(request: Request):
    if _is_admin(request):
        return RedirectResponse("/", status_code=302)
    return _login_page(request)


def _set_admin_cookie(response, value: str) -> None:
    response.set_cookie("admin_session", _sign(value), httponly=True, samesite="lax",
                        secure=_COOKIE_SECURE, max_age=86400 * 30)


@app.get("/admin/auth/google")
async def admin_google_start(request: Request):
    if not _google_login_configured():
        return _login_page(request, "Google sign-in isn't set up yet (GOOGLE_LOGIN_CLIENT_ID / "
                                    "GOOGLE_LOGIN_CLIENT_SECRET).", status_code=400)
    state, nonce = _secrets.token_urlsafe(24), _secrets.token_urlsafe(24)
    params = {
        "client_id": GOOGLE_LOGIN_CLIENT_ID,
        "redirect_uri": _google_redirect_uri(request),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "prompt": "select_account",
    }
    response = RedirectResponse(f"{_GOOGLE_AUTH_URL}?{urlencode(params)}", status_code=302)
    # Lax (not Strict) so the cookie comes back on Google's top-level redirect.
    response.set_cookie(_OAUTH_STATE_COOKIE, _sign(f"{state}:{nonce}"), httponly=True,
                        samesite="lax", secure=_COOKIE_SECURE, max_age=600)
    return response


def _decode_id_token_claims(id_token: str) -> dict:
    """
    Claims of an ID token received directly from Google's token endpoint over TLS.
    Per OpenID Connect Core 3.1.3.7 the TLS exchange authenticates the issuer, so
    the signature need not be re-verified here; iss/aud/exp/nonce are checked by
    the caller.
    """
    payload = id_token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))


@app.get("/admin/auth/google/callback")
async def admin_google_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    key = f"admin:{_client_ip(request)}"
    locked = _login_lockout_remaining(key)
    if locked:
        return _login_page(request, f"Too many attempts. Try again in {locked // 60 + 1} minute(s).", 429)
    if error:
        return _login_page(request, "Google sign-in was cancelled.", 401)
    saved = _unsign(request.cookies.get(_OAUTH_STATE_COOKIE), max_age=600) or ""
    saved_state, _, saved_nonce = saved.partition(":")
    if not code or not saved_state or not _hmac.compare_digest(saved_state, state):
        return _login_page(request, "That sign-in link expired. Please try again.", 400)
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            r = await http.post(_GOOGLE_TOKEN_URL, data={
                "code": code,
                "client_id": GOOGLE_LOGIN_CLIENT_ID,
                "client_secret": GOOGLE_LOGIN_CLIENT_SECRET,
                "redirect_uri": _google_redirect_uri(request),
                "grant_type": "authorization_code",
            })
        if r.status_code != 200:
            raise ValueError(f"token exchange HTTP {r.status_code}: {r.text[:200]}")
        claims = _decode_id_token_claims(r.json()["id_token"])
    except Exception as e:
        logger.warning(f"[login] Google sign-in failed: {e}")
        return _login_page(request, "Google sign-in didn't complete. Please try again.", 400)

    email = (claims.get("email") or "").lower()
    valid = (claims.get("iss") in _GOOGLE_ISSUERS
             and claims.get("aud") == GOOGLE_LOGIN_CLIENT_ID
             and int(claims.get("exp") or 0) > _time.time()
             and saved_nonce and _hmac.compare_digest(str(claims.get("nonce") or ""), saved_nonce)
             and claims.get("email_verified") is True
             and email)
    if not valid:
        logger.warning(f"[login] Rejected Google ID token for {email or 'unknown'}: failed checks.")
        _record_login_failure(key)
        return _login_page(request, "Google sign-in couldn't be verified. Please try again.", 401)

    user = await get_admin_user_by_email(email)
    if not user or not user["is_active"]:
        _record_login_failure(key)
        logger.info(f"[login] Google account {email} is not on the active Team list.")
        return _login_page(request, f"{email} isn't on the Team list. Ask someone with access to add you.", 403)
    _clear_login_failures(key)
    await touch_admin_login(user["id"])
    await _reload_admin_users()
    response = RedirectResponse("/", status_code=302)
    _set_admin_cookie(response, f"u:{user['id']}:{user['session_version']}")
    response.delete_cookie(_OAUTH_STATE_COOKIE)
    await log_activity(user["id"], user["name"], "Signed in with Google")
    return response


@app.post("/admin/login")
async def admin_login(request: Request, password: str = Form(...), _csrf: None = Depends(_csrf_form)):
    """Shared-password sign-in: first-time setup and recovery only."""
    key = f"admin:{_client_ip(request)}"
    locked = _login_lockout_remaining(key)
    if locked:
        return _login_page(request, f"Too many attempts. Try again in {locked // 60 + 1} minute(s).", 429)
    if not _shared_login_allowed():
        return _login_page(request, "Use Sign in with Google.", 403)
    if ADMIN_PASSWORD and bcrypt.checkpw(password.encode(), _admin_hash):
        _clear_login_failures(key)
        response = RedirectResponse("/admin/team" if not _admin_users else "/", status_code=302)
        _set_admin_cookie(response, _SHARED_SESSION)
        await log_activity(None, "Shared admin login", "Signed in with the shared password")
        return response
    _record_login_failure(key)
    return _login_page(request, "Incorrect password", 401)


@app.post("/admin/logout")
async def admin_logout(_csrf: None = Depends(_csrf_form)):
    response = RedirectResponse("/admin/login", status_code=302)
    response.delete_cookie("admin_session")
    response.delete_cookie("admin_client_id")
    return response


# ── Admin: team + activity log ────────────────────────────────────────────────

async def _team_page(request: Request, error: str | None = None, notice: str | None = None,
                     status_code: int = 200):
    ctx = await _admin_context(request)
    return templates.TemplateResponse(request, "admin_team.html", {
        **ctx,
        "users": await list_admin_users(),
        "activity": await list_activity(200),
        "error": error,
        "notice": notice,
        "admin_recovery": ADMIN_RECOVERY,
        "google_login": _google_login_configured(),
        "alerts_email_configured": alerts.email_configured(),
        "alert_recipients": alerts.recipients(),
    }, status_code=status_code)


@app.post("/admin/alerts/test")
async def admin_alerts_test(request: Request, _csrf: None = Depends(_csrf_form)):
    """Send a test alert email so the SMTP settings can be checked."""
    if not _is_admin(request):
        raise HTTPException(status_code=403)
    who = (_current_admin(request) or {}).get("name") or "someone"
    try:
        await alerts.send_email("LSA Analyzer: test alert",
                                f"This is a test alert sent by {who} from the Team page.\n\n"
                                f"If you got this, alert emails work. Real alerts go to: "
                                f"{', '.join(alerts.recipients())}.")
    except Exception as e:
        logger.warning(f"[alerts] test email failed: {e}")
        # 4xx, not 502: Cloudflare replaces 5xx gateway errors with its own page.
        return await _team_page(request, error=f"Test email failed: {e}", status_code=400)
    await _log(request, "Sent test alert email", detail=", ".join(alerts.recipients()))
    return await _team_page(request, notice=f"Test email sent to {', '.join(alerts.recipients())}.")


# ── Costs ─────────────────────────────────────────────────────────────────────

_COST_SETTINGS = {  # form field -> (label, min, max)
    "fixed_monthly_costs": ("Fixed monthly costs", 0, 100000),
    "openai_monthly_budget": ("OpenAI monthly budget", 0, 100000),
    "ipqs_daily_limit": ("IPQS daily lookups", 0, 1000000),
    "ipqs_cost_per_lookup": ("IPQS cost per lookup", 0, 10),
}


async def _costs_page(request: Request, error: str | None = None, notice: str | None = None,
                      status_code: int = 200):
    ctx = await _admin_context(request)
    today = _datetime.now(_EASTERN).date()
    start = today - timedelta(days=29)
    st = await usage.settings()
    lead_counts = await get_lead_counts_since(utc_floor(start))
    usage_rows = await get_api_usage(start)
    clients = {c["id"]: c for c in ctx["all_clients"]}
    active = {cid for cid, c in clients.items()
              if not c.get("is_demo") and c.get("is_active", 1) and not c.get("offboarded_at")}
    fixed_share = st["fixed_monthly_costs"] / len(active) if active else 0.0

    per: dict[int, dict] = {}
    for r in usage_rows:
        per.setdefault(r["client_id"], {})[r["service"]] = r
    rows = []
    for cid in sorted(active | set(per), key=lambda i: (i not in active, (clients.get(i) or {}).get("name", "~"))):
        if (clients.get(cid) or {}).get("is_demo"):
            continue
        u = per.get(cid, {})
        get = lambda svc, k: (u.get(svc) or {}).get(k) or 0
        variable = get("transcription", "cost") + get("ai", "cost") + get("phone_check", "cost")
        share = fixed_share if cid in active else 0.0
        leads = lead_counts.get(cid, 0)
        total = variable + share
        rows.append({
            "name": (clients.get(cid) or {}).get("name") or ("Not tied to a client" if cid == 0 else "Deleted client"),
            "active": cid in active, "leads": leads,
            "minutes": get("transcription", "units"), "transcription": get("transcription", "cost"),
            "ai": get("ai", "cost"), "phone_checks": get("phone_check", "calls"), "phone": get("phone_check", "cost"),
            "variable": variable, "fixed": share, "total": total,
            "per_lead": (total / leads) if leads else None,
        })
    totals = {k: sum(r[k] for r in rows) for k in
              ("leads", "minutes", "transcription", "ai", "phone_checks", "phone", "variable", "fixed", "total")}
    totals["per_lead"] = totals["total"] / totals["leads"] if totals["leads"] else None

    by_day = await get_phone_checks_by_day(start)
    month_spent = await get_openai_cost_since(today.replace(day=1))
    return templates.TemplateResponse(request, "admin_costs.html", {
        **ctx, "rows": rows, "totals": totals, "settings": st, "error": error, "notice": notice,
        "estimated": any(r.get("estimated") for r in usage_rows),
        "active_count": len(active), "start": start, "today": today,
        "month_spent": month_spent, "budget": st["openai_monthly_budget"],
        "ipqs": {"avg": sum(by_day.values()) / 30, "max": max(by_day.values(), default=0),
                 "limit": st["ipqs_daily_limit"], "today": by_day.get(today, 0)},
        "prices": {"transcribe": usage.TRANSCRIBE_PER_MIN, "mini_in": usage.MINI_IN_PER_TOKEN * 1e6,
                   "mini_out": usage.MINI_OUT_PER_TOKEN * 1e6},
    }, status_code=status_code)


@app.get("/admin/costs", response_class=HTMLResponse)
async def admin_costs(request: Request):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    return await _costs_page(request)


@app.post("/admin/costs")
async def admin_costs_save(request: Request, _csrf: None = Depends(_csrf_form)):
    if not _is_admin(request):
        raise HTTPException(status_code=403)
    form = await request.form()
    values = {}
    for key, (label, lo, hi) in _COST_SETTINGS.items():
        raw = str(form.get(key, "")).strip().replace("$", "").replace(",", "")
        try:
            v = float(raw or 0)
        except ValueError:
            return await _costs_page(request, error=f"{label}: enter a number.", status_code=400)
        if not lo <= v <= hi:
            return await _costs_page(request, error=f"{label}: enter a number from {lo} to {hi:,}.", status_code=400)
        values[key] = v
    for key, v in values.items():
        await set_setting(key, f"{v:g}")
    await _log(request, "Changed cost settings",
               detail=", ".join(f"{_COST_SETTINGS[k][0]} {v:g}" for k, v in values.items()))
    return await _costs_page(request, notice="Saved.")


@app.get("/admin/team", response_class=HTMLResponse)
async def admin_team(request: Request):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    return await _team_page(request)


@app.post("/admin/team")
async def admin_team_add(request: Request, email: str = Form(...), name: str = Form(...),
                         _csrf: None = Depends(_csrf_form)):
    me = _current_admin(request)
    if not me:
        raise HTTPException(status_code=403)
    email, name = email.strip().lower(), name.strip()
    if not email or "@" not in email or not name:
        return await _team_page(request, error="Enter a name and a valid email.", status_code=400)
    if await get_admin_user_by_email(email):
        return await _team_page(request, error=f"{email} is already on the team.", status_code=400)
    await create_admin_user(email, name)
    await _reload_admin_users()
    await _log(request, "Added team member", detail=f"{name} <{email}>", who=me)
    notice = f"{name} can now sign in with the Google account {email}."
    if me.get("id") is None and not _shared_login_allowed():
        notice += " The shared admin password no longer signs in: sign out, then use Sign in with Google."
    return await _team_page(request, notice=notice)


async def _guard_last_member(request: Request, me: dict, user_id: int):
    if me.get("id") == user_id:
        return await _team_page(request, error="You can't remove your own access.", status_code=400)
    if len(_admin_users) <= 1 and user_id in _admin_users:
        return await _team_page(request, error="Keep at least one active team member.", status_code=400)
    return None


@app.post("/admin/team/{user_id}/active")
async def admin_team_set_active(request: Request, user_id: int, active: int = Form(...),
                                _csrf: None = Depends(_csrf_form)):
    me = _current_admin(request)
    if not me:
        raise HTTPException(status_code=403)
    user = await get_admin_user(user_id)
    if not user:
        raise HTTPException(status_code=404)
    if not active and (blocked := await _guard_last_member(request, me, user_id)):
        return blocked
    await update_admin_user(user_id, {"is_active": 1 if active else 0, "bump_session": True})
    await _reload_admin_users()
    await _log(request, "Reactivated team member" if active else "Deactivated team member",
               detail=f"{user['name']} <{user['email']}>", who=me)
    return await _team_page(request, notice=f"{user['name']} {'reactivated' if active else 'deactivated and signed out'}.")


@app.post("/admin/team/{user_id}/signout")
async def admin_team_sign_out(request: Request, user_id: int, _csrf: None = Depends(_csrf_form)):
    """Sign someone out on every device (e.g. a lost laptop) without removing access."""
    me = _current_admin(request)
    if not me:
        raise HTTPException(status_code=403)
    user = await get_admin_user(user_id)
    if not user:
        raise HTTPException(status_code=404)
    await update_admin_user(user_id, {"bump_session": True})
    await _reload_admin_users()
    await _log(request, "Signed team member out everywhere", detail=f"{user['name']} <{user['email']}>", who=me)
    if me.get("id") == user_id:
        response = RedirectResponse("/admin/login", status_code=302)
        response.delete_cookie("admin_session")
        return response
    return await _team_page(request, notice=f"{user['name']} was signed out on every device.")


# ── Admin: client management ──────────────────────────────────────────────────

def _manager_account_id() -> str:
    """The Google Ads manager (MCC) id, formatted 123-456-7890, for onboarding hints."""
    d = ads_api.normalize_customer_id(os.getenv("GOOGLE_ADS_LOGIN_CUSTOMER_ID")) or ""
    return f"{d[:3]}-{d[3:6]}-{d[6:]}" if len(d) == 10 else (d or "your manager account")


def _setup_checklist(client: dict, stats: dict, manager: str) -> list[dict] | None:
    """What a client still needs before it's fully onboarded (None = not applicable:
    demo, paused or offboarded clients)."""
    if client.get("is_demo") or not client.get("is_active", 1) or client.get("offboarded_at"):
        return None
    synced = _parse_eastern(client.get("last_synced_at"))
    fresh = bool(synced and _datetime.now(_EASTERN) - synced < timedelta(hours=26))
    analyzed, stuck = stats.get("analyzed", 0), stats.get("unfinished_recent", 0)
    return [
        {"label": "Linked to Google Ads", "done": bool(ads_api.normalize_customer_id(client.get("ads_customer_id"))),
         "hint": f"Link the client's account under the manager account {manager} in Google Ads, then pick it "
                 f"in the Google Ads account list below."},
        {"label": "Business type described", "done": bool((client.get("business_type") or "").strip()),
         "hint": "Describe the business below, e.g. \"Roofing and siding contractor\"; it guides transcription and lead scoring."},
        {"label": "Synced in the last day", "done": fresh,
         "hint": "Run Scan All Accounts, or wait for the next sync (every 2 hours, 8 AM to 8 PM Eastern)."
                 if not synced else f"Last sync {synced:%b %-d, %-I:%M %p}. Check the Agency dashboard for a sync alert."},
        {"label": "Leads analyzed", "done": analyzed > 0 and stuck == 0,
         "hint": "No leads analyzed yet; they appear after the first sync that finds leads." if analyzed == 0
                 else f"{stuck} recent lead(s) not analyzed yet; see the Agency dashboard for the cause."},
        {"label": "Client portal set up", "done": bool(client.get("portal_password")) or client["slug"] in _portal_user_slugs,
         "hint": "Add the client's people under Portal users below; they sign in with a link emailed to them."},
    ]


def _parse_eastern(value) -> _datetime | None:
    if not value:
        return None
    try:
        return _datetime.fromisoformat(str(value)[:19]).replace(tzinfo=_EASTERN)
    except ValueError:
        return None


@app.get("/admin/clients", response_class=HTMLResponse)
async def admin_clients(request: Request):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    ctx = await _admin_context(request)
    stats = await get_client_setup_stats(utc_floor(_datetime.now(_EASTERN) - timedelta(days=7)))
    manager = _manager_account_id()
    setup = {c["id"]: _setup_checklist(c, stats.get(c["id"], {}), manager) for c in ctx["all_clients"]}
    gaps = [c["name"] for c in ctx["all_clients"] if setup.get(c["id"]) and not all(i["done"] for i in setup[c["id"]])]
    portal_users: dict[int, list] = {}
    for u in await list_portal_users():
        portal_users.setdefault(u["client_id"], []).append(u)
    for c in ctx["all_clients"]:
        c["_portal_users"] = portal_users.get(c["id"], [])
    accounts = await ads_api.manager_account_choices()
    for a in accounts:
        a["label"] = f"{a['name']} ({ads_api.format_customer_id(a['id'])})"
    return templates.TemplateResponse(request, "admin_clients.html", {
        **ctx, "setup": setup, "setup_gaps": gaps, "manager_account": manager,
        "ads_accounts": accounts, "ads_account_names": {a["id"]: a["name"] for a in accounts}})


@app.post("/admin/clients")
async def admin_create_client(
    request: Request,
    name: str = Form(...),
    slug: str = Form(...),
    lead_list_url: str = Form(""),
    portal_password: str = Form(""),
    business_type: str = Form(""),
    google_account_id: str = Form(""),
    ads_customer_id: str = Form(""),
    _csrf: None = Depends(_csrf_form),
):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    portal_password = portal_password.strip()
    if portal_password and len(portal_password) < 10:
        raise HTTPException(status_code=400, detail="Portal passwords need at least 10 characters.")
    pw_hash = bcrypt.hashpw(portal_password.encode(), bcrypt.gensalt()).decode() if portal_password else None
    client = await create_client(name, slug.lower().strip(), lead_list_url or None, pw_hash)
    extra: dict = {}
    if business_type.strip():
        extra["business_type"] = business_type.strip()
    if google_account_id.strip():
        extra["google_account_id"] = google_account_id.strip()
    if ads_api.normalize_customer_id(ads_customer_id):
        extra["ads_customer_id"] = ads_api.normalize_customer_id(ads_customer_id)
    if extra:
        await update_client(client["id"], extra)
    await _log(request, "Added client", client_id=client["id"], detail=name)
    return RedirectResponse("/admin/clients", status_code=302)


@app.post("/admin/clients/{client_id}/update")
async def admin_update_client(
    request: Request,
    client_id: int,
    name: str = Form(...),
    slug: str = Form(...),
    lead_list_url: str = Form(""),
    portal_password: str = Form(""),
    webhook_url: str = Form(""),
    webhook_secret: str = Form(""),
    business_type: str = Form(""),
    google_account_id: str = Form(""),
    ads_customer_id: str = Form(""),
    digest_frequency: str = Form("off"),
    _csrf: None = Depends(_csrf_form),
):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    updates: dict = {
        "digest_frequency":   digest_frequency if digest_frequency in digest.FREQUENCIES else "off",
        "name":               name,
        "slug":               slug.lower().strip(),
        "lead_list_url":      lead_list_url or None,
        "webhook_url":        webhook_url.strip() or None,
        "business_type":      business_type.strip() or None,
        "google_account_id":  google_account_id.strip() or None,
        "ads_customer_id":    ads_api.normalize_customer_id(ads_customer_id),
    }
    if webhook_secret.strip():
        updates["webhook_secret"] = webhook_secret.strip()
    portal_password = portal_password.strip()
    if portal_password and len(portal_password) < 10:
        raise HTTPException(status_code=400, detail="Portal passwords need at least 10 characters.")
    if portal_password:
        updates["portal_password"] = bcrypt.hashpw(portal_password.encode(), bcrypt.gensalt()).decode()
    await update_client(client_id, updates)
    if portal_password:
        await _log(request, "Set client portal password", client_id=client_id)
    return RedirectResponse("/admin/clients", status_code=302)


@app.post("/admin/clients/{client_id}/portal-users")
async def admin_add_portal_user(request: Request, client_id: int, name: str = Form(...), email: str = Form(...),
                                invite: str = Form(""), _csrf: None = Depends(_csrf_form)):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    client = await get_client(client_id)
    if not client:
        raise HTTPException(status_code=404)
    name, email = name.strip(), email.strip().lower()
    if not name or "@" not in email:
        raise HTTPException(status_code=400, detail="Enter a name and a valid email.")
    if await find_portal_user(client_id, email):
        raise HTTPException(status_code=409, detail=f"{email} already has access to {client['name']}'s portal.")
    first = client["slug"] not in _portal_user_slugs
    await create_portal_user(client_id, email, name)
    await _reload_portal_users()
    await _log(request, "Added client portal user", client_id=client_id, detail=f"{name} <{email}>")
    if invite:
        url = f"{BASE_URL or str(request.base_url).rstrip('/')}/portal/{client['slug']}"
        try:
            await alerts.send_email_to(
                [email], f"Your access to {client['name']} lead reports",
                f"Hi {name},\n\nTriple Take Marketing has given you access to {client['name']}'s lead reports: "
                f"every call and message from Google Local Services Ads, with recordings, summaries and lead scores.\n\n"
                f"To sign in, go to {url} and enter this email address ({email}). We'll email you a link "
                f"that signs you in; there's no password to remember.\n\nTriple Take Marketing", alerts.client_sender(), alerts.client_reply_to())
        except Exception as e:
            logger.error(f"[portal] invite to {email} failed: {e}")
            raise HTTPException(status_code=409, detail=f"Added {email}, but the invite email failed: {e}")
    if first:
        logger.info(f"[portal] {client['slug']}: first portal user added; shared password retired.")
    return RedirectResponse("/admin/clients", status_code=302)


@app.post("/admin/portal-users/{user_id}/active")
async def admin_portal_user_active(request: Request, user_id: int, active: int = Form(...),
                                   _csrf: None = Depends(_csrf_form)):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    user = await get_portal_user(user_id)
    if not user:
        raise HTTPException(status_code=404)
    await update_portal_user(user_id, {"is_active": 1 if active else 0, "bump_session": True})
    await _reload_portal_users()
    await _log(request, "Restored client portal user" if active else "Removed client portal user",
               client_id=user["client_id"], detail=f"{user['name']} <{user['email']}>")
    return RedirectResponse("/admin/clients", status_code=302)


@app.post("/admin/portal-users/{user_id}/signout")
async def admin_portal_user_signout(request: Request, user_id: int, _csrf: None = Depends(_csrf_form)):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    user = await get_portal_user(user_id)
    if not user:
        raise HTTPException(status_code=404)
    await update_portal_user(user_id, {"bump_session": True})
    await _reload_portal_users()
    await _log(request, "Signed client portal user out everywhere", client_id=user["client_id"],
               detail=f"{user['name']} <{user['email']}>")
    return RedirectResponse("/admin/clients", status_code=302)


@app.post("/admin/clients/{client_id}/digest-preview")
async def admin_digest_preview(request: Request, client_id: int, _csrf: None = Depends(_csrf_form)):
    """Email this client's digest (the last 7 days) to the signed-in team member only."""
    me = _current_admin(request)
    if not me:
        return RedirectResponse("/admin/login", status_code=302)
    if not me.get("email"):
        raise HTTPException(status_code=400, detail="Sign in with Google (not the shared password) to get a preview.")
    client = await get_client(client_id)
    if not client:
        raise HTTPException(status_code=404)
    try:
        status = await digest.send_for_client(client, "weekly", BASE_URL or str(request.base_url).rstrip("/"),
                                              _datetime.now(_timezone.utc), to=[me["email"]])
    except Exception as e:
        raise HTTPException(status_code=409, detail=f"Preview not sent: {e}")
    await _log(request, "Sent digest preview to self", client_id=client_id, detail=status)
    return RedirectResponse("/admin/clients", status_code=302)


@app.post("/admin/clients/{client_id}/offboard")
async def admin_offboard_client(request: Request, client_id: int, _csrf: None = Depends(_csrf_form)):
    """Stop syncing, close the portal, and schedule deletion of all the client's data in 30 days."""
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    client = await get_client(client_id)
    if not client:
        raise HTTPException(status_code=404)
    deadline = retention.offboard_deadline()
    await set_client_offboarding(client_id, deadline)
    await _log(request, "Offboarded client", client_id=client_id,
               detail=f"{client['name']}: portal closed, sync off; all data deleted on {deadline.astimezone(_EASTERN):%b %-d, %Y}")
    return RedirectResponse("/admin/clients", status_code=302)


@app.post("/admin/clients/{client_id}/cancel-offboard")
async def admin_cancel_offboard(request: Request, client_id: int, _csrf: None = Depends(_csrf_form)):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    client = await get_client(client_id)
    if not client:
        raise HTTPException(status_code=404)
    await set_client_offboarding(client_id, None)
    await _log(request, "Cancelled client offboarding", client_id=client_id,
               detail=f"{client['name']}: kept. Still paused; reactivate it on the Agency dashboard to sync again.")
    return RedirectResponse("/admin/clients", status_code=302)


@app.post("/admin/clients/{client_id}/delete")
async def admin_delete_client(request: Request, client_id: int, _csrf: None = Depends(_csrf_form)):
    """Delete an offboarded client's data now instead of waiting out the 30 days."""
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    client = await get_client(client_id)
    if not client:
        raise HTTPException(status_code=404)
    if not client.get("offboarded_at"):
        raise HTTPException(status_code=409, detail="Offboard the client first; deletion only applies to offboarded clients.")
    await set_client_offboarding(client_id, _datetime.now(_timezone.utc))
    await _log(request, "Deleted offboarded client now (skipped the 30-day wait)", client_id=client_id, detail=client["name"])
    deleted = await retention.delete_offboarded_clients()
    if client["name"] not in deleted:
        raise HTTPException(status_code=409, detail="Some recordings couldn't be deleted from storage; "
                                                    "the nightly cleanup will retry.")
    return RedirectResponse("/admin/clients", status_code=302)


@app.post("/admin/clients/{client_id}/select")
async def admin_select_client(client_id: int, _csrf: None = Depends(_csrf_form)):
    response = RedirectResponse("/leads", status_code=302)
    response.set_cookie("admin_client_id", _sign(str(client_id)), httponly=True, samesite="lax", max_age=86400 * 30)
    return response


# ── Admin: agency dashboard ───────────────────────────────────────────────────

@app.get("/admin/dashboard", response_class=HTMLResponse)
async def agency_dashboard(request: Request):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    ctx = await _admin_context(request)

    today = _datetime.now(_EASTERN).date()
    # Eastern day floors as UTC call_date text (rolling 7 days incl. today)
    d7, d14, d30 = (utc_floor(today - timedelta(days=n)) for n in (6, 13, 29))
    stats = await get_agency_stats(d7, d30, d14, (today - timedelta(days=6)).isoformat())

    spark_days = [(today - timedelta(days=13 - i)).isoformat() for i in range(14)]
    # last_synced_at is stored as naive Eastern local time — compare naively
    now = _datetime.now(_EASTERN).replace(tzinfo=None)

    active, inactive = [], []
    for c in ctx["all_clients"]:
        if c.get("is_demo"):
            continue
        s = stats.get(c["id"], {})
        daily = s.get("daily", {})
        spark = [daily.get(d, 0) for d in spark_days]
        # sync health: warn when the last sync is older than a day
        stale = True
        synced_label = "never"
        age = None
        if c.get("last_synced_at"):
            try:
                age = (now - _datetime.fromisoformat(c["last_synced_at"])).total_seconds()
                stale = age > 86400
                if age < 3600:
                    synced_label = f"{max(int(age // 60), 1)}m ago"
                elif age < 86400:
                    synced_label = f"{int(age // 3600)}h ago"
                else:
                    synced_label = f"{int(age // 86400)}d ago"
            except ValueError:
                synced_label = str(c["last_synced_at"])
        r30_spend, r30_leads = c.get("r30_spend"), c.get("r30_leads")
        avg_cpl = (r30_spend / r30_leads) if (r30_spend and r30_leads) else None
        row = {
            "client": c,
            "leads_7d": s.get("leads_7d", 0),
            "leads_30d": s.get("leads_30d", 0),
            "missed_7d": s.get("missed_7d", 0),
            "spam_30d": s.get("spam_30d", 0),
            "impressions_7d": s.get("impressions_7d", 0),
            "spark": spark,
            "spark_max": max(spark) if any(spark) else 1,
            "stale": stale,
            "synced_label": synced_label,
            "synced_age": age,
            "avg_cpl": avg_cpl,
        }
        (active if c.get("is_active", 1) else inactive).append(row)

    # alphabetical by default; the table is re-sortable client-side
    active.sort(key=lambda r: r["client"]["name"].lower())

    try:
        alert_problems = await alerts.collect_problems(SYNC_ENABLED)
    except Exception as e:
        logger.warning(f"[alerts] dashboard check failed: {e}")
        alert_problems = []
    return templates.TemplateResponse(request, "agency_dashboard.html", {
        **ctx,
        "alert_problems": alert_problems,
        "alerts_email_configured": alerts.email_configured(),
        "active_rows": active,
        "inactive_rows": inactive,
        "totals": {
            "leads_7d": sum(r["leads_7d"] for r in active),
            "leads_30d": sum(r["leads_30d"] for r in active),
            "spend_30d": sum(r["client"].get("r30_spend") or 0 for r in active),
            "impressions_7d": sum(r["impressions_7d"] for r in active),
            "spam_30d": sum(r["spam_30d"] for r in active),
        },
    })


@app.post("/admin/clients/{client_id}/toggle-active")
async def toggle_client_active(request: Request, client_id: int, _csrf: None = Depends(_csrf_form)):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    client = await get_client(client_id)
    if not client:
        raise HTTPException(status_code=404)
    await update_client(client_id, {"is_active": 0 if client.get("is_active", 1) else 1})
    await _log(request, "Paused client" if client.get("is_active", 1) else "Reactivated client", client_id=client_id)
    return RedirectResponse("/admin/dashboard", status_code=302)


# ── Admin: account notes ──────────────────────────────────────────────────────

@app.post("/admin/notes")
async def add_note(request: Request, note_date: str = Form(...), body: str = Form(...),
                   _csrf: None = Depends(_csrf_form)):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    ctx = await _admin_context(request)
    client = ctx["current_client"]
    if not client:
        raise HTTPException(status_code=400, detail="No client selected.")
    try:
        note_date = _datetime.strptime(note_date.strip(), "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date.")
    body = body.strip()
    if body:
        await add_account_note(client["id"], note_date, body[:5000])
    return RedirectResponse("/leads#account-notes", status_code=302)


@app.post("/admin/notes/{note_id}/delete")
async def delete_note(request: Request, note_id: int, _csrf: None = Depends(_csrf_form)):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    ctx = await _admin_context(request)
    client = ctx["current_client"]
    if client:
        await delete_account_note(client["id"], note_id)
    return RedirectResponse("/leads#account-notes", status_code=302)


# ── Admin: dashboard ──────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)
    # Agency users land on the multi-account dashboard; portal users never hit
    # this route (their entry point is /portal/<slug>).
    return RedirectResponse("/admin/dashboard", status_code=302)


@app.get("/admin/scan-status")
async def scan_status(request: Request):
    if not _is_admin(request):
        raise HTTPException(status_code=403)
    return _scan_state


@app.post("/admin/scan-all")
async def scan_all_clients(request: Request, background_tasks: BackgroundTasks, _csrf: None = Depends(_csrf_header)):
    if not _is_admin(request):
        raise HTTPException(status_code=403)
    if _scan_state["running"]:
        raise HTTPException(status_code=409, detail="Scan already in progress.")
    clients = await get_all_clients()
    eligible = [c for c in clients if _can_sync(c)]
    if not eligible:
        raise HTTPException(status_code=400, detail="No active clients to sync, or the Google Ads API isn't configured.")
    background_tasks.add_task(_scan_all_clients_task, eligible)
    await _log(request, "Started Scan All", detail=f"{len(eligible)} client(s)")
    return {"message": f"Scanning {len(eligible)} client(s) in background.", "total": len(eligible)}


async def _scan_all_clients_task(clients: list[dict]):
    _scan_state["running"] = True
    _scan_state["done"] = []
    _scan_state["total"] = len(clients)
    for client in clients:
        _scan_state["current"] = client["name"]
        logger.info(f"[scan-all] Scanning {client['name']}...")
        try:
            await _scrape_and_process_all(client)
        except Exception as e:
            logger.error(f"[scan-all] Error scanning {client['name']}: {e}")
        _scan_state["done"].append(client["name"])
        logger.info(f"[scan-all] Done with {client['name']} ({len(_scan_state['done'])}/{len(clients)})")
    _scan_state["running"] = False
    _scan_state["current"] = ""
    logger.info(f"[scan-all] All {len(clients)} client(s) scanned.")


def _csv_time(call_date: str | None) -> str:
    dt = lead_time(call_date)
    return dt.strftime("%Y-%m-%d %H:%M") if dt else (call_date or "")


def _leads_csv_response(client: dict, leads: list[dict]) -> Response:
    """Build a CSV download of a client's leads (one row per lead)."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "Lead ID", "Date (Eastern)", "Type", "Answered", "Caller Name", "Contact Name",
        "Phone", "Location", "Job Type", "Duration (sec)", "Charge Status",
        "Lead Score (1-5)", "Spam Verdict", "Spam Score (0-100)", "Spam Reasons",
        "Service Requested", "Follow-up Required", "Follow-up Notes",
        "Summary", "Transcript",
    ])
    for l in leads:
        try:
            ad = json.loads(l.get("analysis_json") or "{}")
        except Exception:
            ad = {}
        answered = ("Message" if l.get("lead_type") == "message"
                    else "Yes" if l.get("is_answered") == 1
                    else "Missed" if l.get("is_answered") == 0 else "")
        w.writerow([
            l.get("id"), _csv_time(l.get("call_date")), l.get("lead_type") or "phone", answered,
            l.get("caller_name"), l.get("contact_name"), l.get("caller_phone"),
            l.get("location"), l.get("job_type"), l.get("call_duration_seconds"),
            l.get("charge_status"), l.get("qualification_score"),
            _spam_verdict(l.get("spam_score")), l.get("spam_score"), l.get("spam_reasons"),
            ad.get("service_requested"),
            {True: "Yes", False: "No"}.get(ad.get("follow_up_required"), ""),
            ad.get("follow_up_notes"), l.get("call_summary"), l.get("transcript"),
        ])
    today = _datetime.now(_EASTERN).date().isoformat()
    filename = f"{client['slug']}-leads-{today}.csv"
    # BOM so Excel opens UTF-8 content correctly
    return Response(
        content="\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/export/leads.csv")
async def export_leads_csv(request: Request):
    """CSV of the current account's leads, honouring active filters + search."""
    if not _is_admin(request):
        raise HTTPException(status_code=403)
    ctx = await _admin_context(request)
    client = ctx["current_client"]
    if not client:
        raise HTTPException(status_code=400, detail="No client selected.")
    leads = await get_all_leads(
        client["id"], limit=10000, offset=0,
        filter_answered=request.query_params.getlist("answered") or None,
        filter_charged=request.query_params.getlist("charged") or None,
        search=(request.query_params.get("q") or "").strip() or None,
    )
    return _leads_csv_response(client, leads)


@app.get("/leads", response_class=HTMLResponse)
async def dashboard(request: Request, page: int = 1):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)

    ctx = await _admin_context(request)
    current_client = ctx["current_client"]

    if not current_client:
        return RedirectResponse("/admin/clients", status_code=302)

    client_id = current_client["id"]

    # Parse multi-value filter params from query string
    filter_answered = request.query_params.getlist("answered") or None
    filter_charged = request.query_params.getlist("charged") or None
    search = (request.query_params.get("q") or "").strip() or None

    page_size = 25
    offset = (page - 1) * page_size
    leads = _enrich_leads(await get_all_leads(
        client_id, limit=page_size, offset=offset,
        filter_answered=filter_answered, filter_charged=filter_charged, search=search,
    ))
    total = await get_leads_count(client_id,
                                  filter_answered=filter_answered,
                                  filter_charged=filter_charged, search=search)
    is_authenticated = ads_api.enabled()   # template: can this app sync at all
    chart_leads_json, chart_days_json, has_impressions = await _get_week_chart_data(client_id)
    failed_webhooks = await get_failed_webhook_count(client_id)
    notes = await get_account_notes(client_id)
    notes_by_date: dict[str, list[str]] = {}
    for n in notes:
        notes_by_date.setdefault(n["note_date"], []).append(n["body"])
        ca = n.get("created_at")
        n["created_label"] = ca.astimezone(_EASTERN).strftime("%-m/%-d/%y %-I:%M %p") if ca else ""
        try:
            n["date_label"] = _datetime.strptime(n["note_date"], "%Y-%m-%d").strftime("%a, %b %-d, %Y")
        except ValueError:
            n["date_label"] = n["note_date"]

    return templates.TemplateResponse(request, "index.html", {
        **ctx,
        "account_notes": notes,
        "notes_by_date_json": json.dumps(notes_by_date),
        "today_iso": _datetime.now(_EASTERN).date().isoformat(),
        "leads": leads,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (total + page_size - 1) // page_size),
        "is_authenticated": is_authenticated,
        "filter_answered": filter_answered or [],
        "filter_charged": filter_charged or [],
        "search_query": search or "",
        "weekly_chart_leads_json": chart_leads_json,
        "weekly_chart_weeks_json": chart_days_json,
        "chart_has_impressions": has_impressions,
        "failed_webhook_count": failed_webhooks,
    })


@app.get("/leads/{lead_id}", response_class=HTMLResponse)
async def lead_detail(request: Request, lead_id: str):
    if not _is_admin(request):
        return RedirectResponse("/admin/login", status_code=302)

    ctx = await _admin_context(request)
    current_client = ctx["current_client"]
    if not current_client:
        return RedirectResponse("/admin/clients", status_code=302)

    lead = await get_lead(current_client["id"], lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    if lead.get("analysis_json"):
        try:
            lead["analysis_data"] = json.loads(lead["analysis_json"])
        except Exception:
            lead["analysis_data"] = {}

    webhook_deliveries = await get_webhook_deliveries_for_lead(current_client["id"], lead_id)
    return templates.TemplateResponse(request, "lead.html", {
        **ctx,
        "lead": lead,
        "webhook_deliveries": webhook_deliveries,
        "google_rating": _google_rating_context(current_client, lead),
    })


# ── Admin: scrape + pipeline ──────────────────────────────────────────────────

@app.post("/scrape")
async def trigger_scrape(request: Request, background_tasks: BackgroundTasks, max_leads: int = 50, _csrf: None = Depends(_csrf_header)):
    if not _is_admin(request):
        raise HTTPException(status_code=403)
    ctx = await _admin_context(request)
    client = ctx["current_client"]
    if not client:
        raise HTTPException(status_code=400, detail="No client selected.")
    if not ads_api.enabled():
        raise HTTPException(status_code=400, detail="Google Ads API credentials are not configured on the server.")
    if client.get("is_demo"):
        raise HTTPException(status_code=400, detail="This is a demo account — nothing to sync.")
    background_tasks.add_task(_scrape_and_process_all, client, max_leads)
    return {"message": f"Syncing up to {max_leads} leads for {client['name']} in the background."}


@app.post("/leads/backfill-names")
async def backfill_names(request: Request, background_tasks: BackgroundTasks, _csrf: None = Depends(_csrf_header)):
    if not _is_admin(request):
        raise HTTPException(status_code=403)
    ctx = await _admin_context(request)
    client = ctx["current_client"]
    if not client:
        raise HTTPException(status_code=400, detail="No client selected.")
    background_tasks.add_task(_backfill_names_task, client["id"])
    return {"message": "Name backfill started — this may take a minute."}


@usage.for_client
async def _backfill_names_task(client_id: int):
    """
    For every lead:
      1. If Google gave a real name → always use it (overrides any partial AI-extracted name).
      2. Else if contact_name already set → skip (don't overwrite manually edited names).
      3. Else if transcript exists → ask AI for the name only (cheap, max 64 tokens).
    Each lead is processed independently so one failure never stops the rest.
    """
    import asyncio
    from app.analyzer import extract_contact_name
    leads = await get_all_leads(client_id, limit=1000, offset=0)
    logger.info(f"[client {client_id}] Name backfill: processing {len(leads)} leads...")
    updated = 0
    skipped = 0
    errors = 0
    for lead in leads:
        try:
            google_name = _best_caller_name(lead)
            if google_name:
                if lead.get("contact_name") != google_name:
                    await update_lead(client_id, lead["id"], {"contact_name": google_name})
                    updated += 1
                else:
                    skipped += 1
                continue
            # No Google name — only fill in if blank (don't overwrite manual edits)
            if lead.get("contact_name"):
                skipped += 1
                continue
            if lead.get("transcript"):
                await asyncio.sleep(0.3)  # avoid OpenAI rate limit
                name = await extract_contact_name(lead["transcript"], lead)
                if name:
                    await update_lead(client_id, lead["id"], {"contact_name": name})
                    updated += 1
                else:
                    skipped += 1
            else:
                skipped += 1
        except Exception as e:
            errors += 1
            logger.warning(f"[client {client_id}] Name backfill error on lead {lead.get('id')}: {e}")
    logger.info(f"[client {client_id}] Name backfill complete — {updated} updated, {skipped} skipped, {errors} errors.")


@app.post("/leads/{lead_id}/process")
async def process_lead(request: Request, lead_id: str, background_tasks: BackgroundTasks, _csrf: None = Depends(_csrf_header)):
    if not _is_admin(request):
        raise HTTPException(status_code=403)
    ctx = await _admin_context(request)
    client = ctx["current_client"]
    if not client:
        raise HTTPException(status_code=400, detail="No client selected.")
    lead = await get_lead(client["id"], lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    background_tasks.add_task(_process_lead, client["id"], lead_id)
    return {"message": f"Processing lead {lead_id} in background."}


@app.post("/leads/{lead_id}/reanalyze")
async def reanalyze_lead(request: Request, lead_id: str, background_tasks: BackgroundTasks, _csrf: None = Depends(_csrf_header)):
    if not _is_admin(request):
        raise HTTPException(status_code=403)
    ctx = await _admin_context(request)
    client = ctx["current_client"]
    if not client:
        raise HTTPException(status_code=400, detail="No client selected.")
    lead = await get_lead(client["id"], lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    if not lead.get("transcript"):
        raise HTTPException(status_code=400, detail="No transcript yet — run full process first.")
    await update_lead(client["id"], lead_id, {"analysis_status": "pending"})

    @usage.for_client
    async def _reanalyze(_client_id: int):
        result = await analyze_transcript(lead["transcript"], lead)
        google_name = _best_caller_name(lead)
        if google_name:
            result["contact_name"] = google_name
        await update_lead(client["id"], lead_id, result)
        if result.get("analysis_status") == "completed":
            await _score_spam(client["id"], lead_id)

    background_tasks.add_task(_reanalyze, client["id"])
    return {"message": "Re-analyzing lead in background."}


@app.post("/leads/{lead_id}/contact-name")
async def update_contact_name(request: Request, lead_id: str, _csrf: None = Depends(_csrf_header)):
    if not _is_admin(request):
        raise HTTPException(status_code=403)
    ctx = await _admin_context(request)
    client = ctx["current_client"]
    if not client:
        raise HTTPException(status_code=400, detail="No client selected.")
    body = await request.json()
    name = (body.get("contact_name") or "").strip() or None
    await update_lead(client["id"], lead_id, {"contact_name": name})
    return {"contact_name": name}


def _google_rating_context(client: dict | None, lead: dict) -> dict:
    """Everything the lead page's "Rate in Google" card needs."""
    try:
        sent = json.loads(lead.get("google_feedback_json") or "null")
    except Exception:
        sent = None
    if sent:
        sent = {**sent,
                "answer_label": lead_feedback.ANSWERS.get(sent.get("answer"), sent.get("answer")),
                "reason_label": (lead_feedback.SATISFIED_REASONS.get(sent.get("reason"))
                                 or lead_feedback.DISSATISFIED_REASONS.get(sent.get("reason"))),
                "credit_label": lead_feedback.CREDIT_DECISIONS.get(sent.get("credit_decision"),
                                                                   sent.get("credit_decision"))}
    eligible = bool(client and not client.get("is_demo") and ads_api.enabled()
                    and ads_api.normalize_customer_id(client.get("ads_customer_id")))
    return {
        "eligible": eligible,
        "sent": sent,
        "rated_elsewhere": bool(lead.get("google_feedback_submitted")) and not sent,
        "suggestion": lead_feedback.suggest(lead),
        "answers": lead_feedback.ANSWERS,
        "satisfied_answers": list(lead_feedback.SATISFIED_ANSWERS),
        # Lists of [value, label], not dicts: Jinja's tojson sorts dict keys,
        # which would lose the deliberate order (most common reasons first).
        "satisfied_reasons": list(map(list, lead_feedback.SATISFIED_REASONS.items())),
        "dissatisfied_reasons": list(map(list, lead_feedback.DISSATISFIED_REASONS.items())),
        "other_reasons": list(lead_feedback.OTHER_REASONS),
        "max_comment": lead_feedback.MAX_COMMENT,
    }


_rating_in_flight: set[str] = set()


@app.post("/leads/{lead_id}/google-feedback")
async def send_google_feedback(request: Request, lead_id: str, _csrf: None = Depends(_csrf_header)):
    """Send a person's "Rate this lead" answer to Google. Never called automatically."""
    if not _is_admin(request):
        raise HTTPException(status_code=403)
    ctx = await _admin_context(request)
    client = ctx["current_client"]
    if not client:
        raise HTTPException(status_code=400, detail="No client selected.")
    cid = ads_api.normalize_customer_id(client.get("ads_customer_id"))
    if client.get("is_demo") or not cid or not ads_api.enabled():
        raise HTTPException(status_code=400, detail="This account isn't connected to Google Ads, so leads can't be rated from here.")
    lead = await get_lead(client["id"], lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found.")
    if lead.get("google_feedback_json") or lead.get("google_feedback_submitted"):
        raise HTTPException(status_code=409, detail="This lead has already been rated in Google.")
    body = await request.json()
    try:
        answer, reason, comment = lead_feedback.validate(body.get("answer"), body.get("reason"), body.get("comment"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    key = f"{client['id']}:{lead_id}"
    if key in _rating_in_flight:
        raise HTTPException(status_code=409, detail="This rating is already being sent.")
    _rating_in_flight.add(key)
    try:
        # Google is the source of truth: a rating made in the Google Ads Leads
        # page since our last sync must not be overwritten or duplicated.
        try:
            if await ads_api.lead_feedback_submitted(cid, lead_id):
                await update_lead(client["id"], lead_id, {"google_feedback_submitted": 1})
                raise HTTPException(status_code=409, detail="This lead was already rated in Google Ads.")
            decision = await ads_api.provide_lead_feedback(cid, lead_id, answer, reason, comment)
        except ads_api.AdsApiError as e:
            logger.warning(f"[{client['slug']}] Lead {lead_id}: rating not sent: {e}")
            # 424, not 502: Cloudflare replaces 502s with its own page and the JSON is lost.
            raise HTTPException(status_code=424, detail=f"Google didn't accept the rating: {e}")
        record = {"answer": answer, "reason": reason, "comment": comment, "credit_decision": decision,
                  "sent_by": (_current_admin(request) or {}).get("name"),
                  # Eastern, like the other displayed times (fmt_call_date shows it as-is).
                  "sent_at": _datetime.now(_EASTERN).replace(tzinfo=None).isoformat(timespec="seconds")}
        await update_lead(client["id"], lead_id, {"google_feedback_json": json.dumps(record),
                                                  "google_feedback_submitted": 1})
        logger.info(f"[{client['slug']}] Lead {lead_id}: rated {answer}/{reason} in Google → {decision}")
        await _log(request, "Rated lead in Google", client_id=client["id"], lead_id=lead_id,
                   detail=f"{answer}{' / ' + reason if reason else ''} → {decision}")
    finally:
        _rating_in_flight.discard(key)
    return {**record, "credit_label": lead_feedback.CREDIT_DECISIONS.get(decision, decision)}


@app.delete("/leads/{lead_id}")
async def remove_lead(request: Request, lead_id: str, _csrf: None = Depends(_csrf_header)):
    if not _is_admin(request):
        raise HTTPException(status_code=403)
    ctx = await _admin_context(request)
    client = ctx["current_client"]
    if not client:
        raise HTTPException(status_code=400, detail="No client selected.")
    lead = await get_lead(client["id"], lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    if lead.get("audio_url") and not await r2_delete(lead["audio_url"]):
        raise HTTPException(status_code=409, detail="Couldn't delete the recording from storage; lead kept. Try again.")
    if lead.get("audio_path"):
        Path(lead["audio_path"]).unlink(missing_ok=True)
    await delete_lead(client["id"], lead_id)
    await _log(request, "Deleted lead", client_id=client["id"], lead_id=lead_id)
    return {"message": f"Lead {lead_id} deleted"}


def _range_audio_response(request: Request, data: bytes, headers: dict) -> Response:
    """
    Serve audio bytes with HTTP Range support. Without Accept-Ranges/206
    responses, browsers disable seeking on the <audio> player — dragging the
    playhead does nothing.
    """
    total = len(data)
    headers = {**headers, "Accept-Ranges": "bytes"}
    range_header = request.headers.get("range", "")
    m = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), total - 1) if m.group(2) else total - 1
        else:  # suffix range: last N bytes
            start = max(total - int(m.group(2)), 0)
            end = total - 1
        if start >= total or start > end:
            return Response(
                status_code=416,
                headers={**headers, "Content-Range": f"bytes */{total}"},
            )
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        return Response(
            content=data[start:end + 1],
            status_code=206,
            media_type="audio/mpeg",
            headers=headers,
        )
    return Response(content=data, media_type="audio/mpeg", headers=headers)


@app.get("/audio/{lead_id}")
async def serve_audio(request: Request, lead_id: str, download: bool = False, token: str | None = None):
    # Two ways in: a signed audio token (used by CRM webhook consumers) that
    # authorises one specific lead, or a logged-in admin session.
    client_id = verify_audio_token(token, lead_id) if token else None
    if client_id is None:
        if not _is_admin(request):
            raise HTTPException(status_code=403)
        ctx = await _admin_context(request)
        client = ctx["current_client"]
        if not client:
            raise HTTPException(status_code=400, detail="No client selected.")
        client_id = client["id"]
    lead = await get_lead(client_id, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Audio not found")
    headers = {}
    if download:
        name = (lead.get("caller_name") or lead_id).replace(" ", "_")
        headers["Content-Disposition"] = f'attachment; filename="{name}.mp3"'
    path = Path(lead["audio_path"]) if lead.get("audio_path") else None
    if path and path.exists():
        return _range_audio_response(request, path.read_bytes(), headers)
    if lead.get("audio_url"):
        data = await r2_get_audio(lead["audio_url"])
        if data:
            return _range_audio_response(request, data, headers)
    raise HTTPException(status_code=404, detail="Audio not found")


# ── Read-only client portal ───────────────────────────────────────────────────

def _safe_portal_next(slug: str, nxt: str | None) -> str:
    """Validate a post-login redirect target — must be a path within this portal."""
    default = f"/portal/{slug}/leads"
    if nxt and nxt.startswith(f"/portal/{slug}/") and "//" not in nxt[1:] and "\\" not in nxt:
        return nxt
    return default


@app.get("/portal/{slug}", response_class=HTMLResponse)
async def portal_login_page(request: Request, slug: str, next: str = ""):
    client = await get_client_by_slug(slug)
    if not client or not (client.get("portal_password") or slug in _portal_user_slugs):
        raise HTTPException(status_code=404, detail="Portal not found")
    dest = _safe_portal_next(slug, next)
    # Already logged in?
    if _portal_slug(request) == slug:
        return RedirectResponse(dest, status_code=302)
    return _portal_login_page(request, client, dest)


def _portal_login_page(request: Request, client: dict, dest: str, mode: str | None = None,
                       error: str | None = None, status_code: int = 200, **extra):
    """mode: 'email' (ask for an email), 'password' (shared password), 'sent',
    'confirm' (a link was opened: press to sign in), 'expired'."""
    if mode is None:
        mode = "email" if client["slug"] in _portal_user_slugs else "password"
    return templates.TemplateResponse(request, "portal_login.html", {
        "client": client, "next": dest, "mode": mode, "error": error, "link_minutes": PORTAL_LINK_MINUTES,
        **extra}, status_code=status_code)


_link_requests: dict[str, list[float]] = {}


def _over_limit(key: str, limit: int, window: int = 900) -> bool:
    """Simple in-memory rate limit: True if `key` was used `limit` times in `window` seconds."""
    now = _time.time()
    hits = [t for t in _link_requests.get(key, []) if now - t < window]
    if len(hits) >= limit:
        _link_requests[key] = hits
        return True
    hits.append(now)
    _link_requests[key] = hits
    return False


def _hash_token(token: str) -> str:
    import hashlib
    return hashlib.sha256(token.encode()).hexdigest()


@app.post("/portal/{slug}/link")
async def portal_send_link(request: Request, slug: str, email: str = Form(...), next: str = Form(""),
                           _csrf: None = Depends(_csrf_form)):
    """Email a one-time sign-in link. Same answer whether or not the address has access."""
    client = await get_client_by_slug(slug)
    if not client or slug not in _portal_user_slugs:
        raise HTTPException(status_code=404, detail="Portal not found")
    dest = _safe_portal_next(slug, next)
    email = email.strip().lower()
    if _over_limit(f"ip:{_client_ip(request)}", 5) or _over_limit(f"email:{slug}:{email}", 3):
        return _portal_login_page(request, client, dest, "email", status_code=429,
                                  error="Too many sign-in emails requested. Try again in 15 minutes.")
    user = await find_portal_user(client["id"], email)
    if user and user["is_active"]:
        token = _secrets.token_urlsafe(32)
        await create_portal_login_link(_hash_token(token), user["id"], dest, PORTAL_LINK_MINUTES)
        link = f"{BASE_URL or str(request.base_url).rstrip('/')}/portal/{slug}/auth?t={token}"
        try:
            await alerts.send_email_to(
                [user["email"]], f"Your sign-in link for {client['name']} lead reports",
                f"Hi {user['name']},\n\nHere is your sign-in link for {client['name']}'s lead reports:\n\n{link}\n\n"
                f"It works once and expires in {PORTAL_LINK_MINUTES} minutes. If you didn't ask for it, "
                f"you can ignore this email.\n\nTriple Take Marketing", alerts.client_sender(), alerts.client_reply_to())
        except Exception as e:
            logger.error(f"[portal] sign-in email to {user['email']} failed: {e}")
    else:
        logger.info(f"[portal] sign-in link requested for {email} on {slug}: no active portal user.")
    return _portal_login_page(request, client, dest, "sent", email=email)


@app.get("/portal/{slug}/auth", response_class=HTMLResponse)
async def portal_link_landing(request: Request, slug: str, t: str = ""):
    """The emailed link lands here. Signing in needs a button press, because email
    security scanners open links on their own and would use up a one-time link."""
    client = await get_client_by_slug(slug)
    if not client:
        raise HTTPException(status_code=404, detail="Portal not found")
    dest = _safe_portal_next(slug, "")
    link = await peek_portal_login_link(_hash_token(t)) if t else None
    user = _portal_users.get(link["portal_user_id"]) if link else None
    if not user or user["client_slug"] != slug:
        return _portal_login_page(request, client, dest, "expired")
    return _portal_login_page(request, client, link["next_path"] or dest, "confirm", token=t, user=user)


@app.post("/portal/{slug}/auth")
async def portal_link_sign_in(request: Request, slug: str, t: str = Form(...), _csrf: None = Depends(_csrf_form)):
    client = await get_client_by_slug(slug)
    if not client:
        raise HTTPException(status_code=404, detail="Portal not found")
    link = await consume_portal_login_link(_hash_token(t))
    user = _portal_users.get(link["portal_user_id"]) if link else None
    if not user or user["client_slug"] != slug:
        return _portal_login_page(request, client, _safe_portal_next(slug, ""), "expired", status_code=400)
    await touch_portal_login(user["id"])
    await log_activity(None, f"{user['name']} ({client['name']})", "Signed in to the client portal",
                       client_id=client["id"], detail=user["email"])
    response = RedirectResponse(_safe_portal_next(slug, link["next_path"] or ""), status_code=302)
    response.set_cookie("portal_session", _sign(f"pu:{user['id']}:{user['session_version']}"), httponly=True,
                        samesite="lax", secure=_COOKIE_SECURE, max_age=86400 * 30)
    return response


@app.post("/portal/{slug}/logout")
async def portal_logout(slug: str, _csrf: None = Depends(_csrf_form)):
    response = RedirectResponse(f"/portal/{slug}", status_code=302)
    response.delete_cookie("portal_session")
    return response


@app.post("/portal/{slug}/login")
async def portal_login(request: Request, slug: str, password: str = Form(...), next: str = Form(""), _csrf: None = Depends(_csrf_form)):
    client = await get_client_by_slug(slug)
    if not client or not client.get("portal_password"):
        raise HTTPException(status_code=404, detail="Portal not found")
    dest = _safe_portal_next(slug, next)
    if slug in _portal_user_slugs:
        return _portal_login_page(request, client, dest, "email", status_code=403,
                                  error="This portal now uses email sign-in links. Enter your email below.")
    key = f"portal:{slug}:{_client_ip(request)}"
    locked = _login_lockout_remaining(key)
    if locked:
        return templates.TemplateResponse(
            request, "portal_login.html",
            {"client": client, "next": dest, "mode": "password",
             "error": f"Too many attempts. Try again in {locked // 60 + 1} minute(s)."},
            status_code=429,
        )
    if bcrypt.checkpw(password.encode(), client["portal_password"].encode()):
        _clear_login_failures(key)
        response = RedirectResponse(dest, status_code=302)
        response.set_cookie("portal_session", _sign(slug), httponly=True, samesite="lax",
                            secure=_COOKIE_SECURE, max_age=86400 * 30)
        return response
    _record_login_failure(key)
    return _portal_login_page(request, client, dest, "password", error="Incorrect password", status_code=401)


@app.get("/portal/{slug}/export/leads.csv")
async def portal_export_leads_csv(request: Request, slug: str):
    """Client-facing CSV export, honouring the portal's active filters + search."""
    if _portal_slug(request) != slug:
        raise HTTPException(status_code=403, detail="Not authenticated")
    client = await get_client_by_slug(slug)
    if not client:
        raise HTTPException(status_code=404, detail="Portal not found")
    leads = await get_all_leads(
        client["id"], limit=10000, offset=0,
        filter_answered=request.query_params.getlist("answered") or None,
        filter_charged=request.query_params.getlist("charged") or None,
        search=(request.query_params.get("q") or "").strip() or None,
    )
    return _leads_csv_response(client, leads)


@app.get("/portal/{slug}/leads", response_class=HTMLResponse)
async def portal_leads(request: Request, slug: str, page: int = 1):
    if _portal_slug(request) != slug:
        return RedirectResponse(f"/portal/{slug}", status_code=302)
    # (deep links to a specific lead carry ?next= via portal_lead_detail)
    client = await get_client_by_slug(slug)
    if not client:
        raise HTTPException(status_code=404, detail="Portal not found")

    filter_answered = request.query_params.getlist("answered") or None
    filter_charged = request.query_params.getlist("charged") or None
    search = (request.query_params.get("q") or "").strip() or None

    page_size = 25
    offset = (page - 1) * page_size
    leads = _enrich_leads(await get_all_leads(
        client["id"], limit=page_size, offset=offset,
        filter_answered=filter_answered, filter_charged=filter_charged, search=search,
    ))
    total = await get_leads_count(client["id"],
                                  filter_answered=filter_answered,
                                  filter_charged=filter_charged, search=search)

    chart_leads_json, chart_days_json, has_impressions = await _get_week_chart_data(client["id"])

    return templates.TemplateResponse(request, "index.html", {
        "leads": leads,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (total + page_size - 1) // page_size),
        "is_authenticated": False,
        "portal_mode": True,
        "portal_slug": slug,
        "current_client": client,
        "all_clients": [],
        "filter_answered": filter_answered or [],
        "filter_charged": filter_charged or [],
        "search_query": search or "",
        "weekly_chart_leads_json": chart_leads_json,
        "weekly_chart_weeks_json": chart_days_json,
        "chart_has_impressions": has_impressions,
    })


@app.get("/portal/{slug}/leads/{lead_id}", response_class=HTMLResponse)
async def portal_lead_detail(request: Request, slug: str, lead_id: str):
    if _portal_slug(request) != slug:
        return RedirectResponse(f"/portal/{slug}?next={quote(request.url.path)}", status_code=302)
    client = await get_client_by_slug(slug)
    if not client:
        raise HTTPException(status_code=404, detail="Portal not found")

    lead = await get_lead(client["id"], lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    if lead.get("analysis_json"):
        try:
            lead["analysis_data"] = json.loads(lead["analysis_json"])
        except Exception:
            lead["analysis_data"] = {}

    return templates.TemplateResponse(request, "lead.html", {
        "lead": lead,
        "portal_mode": True,
        "portal_slug": slug,
        "current_client": client,
        "all_clients": [],
    })


@app.get("/portal/{slug}/audio/{lead_id}")
async def portal_audio(request: Request, slug: str, lead_id: str, download: bool = False):
    if _portal_slug(request) != slug:
        raise HTTPException(status_code=403, detail="Not authenticated")
    client = await get_client_by_slug(slug)
    if not client:
        raise HTTPException(status_code=404)
    lead = await get_lead(client["id"], lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Audio not found")
    headers = {}
    if download:
        name = (lead.get("caller_name") or lead_id).replace(" ", "_")
        headers["Content-Disposition"] = f'attachment; filename="{name}.mp3"'
    path = Path(lead["audio_path"]) if lead.get("audio_path") else None
    if path and path.exists():
        return _range_audio_response(request, path.read_bytes(), headers)
    if lead.get("audio_url"):
        data = await r2_get_audio(lead["audio_url"])
        if data:
            return _range_audio_response(request, data, headers)
    raise HTTPException(status_code=404, detail="Audio not found")


@app.get("/admin/status")
async def admin_status(request: Request):
    """Operational snapshot — confirms whether auto-sync and Google auth are live."""
    if not _is_admin(request):
        raise HTTPException(status_code=403)

    google_ok = ads_api.enabled()

    # Next scheduled auto-sync run times (only present when SYNC_ENABLED)
    next_runs = []
    for job in _scheduler.get_jobs():
        if job.id.startswith("auto_sync"):
            nrt = getattr(job, "next_run_time", None)
            if nrt:
                next_runs.append(nrt.isoformat())
    next_runs.sort()

    clients = await get_all_clients()
    client_status = [
        {
            "name":            c["name"],
            "slug":            c["slug"],
            "auto_sync_eligible": _can_sync(c),
            "last_synced_at":  c.get("last_synced_at"),
            "last_sync_new_leads": c.get("last_sync_new_leads"),
            "webhook_configured": bool((c.get("webhook_url") or "").strip()),
        }
        for c in clients
    ]

    from app import phone_lookup as _pl
    import time as _t
    return {
        "sync_enabled":          SYNC_ENABLED,
        "google_ads_api":        google_ok,
        "auto_sync_active":      SYNC_ENABLED and google_ok,
        "next_auto_sync_runs":   next_runs,
        "scan_in_progress":      _scan_state["running"],
        "scan_current":          _scan_state.get("current") or None,
        # Phone-reputation (IPQS) health: enabled = API key present in this
        # environment; paused = daily quota exhausted, retrying later.
        "ipqs_enabled":          _pl.enabled(),
        "ipqs_paused_for_quota": _t.time() < _pl._quota_blocked_until,
        "client_count":          len(clients),
        "clients":               client_status,
        "server_time":           _datetime.now(_timezone.utc).isoformat(),
    }


@app.get("/health")
async def health():
    return {"status": "ok"}
