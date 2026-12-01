"""
app/database.py — asyncpg-backed, multi-tenant PostgreSQL.

Pool lifecycle:
  Call init_db() once at startup (creates tables + warms pool).
  Call close_db() once at shutdown.

All lead operations require client_id. The leads PK is (id TEXT, client_id INTEGER).
"""

import asyncpg
import logging
import os
from typing import Optional

from app.timeutil import SQL_EASTERN_DAY

logger = logging.getLogger(__name__)

_pool: asyncpg.Pool | None = None


async def init_db() -> None:
    global _pool
    database_url = os.environ["DATABASE_URL"]
    _pool = await asyncpg.create_pool(
        database_url,
        min_size=2,
        max_size=10,
        command_timeout=60,
    )
    async with _pool.acquire() as conn:
        await conn.execute(_SCHEMA_SQL)
    logger.info("Database pool ready.")


async def close_db() -> None:
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


def _get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("Database pool not initialised — call init_db() first.")
    return _pool


# ── Schema ────────────────────────────────────────────────────────────────────

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS clients (
    id              SERIAL PRIMARY KEY,
    name            TEXT NOT NULL,
    slug            TEXT NOT NULL UNIQUE,
    lead_list_url   TEXT,
    portal_password TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS leads (
    id                      TEXT    NOT NULL,
    client_id               INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    caller_name             TEXT,
    caller_phone            TEXT,
    location                TEXT,
    call_date               TEXT,
    call_duration_seconds   INTEGER,
    charge_status           TEXT,
    job_type                TEXT,
    lead_url                TEXT,
    audio_url               TEXT,
    audio_path              TEXT,
    scrape_status           TEXT NOT NULL DEFAULT 'pending',
    transcription_status    TEXT NOT NULL DEFAULT 'pending',
    analysis_status         TEXT NOT NULL DEFAULT 'pending',
    transcript              TEXT,
    is_answered             INTEGER,
    qualification_score     INTEGER,
    qualification_reason    TEXT,
    call_summary            TEXT,
    analysis_json           TEXT,
    error_message           TEXT,
    scraped_at              TEXT,
    transcribed_at          TEXT,
    analyzed_at             TEXT,
    created_at              TEXT NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    PRIMARY KEY (id, client_id)
);

CREATE INDEX IF NOT EXISTS idx_leads_client_id ON leads (client_id);
CREATE INDEX IF NOT EXISTS idx_leads_call_date ON leads (client_id, call_date DESC NULLS LAST);

ALTER TABLE leads ADD COLUMN IF NOT EXISTS lead_type TEXT;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS contact_name TEXT;
-- Caller reputation + spam scoring
ALTER TABLE leads ADD COLUMN IF NOT EXISTS phone_lookup_json TEXT;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS spam_score INTEGER;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS spam_reasons TEXT;
-- JSON list of {check, status, detail} describing every spam signal evaluated.
ALTER TABLE leads ADD COLUMN IF NOT EXISTS spam_signals TEXT;
ALTER TABLE clients ADD COLUMN IF NOT EXISTS portal_password_plain TEXT;
-- Portal passwords used to be kept readable here as well as hashed. No longer
-- written or shown; clear any old copies (portal_password keeps the hash).
UPDATE clients SET portal_password_plain = NULL WHERE portal_password_plain IS NOT NULL;
ALTER TABLE clients ADD COLUMN IF NOT EXISTS last_synced_at TEXT;
ALTER TABLE clients ADD COLUMN IF NOT EXISTS last_sync_new_leads INTEGER;
ALTER TABLE clients ADD COLUMN IF NOT EXISTS webhook_url TEXT;
ALTER TABLE clients ADD COLUMN IF NOT EXISTS webhook_secret TEXT;
ALTER TABLE clients ADD COLUMN IF NOT EXISTS business_type TEXT;
-- LSA advertiser ID as shown in Google's account picker (NOT the cid in the URL).
ALTER TABLE clients ADD COLUMN IF NOT EXISTS google_account_id TEXT;
-- Demo/sandbox accounts: excluded from scraping, syncing, and phone lookups.
ALTER TABLE clients ADD COLUMN IF NOT EXISTS is_demo INTEGER DEFAULT 0;
-- Dormant accounts can be toggled off: hidden from the agency dashboard and
-- excluded from auto-sync / lookup tracking until reactivated.
ALTER TABLE clients ADD COLUMN IF NOT EXISTS is_active INTEGER DEFAULT 1;
-- Rolling 30-day Reports snapshot (spend + charged leads), refreshed on sync.
ALTER TABLE clients ADD COLUMN IF NOT EXISTS r30_spend REAL;
ALTER TABLE clients ADD COLUMN IF NOT EXISTS r30_leads INTEGER;
ALTER TABLE clients ADD COLUMN IF NOT EXISTS r30_updated_at TEXT;
-- Google Ads customer id to read leads from through the Google Ads API. Set once
-- Google has moved the account's Local Services Ads to a pay-per-lead Performance
-- Max campaign — its leads then stop appearing in the inbox the scraper reads.
ALTER TABLE clients ADD COLUMN IF NOT EXISTS ads_customer_id TEXT;
-- Google's "Rate this lead" survey. google_feedback_submitted mirrors Google's
-- lead_feedback_submitted flag (set by a rating sent from here OR made in the
-- Google Ads Leads page); google_feedback_json records what this app sent:
-- {answer, reason, comment, sent_at, credit_decision}.
-- Retention (13 months): personal data removed, stats kept. See app/retention.py.
ALTER TABLE leads ADD COLUMN IF NOT EXISTS scrubbed_at TIMESTAMPTZ;
-- Offboarding: sync/portal off at offboarded_at; everything deleted after delete_after.
ALTER TABLE clients ADD COLUMN IF NOT EXISTS offboarded_at TIMESTAMPTZ;
ALTER TABLE clients ADD COLUMN IF NOT EXISTS delete_after TIMESTAMPTZ;
-- Client email digest to the client's portal users: 'off' | 'daily' | 'weekly'.
ALTER TABLE clients ADD COLUMN IF NOT EXISTS digest_frequency TEXT DEFAULT 'off';
ALTER TABLE clients ADD COLUMN IF NOT EXISTS digest_last_sent TIMESTAMPTZ;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS google_feedback_submitted INTEGER;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS google_feedback_json TEXT;

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id              SERIAL PRIMARY KEY,
    lead_id         TEXT    NOT NULL,
    client_id       INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    status          TEXT    NOT NULL DEFAULT 'pending',
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT,
    next_attempt_at TEXT,
    response_code   INTEGER,
    error_message   TEXT,
    created_at      TEXT NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
);
CREATE INDEX IF NOT EXISTS idx_wh_deliveries_status ON webhook_deliveries (status);
CREATE INDEX IF NOT EXISTS idx_wh_deliveries_lead   ON webhook_deliveries (client_id, lead_id);

