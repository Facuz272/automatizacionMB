"""Google Places budget: monthly usage in Google's billing month and hard call ceilings for every command.

* Google Maps Platform counts the free monthly usage per calendar month in Pacific Time, so the month key here
  is America/Los_Angeles: between 19:00 ET on the last day (00:00 UTC) and 03:00 ET on the 1st (00:00 PT) the
  engine still sees the old month, exactly like Google's invoice.
* `api_usage` in state.db keeps the month's calls per key (written by auto-replenish and by `run_guarded`).
* Ceilings (costs.tracker caps, checked before each request is sent):
    - nothing will be imported (dry run, --plan, REPLENISH_COMMIT=false): every Places SKU, IDs Only included,
      gets 0 calls — a rehearsal never burns the free calls of the month (PLACES_IN_DRY_RUN=true overrides);
    - REPLENISH_FREE_TIER_ONLY=true: the SKU this configuration bills may use only its free calls left this
      month, every other Places SKU gets 0;
    - otherwise no ceiling (paid usage, only with an explicit budget decision).
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from loguru import logger

from . import costs
from .config import settings

BILLING_TZ = ZoneInfo("America/Los_Angeles")
PLACES_SKUS = ("places_text_search", "places_text_search_reviews", "places_details_enterprise", "places_nearby_reviews")
ALL_PLACES_KEYS = PLACES_SKUS + ("places_text_search_ids",)
# CLI commands that can reach Google Places (auto-replenish applies the same rules itself).
GUARDED_COMMANDS = ("run", "enrich-phones", "daily", "backfill-crm")

SCHEMA = "CREATE TABLE IF NOT EXISTS api_usage (month TEXT, key TEXT, count INTEGER, PRIMARY KEY (month, key));"


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes")


def free_tier_only() -> bool:
    return _flag("REPLENISH_FREE_TIER_ONLY")


def month_key(now: datetime | None = None) -> str:
    """Google's billing month (Pacific Time) for `now` (aware datetimes in any zone; naive = UTC)."""
    from datetime import timezone

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(BILLING_TZ).strftime("%Y-%m")


def _conn(ledger):
    ledger.conn.executescript(SCHEMA)
    return ledger.conn


def usage_this_month(ledger, month: str | None = None) -> dict[str, int]:
    rows = _conn(ledger).execute("SELECT key, count FROM api_usage WHERE month = ?", (month or month_key(),)).fetchall()
    return dict(rows)


def add_usage(ledger, counts: dict[str, int], month: str | None = None) -> None:
    conn = _conn(ledger)
    for k, n in counts.items():
        if not n:
            continue
        conn.execute("INSERT INTO api_usage VALUES (?,?,?) ON CONFLICT(month, key) DO UPDATE SET "
                     "count = api_usage.count + excluded.count", (month or month_key(), k, int(n)))
    conn.commit()


def places_sku() -> str:
    """The Places SKU this configuration bills (the one whose free monthly usage matters)."""
    if settings.places_mode == "details":
        return "places_details_enterprise"
    return "places_text_search_reviews" if settings.places_reviews else "places_text_search"


def free_tier_caps(ledger, now: datetime | None = None) -> dict[str, int]:
    """The billed SKU may use only its free calls left this billing month; every other Places SKU gets 0."""
    used = usage_this_month(ledger, month_key(now))
    sku = places_sku()
    caps = {k: 0 for k in PLACES_SKUS}
    caps[sku] = max(0, costs.FREE_MONTHLY.get(sku, 0) - used.get(sku, 0))
    return caps


def dry_run_caps() -> dict[str, int]:
    return {k: 0 for k in ALL_PLACES_KEYS}


def caps_for(ledger, *, commit: bool) -> dict[str, int]:
    """The ceilings for a job that will (commit) or will not import into the CRM."""
    if not commit and not _flag("PLACES_IN_DRY_RUN"):
        return dry_run_caps()
    if free_tier_only():
        return free_tier_caps(ledger)
    return {}


def run_guarded(fn: Callable[[], Any], *, commit: bool, label: str = "", ledger=None) -> Any:
    """Run one CLI command under the ceilings, then add its API calls to the month's usage."""
    from .state import Ledger

    ledger = ledger or Ledger()
    caps = caps_for(ledger, commit=commit)
    if caps:
        logger.info("Topes de Places para {}: {}", label or "la corrida", caps)
    costs.tracker.set_caps(caps)
    try:
        return fn()
    finally:
        placed = {k: v for k, v in costs.tracker.placed.items() if v}
        costs.tracker.set_caps(None)
        if placed:
            add_usage(ledger, placed)
