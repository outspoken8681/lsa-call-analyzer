"""
app/usage.py — what each client costs to run.

Every paid call (OpenAI transcription, OpenAI gpt-4o-mini, IPQS phone check)
adds to a per-client, per-day row in api_usage: number of calls, units
(audio minutes, tokens, lookups) and an estimated cost in USD. The Costs page
and the OpenAI budget alert read it.

The client is taken from the surrounding work: functions that process one
client's lead are wrapped with @for_client, so the transcriber, analyzer and
phone lookup don't need a client id passed through. Recording never raises:
a cost row must not break lead processing.

Prices are OpenAI's and IPQS's list prices as of December 2026; costs are
estimates for pricing decisions, not a bill.
"""

import functools
import logging
from contextvars import ContextVar
from datetime import datetime

from app.timeutil import EASTERN

logger = logging.getLogger(__name__)

TRANSCRIBE_PER_MIN = 0.0045            # gpt-transcribe, per audio minute
MINI_IN_PER_TOKEN = 0.15 / 1_000_000   # gpt-4o-mini input
MINI_OUT_PER_TOKEN = 0.60 / 1_000_000  # gpt-4o-mini output

SERVICES = ("transcription", "ai", "phone_check")

# Settings on the Costs page (app_settings keys and defaults).
SETTING_DEFAULTS = {
    "fixed_monthly_costs": 0.0,      # Railway, Postmark, domain... split across active clients
    "openai_monthly_budget": 25.0,   # alert at 80% and 100% of this
    "ipqs_daily_limit": 35.0,        # free plan allowance
    "ipqs_cost_per_lookup": 0.0,     # 0 on the free plan
}

_client: ContextVar[int | None] = ContextVar("usage_client", default=None)


def for_client(fn):
    """Attribute paid calls made inside fn(client_id, ...) to that client."""
    @functools.wraps(fn)
    async def wrapper(client_id, *args, **kwargs):
        token = _client.set(client_id)
        try:
            return await fn(client_id, *args, **kwargs)
        finally:
            _client.reset(token)
    return wrapper


async def record(service: str, units: float, cost: float, client_id: int | None = None) -> None:
    from app.database import add_api_usage
    try:
        cid = client_id if client_id is not None else (_client.get() or 0)
        await add_api_usage(datetime.now(EASTERN).date(), cid, service, units, cost)
    except Exception as e:
        logger.warning(f"[usage] could not record {service}: {e}")


async def chat(response) -> None:
    """Record a gpt-4o-mini chat completion from its reported token usage."""
    u = getattr(response, "usage", None)
    if not u:
        return
    tin, tout = u.prompt_tokens or 0, u.completion_tokens or 0
    await record("ai", tin + tout, tin * MINI_IN_PER_TOKEN + tout * MINI_OUT_PER_TOKEN)


async def transcription(response, duration_seconds: float | None) -> None:
    """Record a transcription. Google's call length is the billed audio length;
    fall back to a duration the API reports, else count the call at $0."""
    seconds = duration_seconds or 0
    u = getattr(response, "usage", None)
    if not seconds and getattr(u, "type", None) == "duration":
        seconds = getattr(u, "seconds", 0) or 0
    minutes = seconds / 60
    await record("transcription", minutes, minutes * TRANSCRIBE_PER_MIN)


async def phone_check() -> None:
    """Record one IPQS lookup (IPQS bills refused attempts too)."""
    from app.database import get_setting
    try:
        cost = float(await get_setting("ipqs_cost_per_lookup") or 0)
    except Exception:
        cost = 0.0
    await record("phone_check", 1, cost)


async def settings() -> dict[str, float]:
    from app.database import get_setting
    out = {}
    for key, default in SETTING_DEFAULTS.items():
        try:
            out[key] = float(await get_setting(key) or default)
        except (TypeError, ValueError):
            out[key] = default
    return out