CREATE TABLE IF NOT EXISTS app_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- What each client costs to run: paid API calls per client per Eastern day
-- (client_id 0 = not tied to a client). No foreign key: cost history outlives
-- an offboarded client.
CREATE TABLE IF NOT EXISTS api_usage (
    day        DATE    NOT NULL,
    client_id  INTEGER NOT NULL,
    service    TEXT    NOT NULL,          -- transcription | ai | phone_check
    calls      INTEGER NOT NULL DEFAULT 0,
    units      NUMERIC NOT NULL DEFAULT 0, -- audio minutes | tokens | lookups
    cost_usd   NUMERIC NOT NULL DEFAULT 0,
    estimated  BOOLEAN NOT NULL DEFAULT FALSE, -- backfilled from stored leads
    PRIMARY KEY (day, client_id, service)
);

CREATE TABLE IF NOT EXISTS daily_metrics (
    client_id   INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    date        TEXT    NOT NULL,         -- YYYY-MM-DD (Eastern business day)
    impressions INTEGER,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (client_id, date)
);

CREATE TABLE IF NOT EXISTS account_notes (
    id         SERIAL PRIMARY KEY,
    client_id  INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    note_date  TEXT    NOT NULL,         -- YYYY-MM-DD the note is about
    body       TEXT    NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_account_notes_client ON account_notes (client_id, note_date);

-- Team members allowed into the admin. They sign in with "Sign in with Google"
-- using this email; the shared ADMIN_PASSWORD only works during first-time
-- setup or recovery. session_version is bumped to sign a person out everywhere.
CREATE TABLE IF NOT EXISTS admin_users (
    id              SERIAL PRIMARY KEY,
    email           TEXT    NOT NULL UNIQUE,
    name            TEXT    NOT NULL,
    is_active       INTEGER NOT NULL DEFAULT 1,
    session_version INTEGER NOT NULL DEFAULT 1,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_login_at   TIMESTAMPTZ
);

-- Who did what in the admin: logins, ratings sent to Google, client and
-- lead changes, team changes. admin_name is copied so entries survive renames.
CREATE TABLE IF NOT EXISTS activity_log (
    id             SERIAL PRIMARY KEY,
    at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    admin_user_id  INTEGER,
    admin_name     TEXT,
    action         TEXT    NOT NULL,
    client_id      INTEGER,
    lead_id        TEXT,
    detail         TEXT
);
CREATE INDEX IF NOT EXISTS idx_activity_log_at ON activity_log (at DESC);

-- Client portal users: each signs in with a one-time link emailed to them.
-- Once a client has one, its shared portal password stops working.
CREATE TABLE IF NOT EXISTS portal_users (
    id              SERIAL PRIMARY KEY,
    client_id       INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    email           TEXT    NOT NULL,
    name            TEXT    NOT NULL,
    is_active       INTEGER NOT NULL DEFAULT 1,
    session_version INTEGER NOT NULL DEFAULT 1,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_login_at   TIMESTAMPTZ,
    UNIQUE (client_id, email)
);

-- One-time sign-in links (only a SHA-256 of the token is stored).
CREATE TABLE IF NOT EXISTS portal_login_links (
    token_hash      TEXT PRIMARY KEY,
    portal_user_id  INTEGER NOT NULL REFERENCES portal_users(id) ON DELETE CASCADE,
    next_path       TEXT,
    expires_at      TIMESTAMPTZ NOT NULL,
    used_at         TIMESTAMPTZ
);
"""


# ── Client CRUD ───────────────────────────────────────────────────────────────

async def get_all_clients() -> list[dict]:
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch("SELECT * FROM clients ORDER BY name")
        return [dict(r) for r in rows]


async def get_client(client_id: int) -> Optional[dict]:
    async with _get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM clients WHERE id = $1", client_id
        )
        return dict(row) if row else None


async def get_client_by_slug(slug: str) -> Optional[dict]:
    """Client portal lookup. Offboarded clients are hidden, which closes their portal."""
    async with _get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM clients WHERE slug = $1 AND offboarded_at IS NULL", slug
        )
        return dict(row) if row else None


async def create_client(
    name: str,
    slug: str,
    lead_list_url: Optional[str],
    portal_password_hash: Optional[str],
) -> dict:
    async with _get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO clients (name, slug, lead_list_url, portal_password)
            VALUES ($1, $2, $3, $4)
            RETURNING *
            """,
            name, slug, lead_list_url, portal_password_hash,
        )
        return dict(row)


