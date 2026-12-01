"""
app/timeutil.py — lead times.

leads.call_date is stored as naive ISO text in UTC ('2026-10-30T15:11:00'),
the way the Google Ads sync writes it. Everything people see (and every
"today" / "last 7 days" / per-day count) is in Eastern, so convert at the
edges: lead_time() for display and day grouping, utc_floor() for the string
comparisons the SQL queries do against call_date.

Other stored timestamps differ: clients.last_synced_at and r30_updated_at are
naive Eastern; activity_log and other timestamptz columns carry their zone.
"""

from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")


def lead_time(call_date: str | None) -> datetime | None:
    """A stored naive-UTC call_date as an aware Eastern datetime, or None."""
    if not call_date:
        return None
    try:
        return datetime.fromisoformat(str(call_date)[:19]).replace(tzinfo=timezone.utc).astimezone(EASTERN)
    except ValueError:
        return None


def lead_day(call_date: str | None) -> date | None:
    """The Eastern calendar day of a stored call_date."""
    dt = lead_time(call_date)
    return dt.date() if dt else None


def utc_floor(when: date | datetime) -> str:
    """An Eastern day (its midnight) or Eastern/aware datetime as the naive-UTC
    ISO text call_date is stored in, for `call_date >= ...` comparisons."""
    if not isinstance(when, datetime):
        when = datetime.combine(when, time.min)
    if when.tzinfo is None:
        when = when.replace(tzinfo=EASTERN)
    return when.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def fmt_lead_time(call_date: str | None) -> str:
    """'Thu, May 22 at 3:14 PM' in Eastern, from a naive-UTC timestamp."""
    dt = lead_time(call_date)
    if dt is None:
        return call_date or "—"
    return f"{dt:%a, %b} {dt.day} at {dt:%-I:%M %p}"


# Postgres expression for a stored call_date's Eastern day ('YYYY-MM-DD').
SQL_EASTERN_DAY = ("to_char((call_date::timestamp AT TIME ZONE 'UTC') AT TIME ZONE 'America/New_York', "
                   "'YYYY-MM-DD')")
