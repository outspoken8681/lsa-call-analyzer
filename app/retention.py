"""
app/retention.py — keep client data only as long as agreed.

Runs daily (3 AM Eastern):

1. Retention: a lead called more than RETENTION_MONTHS ago (default 13) loses
   its personal data — recording (R2 + local disk), transcript, summary, caller
   name/phone/location, phone lookup, spam details, rating comment — while its
   stats stay (date, type, job type, duration, charge status, lead and spam
   scores), so charts and totals keep working. See database.SCRUB_COLUMNS.
2. Offboarding: a client offboarded more than OFFBOARD_GRACE_DAYS (30) ago is
   deleted with all its leads, notes and metrics, and its recordings in R2.

Demo accounts are skipped by retention. If an R2 delete fails, the lead (or
client) is left as is and retried the next day, so no recording is orphaned.
Never raises.
"""

import logging
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app import r2
from app.timeutil import utc_floor
from app.database import (delete_client, get_client_audio, get_clients_due_for_deletion,
                          get_leads_due_for_scrub, log_activity, scrub_lead)

logger = logging.getLogger(__name__)
_EASTERN = ZoneInfo("America/New_York")

RETENTION_MONTHS = int(os.getenv("RETENTION_MONTHS", "13"))
OFFBOARD_GRACE_DAYS = 30
AUDIO_DIR = Path(os.getenv("AUDIO_DIR", "audio"))
SYSTEM_ACTOR = "Automatic cleanup"


def retention_cutoff(now: datetime) -> str:
    """call_date (naive-UTC text, as stored) before which leads are scrubbed: 13 months
    back from today, at Eastern midnight."""
    et = now.astimezone(_EASTERN)
    month = et.month - RETENTION_MONTHS
    year = et.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    day = min(et.day, 28)   # avoid invalid dates (e.g. 31st); a few days' slack is fine
    return utc_floor(et.replace(year=year, month=month, day=day).date())


def offboard_deadline(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)) + timedelta(days=OFFBOARD_GRACE_DAYS)


async def _log(action: str, detail: str) -> None:
    """Activity-log entry; a logging failure must never interrupt the cleanup."""
    try:
        await log_activity(None, SYSTEM_ACTOR, action, detail=detail)
    except Exception as e:
        logger.warning(f"[retention] could not record '{action}': {e}")


def _remove_local(path: str | None) -> None:
    if path:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError as e:
            logger.warning(f"[retention] could not remove {path}: {e}")


async def _delete_recording(audio_url: str | None, audio_path: str | None) -> bool:
    """Delete a lead's recording everywhere. False if R2 refused (caller retries later)."""
    if audio_url and not await r2.delete_audio(audio_url):
        return False
    _remove_local(audio_path)
    return True


async def scrub_old_leads(now: datetime) -> int:
    cutoff = retention_cutoff(now)
    done = 0
    for lead in await get_leads_due_for_scrub(cutoff):
        if not await _delete_recording(lead.get("audio_url"), lead.get("audio_path")):
            continue
        await scrub_lead(lead["client_id"], lead["id"])
        done += 1
    if done:
        logger.info(f"[retention] Removed personal data from {done} lead(s) called before {cutoff[:10]}.")
        await _log("Removed personal data from old leads",
                   f"{done} lead(s) called before {cutoff[:10]} ({RETENTION_MONTHS}-month retention)")
    return done


async def delete_offboarded_clients() -> list[str]:
    deleted = []
    for client in await get_clients_due_for_deletion():
        ok = True
        for a in await get_client_audio(client["id"]):
            ok = await _delete_recording(a.get("audio_url"), a.get("audio_path")) and ok
        await r2.delete_prefix(f"{client['slug']}/")   # anything not linked from a lead
        if not ok:
            logger.error(f"[retention] {client['name']}: some recordings couldn't be deleted; retrying tomorrow.")
            continue
        local_dir = AUDIO_DIR / client["slug"]
        if client["slug"] and local_dir.is_dir():
            shutil.rmtree(local_dir, ignore_errors=True)
        await delete_client(client["id"])
        deleted.append(client["name"])
        logger.info(f"[retention] Deleted offboarded client {client['name']} and all its data.")
        await _log("Deleted offboarded client and all its data",
                   f"{client['name']} (offboarded {client['offboarded_at']:%b %-d, %Y})")
    return deleted


async def run(now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    result = {"scrubbed": 0, "deleted_clients": []}
    try:
        result["scrubbed"] = await scrub_old_leads(now)
    except Exception as e:
        logger.exception(f"[retention] lead cleanup failed: {e}")
    try:
        result["deleted_clients"] = await delete_offboarded_clients()
    except Exception as e:
        logger.exception(f"[retention] client deletion failed: {e}")
    return result