async def update_client(client_id: int, updates: dict) -> Optional[dict]:
    if not updates:
        return await get_client(client_id)
    set_parts = []
    values = [client_id]
    for i, (k, v) in enumerate(updates.items(), start=2):
        set_parts.append(f"{k} = ${i}")
        values.append(v)
    sql = f"UPDATE clients SET {', '.join(set_parts)} WHERE id = $1 RETURNING *"
    async with _get_pool().acquire() as conn:
        row = await conn.fetchrow(sql, *values)
        return dict(row) if row else None


async def delete_client(client_id: int) -> None:
    async with _get_pool().acquire() as conn:
        await conn.execute("DELETE FROM clients WHERE id = $1", client_id)


# ── Lead CRUD ─────────────────────────────────────────────────────────────────

async def upsert_lead(client_id: int, lead: dict) -> None:
    data = {**lead, "client_id": client_id}
    cols = list(data.keys())
    vals = list(data.values())
    placeholders = ", ".join(f"${i+1}" for i in range(len(cols)))
    col_names = ", ".join(cols)
    update_parts = ", ".join(
        f"{c} = EXCLUDED.{c}" for c in cols if c not in ("id", "client_id")
    )
    sql = f"""
        INSERT INTO leads ({col_names}) VALUES ({placeholders})
        ON CONFLICT (id, client_id) DO UPDATE SET {update_parts}
    """
    async with _get_pool().acquire() as conn:
        await conn.execute(sql, *vals)


async def update_lead(client_id: int, lead_id: str, updates: dict) -> None:
    if not updates:
        return
    set_parts = []
    values = [client_id, lead_id]
    for i, (k, v) in enumerate(updates.items(), start=3):
        set_parts.append(f"{k} = ${i}")
        values.append(v)
    sql = f"UPDATE leads SET {', '.join(set_parts)} WHERE client_id = $1 AND id = $2"
    async with _get_pool().acquire() as conn:
        await conn.execute(sql, *values)


async def get_lead(client_id: int, lead_id: str) -> Optional[dict]:
    async with _get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM leads WHERE client_id = $1 AND id = $2",
            client_id, lead_id,
        )
        return dict(row) if row else None


def _build_lead_where(client_id: int,
                       filter_answered: list[str] | None,
                       filter_charged: list[str] | None,
                       search: str | None = None) -> tuple[str, list]:
    """Build a WHERE clause + params list for lead queries with optional filters."""
    conditions = ["client_id = $1"]
    params: list = [client_id]

    def _p(val):
        params.append(val)
        return f"${len(params)}"

    if search and search.strip():
        like = f"%{search.strip()}%"
        cols = ("caller_name", "contact_name", "caller_phone", "location",
                "job_type", "transcript", "call_summary", "qualification_reason", "id")
        conditions.append("(" + " OR ".join(f"{c} ILIKE {_p(like)}" for c in cols) + ")")

    if filter_answered:
        parts = []
        for v in filter_answered:
            if v == "yes":
                parts.append("(is_answered = 1 AND (lead_type IS NULL OR lead_type != 'message'))")
            elif v == "missed":
                parts.append("(is_answered = 0 AND (lead_type IS NULL OR lead_type != 'message'))")
            elif v == "message":
                parts.append("lead_type = 'message'")
        if parts:
            conditions.append(f"({' OR '.join(parts)})")

    if filter_charged:
        parts = []
        for v in filter_charged:
            if v == "charged":
                parts.append(f"(charge_status ILIKE {_p('%charged%')} AND charge_status NOT ILIKE {_p('%not%')})")
            elif v == "in-review":
                parts.append(f"charge_status ILIKE {_p('%review%')}")
            elif v == "not-charged":
                parts.append(f"charge_status ILIKE {_p('%not%')}")
            elif v == "credited":
                parts.append(f"(charge_status ILIKE {_p('%credit%')} OR charge_status ILIKE {_p('%refund%')})")
        if parts:
            conditions.append(f"({' OR '.join(parts)})")

    return " AND ".join(conditions), params


async def get_all_leads(client_id: int, limit: int = 100, offset: int = 0,
                        filter_answered: list[str] | None = None,
                        filter_charged: list[str] | None = None,
                        search: str | None = None) -> list[dict]:
    where, params = _build_lead_where(client_id, filter_answered, filter_charged, search)
    lim_p = f"${len(params)+1}"
    off_p = f"${len(params)+2}"
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT * FROM leads
            WHERE {where}
            ORDER BY call_date DESC NULLS LAST, created_at DESC
            LIMIT {lim_p} OFFSET {off_p}
            """,
            *params, limit, offset,
        )
        return [dict(r) for r in rows]


async def get_leads_count(client_id: int,
                          filter_answered: list[str] | None = None,
                          filter_charged: list[str] | None = None,
                          search: str | None = None) -> int:
    where, params = _build_lead_where(client_id, filter_answered, filter_charged, search)
    async with _get_pool().acquire() as conn:
        val = await conn.fetchval(
            f"SELECT COUNT(*) FROM leads WHERE {where}", *params
        )
        return val or 0


async def delete_lead(client_id: int, lead_id: str) -> None:
    async with _get_pool().acquire() as conn:
        await conn.execute(
            "DELETE FROM leads WHERE client_id = $1 AND id = $2",
            client_id, lead_id,
        )


# ── Webhook delivery CRUD ─────────────────────────────────────────────────────

async def create_webhook_delivery(client_id: int, lead_id: str) -> dict:
    async with _get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO webhook_deliveries (client_id, lead_id) VALUES ($1, $2) RETURNING *",
            client_id, lead_id,
        )
        return dict(row)


async def get_webhook_delivery(client_id: int, lead_id: str) -> Optional[dict]:
    """Most recent delivery record for this (client, lead) pair."""
    async with _get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """SELECT * FROM webhook_deliveries
               WHERE client_id = $1 AND lead_id = $2
               ORDER BY created_at DESC LIMIT 1""",
            client_id, lead_id,
        )
        return dict(row) if row else None


async def update_webhook_delivery(delivery_id: int, updates: dict) -> None:
    if not updates:
        return
    set_parts = []
    values    = [delivery_id]
    for i, (k, v) in enumerate(updates.items(), start=2):
        set_parts.append(f"{k} = ${i}")
        values.append(v)
    async with _get_pool().acquire() as conn:
        await conn.execute(
            f"UPDATE webhook_deliveries SET {', '.join(set_parts)} WHERE id = $1",
            *values,
        )


async def get_pending_webhook_retries() -> list[dict]:
    """Retrying deliveries whose next_attempt_at is now or past (UTC ISO comparison).

    next_attempt_at is a fixed-width zero-padded ISO string (YYYY-MM-DDTHH:MM:SS),
    so lexicographic comparison is equivalent to chronological comparison.
    """
    from datetime import datetime, timezone
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT * FROM webhook_deliveries
               WHERE status = 'retrying'
                 AND next_attempt_at IS NOT NULL
                 AND next_attempt_at <= $1
               ORDER BY next_attempt_at ASC LIMIT 50""",
            now_utc,
        )
    return [dict(r) for r in rows]


async def get_failed_webhook_count(client_id: int) -> int:
    async with _get_pool().acquire() as conn:
        return await conn.fetchval(
            "SELECT COUNT(*) FROM webhook_deliveries WHERE client_id = $1 AND status = 'failed'",
            client_id,
        ) or 0


async def get_webhook_deliveries_for_lead(client_id: int, lead_id: str) -> list[dict]:
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT * FROM webhook_deliveries
               WHERE client_id = $1 AND lead_id = $2
               ORDER BY created_at DESC""",
            client_id, lead_id,
        )
        return [dict(r) for r in rows]


# ── API usage and costs ───────────────────────────────────────────────────────

async def add_api_usage(day, client_id: int, service: str, units: float, cost: float) -> None:
    async with _get_pool().acquire() as conn:
        await conn.execute(
            """INSERT INTO api_usage (day, client_id, service, calls, units, cost_usd)
               VALUES ($1, $2, $3, 1, $4, $5)
               ON CONFLICT (day, client_id, service) DO UPDATE
               SET calls = api_usage.calls + 1, units = api_usage.units + EXCLUDED.units,
                   cost_usd = api_usage.cost_usd + EXCLUDED.cost_usd""",
            day, client_id, service, units, cost)


async def get_api_usage(since_day) -> list[dict]:
    """Per client and service since an Eastern day: calls, units, cost, any estimated rows."""
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT client_id, service, SUM(calls)::int AS calls, SUM(units)::float AS units,
                      SUM(cost_usd)::float AS cost, BOOL_OR(estimated) AS estimated
               FROM api_usage WHERE day >= $1 GROUP BY client_id, service""", since_day)
        return [dict(r) for r in rows]


async def get_phone_checks_by_day(since_day) -> dict:
    """All clients' IPQS lookups per Eastern day (the allowance is account-wide)."""
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT day, SUM(calls)::int AS n FROM api_usage
               WHERE service = 'phone_check' AND day >= $1 GROUP BY day""", since_day)
        return {r["day"]: r["n"] for r in rows}


async def get_openai_cost_since(since_day) -> float:
    async with _get_pool().acquire() as conn:
        return float(await conn.fetchval(
            """SELECT COALESCE(SUM(cost_usd), 0) FROM api_usage
               WHERE service IN ('transcription', 'ai') AND day >= $1""", since_day))


async def get_lead_counts_since(since_call_date: str) -> dict[int, int]:
    """Leads per client called on/after since_call_date (naive-UTC text, as stored)."""
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT client_id, COUNT(*) AS n FROM leads WHERE call_date >= $1 GROUP BY client_id",
            since_call_date)
        return {r["client_id"]: r["n"] for r in rows}


async def backfill_api_usage(since_call_date: str, prices: dict) -> int:
    """One-time: estimate past usage from stored leads so the Costs page has history
    from day one. Guarded by an app_settings flag in the same transaction; rows are
    marked estimated. Transcription = Google's call length; AI = transcript length
    as tokens (about 4 characters each) through labeling, analysis and naming;
    phone checks = leads with a reputation result."""
    async with _get_pool().acquire() as conn:
        async with conn.transaction():
            first = await conn.fetchval(
                """INSERT INTO app_settings (key, value, updated_at) VALUES ('api_usage_backfilled', '1', NOW())
                   ON CONFLICT (key) DO NOTHING RETURNING key""")
            if not first:
                return 0
            day = f"({SQL_EASTERN_DAY})::date"
            phone = "COALESCE(lead_type, 'phone') <> 'message'"
            # tokens in/out per lead: labeling (phone only) in = text + 250, out = text;
            # analysis in = text + 1500, out = 300; naming in = text + 60, out = 15.
            tin = f"(CASE WHEN {phone} THEN LENGTH(transcript)/4.0 + 250 ELSE 0 END + 2 * LENGTH(transcript)/4.0 + 1560)"
            tout = f"(CASE WHEN {phone} THEN LENGTH(transcript)/4.0 ELSE 0 END + 315)"
            status = await conn.execute(f"""
                INSERT INTO api_usage (day, client_id, service, calls, units, cost_usd, estimated)
                SELECT {day}, client_id, 'transcription', COUNT(*),
                       SUM(COALESCE(call_duration_seconds, 0)) / 60.0,
                       SUM(COALESCE(call_duration_seconds, 0)) / 60.0 * $2, TRUE
                FROM leads WHERE call_date >= $1 AND {phone} AND transcription_status = 'completed'
                  AND client_id IN (SELECT id FROM clients WHERE is_demo = 0)
                GROUP BY 1, 2
                UNION ALL
                SELECT {day}, client_id, 'ai', COUNT(*) * 2, SUM({tin} + {tout}),
                       SUM({tin}) * $3 + SUM({tout}) * $4, TRUE
                FROM leads WHERE call_date >= $1 AND analysis_status = 'completed' AND transcript IS NOT NULL
                  AND client_id IN (SELECT id FROM clients WHERE is_demo = 0)
                GROUP BY 1, 2
                UNION ALL
                SELECT {day}, client_id, 'phone_check', COUNT(*), COUNT(*), 0, TRUE
                FROM leads WHERE call_date >= $1 AND phone_lookup_json IS NOT NULL
                  AND client_id IN (SELECT id FROM clients WHERE is_demo = 0)
                GROUP BY 1, 2
                ON CONFLICT (day, client_id, service) DO NOTHING""",
                since_call_date, prices["transcribe_min"], prices["mini_in"], prices["mini_out"])
            return int(status.split()[-1])


async def convert_demo_call_dates_to_utc() -> int:
    """One-time fix: the demo seed stored call_date in Eastern, real leads are in
    UTC. Shift demo leads to UTC once (guarded by an app_settings flag, in the
    same transaction). Returns rows changed, 0 when already done."""
    async with _get_pool().acquire() as conn:
        async with conn.transaction():
            first = await conn.fetchval(
                """INSERT INTO app_settings (key, value, updated_at) VALUES ('demo_call_dates_utc', '1', NOW())
                   ON CONFLICT (key) DO NOTHING RETURNING key""")
            if not first:
                return 0
            status = await conn.execute(
                """UPDATE leads SET call_date = to_char(
                       (call_date::timestamp AT TIME ZONE 'America/New_York') AT TIME ZONE 'UTC',
                       'YYYY-MM-DD"T"HH24:MI:SS')
                   WHERE client_id IN (SELECT id FROM clients WHERE is_demo = 1)
                     AND call_date ~ '^\\d{4}-\\d{2}-\\d{2}T'""")
            return int(status.split()[-1])


async def shift_client_dates(client_id: int, days: int) -> None:
    """
    Move every lead timestamp and daily-metric date for a client forward by
    `days`. Used to keep the demo account looking live: the same synthetic
    leads slide forward so the newest one is always "today".

    Only ISO-format (YYYY-MM-DD...) values are touched, so legacy/unparseable
    strings are left alone.
    """
    if days <= 0:
        return
    async with _get_pool().acquire() as conn:
        async with conn.transaction():
            for col in ("call_date", "scraped_at", "transcribed_at", "analyzed_at"):
                await conn.execute(
                    f"""UPDATE leads
                        SET {col} = to_char(
                            ({col})::timestamp + make_interval(days => $2),
                            'YYYY-MM-DD"T"HH24:MI:SS')
                        WHERE client_id = $1
                          AND {col} ~ '^\\d{{4}}-\\d{{2}}-\\d{{2}}'""",
                    client_id, days,
                )
            # daily_metrics is keyed on (client_id, date); rewrite rather than
            # UPDATE so the shift can't transiently collide with the primary key.
            rows = await conn.fetch(
                "SELECT date, impressions FROM daily_metrics WHERE client_id = $1", client_id
            )
            if rows:
                await conn.execute("DELETE FROM daily_metrics WHERE client_id = $1", client_id)
                from datetime import date as _d, timedelta as _td
                await conn.executemany(
                    """INSERT INTO daily_metrics (client_id, date, impressions, updated_at)
                       VALUES ($1, $2, $3, NOW())""",
                    [(client_id,
                      (_d.fromisoformat(r["date"]) + _td(days=days)).isoformat(),
                      r["impressions"]) for r in rows],
                )


async def get_max_lead_date(client_id: int) -> Optional[str]:
    """Newest ISO call_date for a client, or None."""
    async with _get_pool().acquire() as conn:
        return await conn.fetchval(
            """SELECT MAX(call_date) FROM leads
               WHERE client_id = $1 AND call_date ~ '^\\d{4}-\\d{2}-\\d{2}'""",
            client_id,
        )


async def get_all_caller_phones() -> list[tuple[int, str]]:
    """(client_id, caller_phone) for every lead with a phone — for cross-account
    repeat-caller detection. Small table; normalization happens in Python."""
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT client_id, caller_phone FROM leads WHERE caller_phone IS NOT NULL AND caller_phone != ''"
        )
        return [(r["client_id"], r["caller_phone"]) for r in rows]


async def find_cached_phone_lookup(digits: str) -> Optional[str]:
    """
    Reuse an existing reputation lookup for the same number from any lead in
    any account, so a repeat caller never costs a second API credit.
    `digits` is E.164-ish without '+' (11 digits, leading 1).
    """
    async with _get_pool().acquire() as conn:
        return await conn.fetchval(
            """SELECT phone_lookup_json FROM leads
               WHERE phone_lookup_json IS NOT NULL
                 AND regexp_replace(caller_phone, '\\D', '', 'g') IN ($1, $2)
               LIMIT 1""",
            digits, digits[1:],
        )


# ── Account notes (agency-side annotations on an account's timeline) ─────────

async def add_account_note(client_id: int, note_date: str, body: str) -> int:
    async with _get_pool().acquire() as conn:
        return await conn.fetchval(
            "INSERT INTO account_notes (client_id, note_date, body) VALUES ($1, $2, $3) RETURNING id",
            client_id, note_date, body,
        )


async def get_account_notes(client_id: int) -> list[dict]:
    """Newest note date first; within a day, most recently written first."""
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, note_date, body, created_at FROM account_notes "
            "WHERE client_id = $1 ORDER BY note_date DESC, created_at DESC",
            client_id,
        )
        return [dict(r) for r in rows]


async def delete_account_note(client_id: int, note_id: int) -> bool:
    async with _get_pool().acquire() as conn:
        res = await conn.execute(
            "DELETE FROM account_notes WHERE id = $1 AND client_id = $2", note_id, client_id)
        return res.endswith(" 1")


# ── App settings (durable key/value) ──────────────────────────────────────────

async def set_setting(key: str, value: str | None) -> None:
    async with _get_pool().acquire() as conn:
        await conn.execute(
            """INSERT INTO app_settings (key, value, updated_at)
               VALUES ($1, $2, NOW())
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()""",
            key, value,
        )


async def get_setting(key: str) -> Optional[str]:
    async with _get_pool().acquire() as conn:
        return await conn.fetchval("SELECT value FROM app_settings WHERE key = $1", key)


async def get_setting_updated_at(key: str) -> Optional[str]:
    async with _get_pool().acquire() as conn:
        val = await conn.fetchval("SELECT updated_at FROM app_settings WHERE key = $1", key)
        return val.isoformat() if val else None


async def get_agency_stats(d7: str, d30: str, d14: str, imp_from: str) -> dict[int, dict]:
    """
    Per-client aggregates for the agency dashboard, keyed by client_id.
    d7/d30/d14 are call_date floors in its stored form, naive-UTC ISO text
    (string comparison is chronological); `daily` is keyed by Eastern day.
    imp_from is the first Eastern day ('YYYY-MM-DD') of the 7-day impressions.
    """
    stats: dict[int, dict] = {}

    def bucket(cid: int) -> dict:
        return stats.setdefault(cid, {
            "leads_7d": 0, "leads_30d": 0, "missed_7d": 0,
            "spam_30d": 0, "impressions_7d": 0, "daily": {},
        })

    async with _get_pool().acquire() as conn:
        for r in await conn.fetch(
            """SELECT client_id,
                      COUNT(*) FILTER (WHERE call_date >= $1)                          AS leads_7d,
                      COUNT(*) FILTER (WHERE call_date >= $2)                          AS leads_30d,
                      COUNT(*) FILTER (WHERE call_date >= $1 AND is_answered = 0
                                        AND (lead_type IS NULL OR lead_type != 'message')) AS missed_7d,
                      COUNT(*) FILTER (WHERE call_date >= $2 AND spam_score >= 70)     AS spam_30d
               FROM leads WHERE call_date >= $2 GROUP BY client_id""",
            d7, d30,
        ):
            b = bucket(r["client_id"])
            b.update(leads_7d=r["leads_7d"], leads_30d=r["leads_30d"],
                     missed_7d=r["missed_7d"], spam_30d=r["spam_30d"])

        for r in await conn.fetch(
            f"""SELECT client_id, {SQL_EASTERN_DAY} AS day, COUNT(*) AS n
               FROM leads WHERE call_date >= $1 AND call_date ~ '^\\d{{4}}-\\d{{2}}-\\d{{2}}T'
               GROUP BY 1, 2""",
            d14,
        ):
            bucket(r["client_id"])["daily"][r["day"]] = r["n"]

        for r in await conn.fetch(
            """SELECT client_id, COALESCE(SUM(impressions), 0) AS imp
               FROM daily_metrics WHERE date >= $1 GROUP BY client_id""",
            imp_from,
        ):
            bucket(r["client_id"])["impressions_7d"] = r["imp"]

    return stats


# ── Daily metrics (ad impressions per day) ────────────────────────────────────

async def upsert_daily_metric(client_id: int, date: str, impressions: Optional[int]) -> None:
    async with _get_pool().acquire() as conn:
        await conn.execute(
            """INSERT INTO daily_metrics (client_id, date, impressions, updated_at)
               VALUES ($1, $2, $3, NOW())
               ON CONFLICT (client_id, date)
               DO UPDATE SET impressions = EXCLUDED.impressions, updated_at = NOW()""",
            client_id, date, impressions,
        )


async def get_daily_metrics(client_id: int, start: str, end: str) -> dict[str, int]:
    """Return {date: impressions} for client between start..end (inclusive, YYYY-MM-DD)."""
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT date, impressions FROM daily_metrics
               WHERE client_id = $1 AND date >= $2 AND date <= $3
                 AND impressions IS NOT NULL""",
            client_id, start, end,
        )
        return {r["date"]: r["impressions"] for r in rows}


# ── Admin users + activity log ────────────────────────────────────────────────

_ADMIN_USER_COLS = "id, email, name, is_active, session_version, created_at, last_login_at"


async def list_admin_users() -> list[dict]:
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(f"SELECT {_ADMIN_USER_COLS} FROM admin_users ORDER BY is_active DESC, name")
        return [dict(r) for r in rows]


async def get_admin_user_by_email(email: str) -> Optional[dict]:
    async with _get_pool().acquire() as conn:
        row = await conn.fetchrow(f"SELECT {_ADMIN_USER_COLS} FROM admin_users WHERE lower(email) = lower($1)", email)
        return dict(row) if row else None


async def get_admin_user(user_id: int) -> Optional[dict]:
    async with _get_pool().acquire() as conn:
        row = await conn.fetchrow(f"SELECT {_ADMIN_USER_COLS} FROM admin_users WHERE id = $1", user_id)
        return dict(row) if row else None


async def create_admin_user(email: str, name: str) -> int:
    async with _get_pool().acquire() as conn:
        return await conn.fetchval(
            "INSERT INTO admin_users (email, name) VALUES (lower($1), $2) RETURNING id", email, name)


async def update_admin_user(user_id: int, updates: dict) -> None:
    """Only these columns may be changed; bump_session signs the person out everywhere."""
    allowed = {"name", "is_active"}
    sets, vals = [], [user_id]
    for k, v in updates.items():
        if k == "bump_session" and v:
            sets.append("session_version = session_version + 1")
        elif k in allowed:
            vals.append(v)
            sets.append(f"{k} = ${len(vals)}")
    if not sets:
        return
    async with _get_pool().acquire() as conn:
        await conn.execute(f"UPDATE admin_users SET {', '.join(sets)} WHERE id = $1", *vals)


async def touch_admin_login(user_id: int) -> None:
    async with _get_pool().acquire() as conn:
        await conn.execute("UPDATE admin_users SET last_login_at = NOW() WHERE id = $1", user_id)


async def log_activity(admin_user_id: Optional[int], admin_name: Optional[str], action: str,
                       client_id: Optional[int] = None, lead_id: Optional[str] = None,
                       detail: Optional[str] = None) -> None:
    async with _get_pool().acquire() as conn:
        await conn.execute(
            """INSERT INTO activity_log (admin_user_id, admin_name, action, client_id, lead_id, detail)
               VALUES ($1, $2, $3, $4, $5, $6)""",
            admin_user_id, admin_name, action, client_id, lead_id, detail)


async def list_activity(limit: int = 200) -> list[dict]:
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT a.at, a.admin_name, a.action, a.lead_id, a.detail, c.name AS client_name
               FROM activity_log a LEFT JOIN clients c ON c.id = a.client_id
               ORDER BY a.at DESC LIMIT $1""", limit)
        return [dict(r) for r in rows]


# ── Alert inputs ──────────────────────────────────────────────────────────────

async def get_unfinished_recent_leads(since_call_date: str) -> list[dict]:
    """Leads from active, non-demo clients called on/after since_call_date
    (Eastern 'YYYY-MM-DDTHH:MM:SS') whose analysis hasn't completed."""
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT l.id, l.client_id, c.name AS client_name, l.lead_type, l.call_date,
                      l.scraped_at, l.scrape_status, l.transcription_status, l.analysis_status,
                      l.error_message
               FROM leads l JOIN clients c ON c.id = l.client_id
               WHERE COALESCE(c.is_demo, 0) = 0 AND COALESCE(c.is_active, 1) = 1
                 AND l.call_date >= $1
                 AND l.analysis_status IS DISTINCT FROM 'completed'
               ORDER BY l.call_date DESC""",
            since_call_date)
        return [dict(r) for r in rows]


async def get_client_lead_activity(since_call_date: str) -> list[dict]:
    """Per active, non-demo client: leads since since_call_date and newest call_date."""
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT c.id, c.name, c.last_synced_at, c.ads_customer_id, c.lead_list_url,
                      COUNT(l.id) FILTER (WHERE l.call_date >= $1) AS leads_30d,
                      MAX(l.call_date) AS newest_call
               FROM clients c LEFT JOIN leads l ON l.client_id = c.id
               WHERE COALESCE(c.is_demo, 0) = 0 AND COALESCE(c.is_active, 1) = 1
               GROUP BY c.id ORDER BY c.name""",
            since_call_date)
        return [dict(r) for r in rows]



# ── Retention + offboarding ───────────────────────────────────────────────────

# Columns cleared when a lead passes the retention period. Kept: id, dates,
# lead type, job type, duration, charge status, answered, lead/spam scores,
# statuses and the "rated in Google" flag, so charts and totals still work.
SCRUB_COLUMNS = (
    "caller_name", "caller_phone", "contact_name", "location", "lead_url",
    "audio_url", "audio_path", "transcript", "call_summary", "qualification_reason",
    "analysis_json", "error_message", "phone_lookup_json", "spam_reasons", "spam_signals",
    "google_feedback_json",
)


async def get_leads_due_for_scrub(before_call_date: str, limit: int = 500) -> list[dict]:
    """Leads called before before_call_date (naive-UTC ISO, as stored) not yet scrubbed, non-demo clients."""
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT l.id, l.client_id, l.audio_url, l.audio_path
               FROM leads l JOIN clients c ON c.id = l.client_id
               WHERE COALESCE(c.is_demo, 0) = 0 AND l.scrubbed_at IS NULL
                 AND l.call_date IS NOT NULL AND l.call_date < $1
               ORDER BY l.call_date LIMIT $2""",
            before_call_date, limit)
        return [dict(r) for r in rows]


async def scrub_lead(client_id: int, lead_id: str) -> None:
    sets = ", ".join(f"{c} = NULL" for c in SCRUB_COLUMNS)
    async with _get_pool().acquire() as conn:
        await conn.execute(
            f"UPDATE leads SET {sets}, scrubbed_at = NOW() WHERE client_id = $1 AND id = $2",
            client_id, lead_id)


async def get_client_audio(client_id: int) -> list[dict]:
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT audio_url, audio_path FROM leads WHERE client_id = $1 "
            "AND (audio_url IS NOT NULL OR audio_path IS NOT NULL)", client_id)
        return [dict(r) for r in rows]


async def set_client_offboarding(client_id: int, delete_after) -> None:
    """Start (delete_after = a datetime) or cancel (None) a client's offboarding."""
    async with _get_pool().acquire() as conn:
        if delete_after is None:
            await conn.execute(
                "UPDATE clients SET offboarded_at = NULL, delete_after = NULL WHERE id = $1", client_id)
        else:
            await conn.execute(
                "UPDATE clients SET offboarded_at = NOW(), delete_after = $2, is_active = 0 WHERE id = $1",
                client_id, delete_after)


async def get_clients_due_for_deletion() -> list[dict]:
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM clients WHERE delete_after IS NOT NULL AND delete_after <= NOW()")
        return [dict(r) for r in rows]


async def get_client_setup_stats(since_call_date: str) -> dict[int, dict]:
    """Per client: leads analyzed in total, and recent leads (called on/after
    since_call_date) not analyzed yet. For the Clients page setup checklist."""
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT client_id,
                      COUNT(*) FILTER (WHERE analysis_status = 'completed') AS analyzed,
                      COUNT(*) FILTER (WHERE call_date >= $1
                                       AND analysis_status IS DISTINCT FROM 'completed') AS unfinished_recent
               FROM leads GROUP BY client_id""",
            since_call_date)
        return {r["client_id"]: dict(r) for r in rows}



# ── Client portal users ───────────────────────────────────────────────────────

async def list_portal_users(client_id: Optional[int] = None) -> list[dict]:
    """Portal users with their client's slug and name; all clients when client_id is None."""
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT u.id, u.client_id, u.email, u.name, u.is_active, u.session_version,
                      u.created_at, u.last_login_at, c.slug AS client_slug, c.name AS client_name
               FROM portal_users u JOIN clients c ON c.id = u.client_id
               WHERE ($1::int IS NULL OR u.client_id = $1)
               ORDER BY u.is_active DESC, u.name""", client_id)
        return [dict(r) for r in rows]


async def get_portal_user(user_id: int) -> Optional[dict]:
    rows = [u for u in await list_portal_users() if u["id"] == user_id]
    return rows[0] if rows else None


async def find_portal_user(client_id: int, email: str) -> Optional[dict]:
    rows = [u for u in await list_portal_users(client_id) if u["email"] == email.strip().lower()]
    return rows[0] if rows else None


async def create_portal_user(client_id: int, email: str, name: str) -> int:
    async with _get_pool().acquire() as conn:
        return await conn.fetchval(
            "INSERT INTO portal_users (client_id, email, name) VALUES ($1, lower($2), $3) RETURNING id",
            client_id, email.strip(), name.strip())


async def update_portal_user(user_id: int, updates: dict) -> None:
    sets, vals = [], [user_id]
    for k, v in updates.items():
        if k == "bump_session" and v:
            sets.append("session_version = session_version + 1")
        elif k in ("name", "is_active"):
            vals.append(v)
            sets.append(f"{k} = ${len(vals)}")
    if sets:
        async with _get_pool().acquire() as conn:
            await conn.execute(f"UPDATE portal_users SET {', '.join(sets)} WHERE id = $1", *vals)


async def touch_portal_login(user_id: int) -> None:
    async with _get_pool().acquire() as conn:
        await conn.execute("UPDATE portal_users SET last_login_at = NOW() WHERE id = $1", user_id)


async def create_portal_login_link(token_hash: str, user_id: int, next_path: str, minutes: int) -> None:
    async with _get_pool().acquire() as conn:
        await conn.execute(
            """INSERT INTO portal_login_links (token_hash, portal_user_id, next_path, expires_at)
               VALUES ($1, $2, $3, NOW() + make_interval(mins => $4))""",
            token_hash, user_id, next_path, minutes)


async def peek_portal_login_link(token_hash: str) -> Optional[dict]:
    """The link if it is still usable (not used, not expired), without using it."""
    async with _get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """SELECT portal_user_id, next_path FROM portal_login_links
               WHERE token_hash = $1 AND used_at IS NULL AND expires_at > NOW()""", token_hash)
        return dict(row) if row else None


async def consume_portal_login_link(token_hash: str) -> Optional[dict]:
    """Use a link exactly once (atomic); None if missing, used or expired."""
    async with _get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """UPDATE portal_login_links SET used_at = NOW()
               WHERE token_hash = $1 AND used_at IS NULL AND expires_at > NOW()
               RETURNING portal_user_id, next_path""", token_hash)
        return dict(row) if row else None


async def delete_old_portal_login_links() -> int:
    async with _get_pool().acquire() as conn:
        res = await conn.execute("DELETE FROM portal_login_links WHERE expires_at < NOW() - INTERVAL '1 day'")
        return int(res.split()[-1])



async def get_leads_between(client_id: int, start_utc: str, end_utc: str) -> list[dict]:
    """Leads called in [start_utc, end_utc). call_date is stored as naive UTC ISO text."""
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(
            """SELECT id, lead_type, call_date, is_answered, charge_status, contact_name, caller_name,
                      job_type, qualification_score, spam_score, analysis_json, analysis_status
               FROM leads WHERE client_id = $1 AND call_date >= $2 AND call_date < $3
               ORDER BY call_date""", client_id, start_utc, end_utc)
        return [dict(r) for r in rows]


async def mark_digest_sent(client_id: int) -> None:
    async with _get_pool().acquire() as conn:
        await conn.execute("UPDATE clients SET digest_last_sent = NOW() WHERE id = $1", client_id)
