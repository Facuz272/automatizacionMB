"""Keep the CRM Pool stocked by itself (`python -m lead_engine auto-replenish [--commit]`, systemd 03:00 ET).

1. Demand from the CRM (`/api/public/health`): the Pool and the daily need (`pool_target` is 2 days of new
   leads for the active setters at their quota). Below the floor (REPLENISH_FLOOR_DAYS, default 2) it refills
   to the target (REPLENISH_TARGET_DAYS, default 3); otherwise nothing runs. Never more than REPLENISH_MAX_LEADS.
2. Territory queue in state.db (`territories`): every kind × area (condos onsite / portfolio per city of the
   tenant, CAB management firms per county, commercial buildings) with last_run_at and yield. Each run splits
   the deficit by REPLENISH_MIX and takes, per kind, the area worked longest ago that is not exhausted, moving
   to the next one when an area gives nothing new. The report warns when few areas are left.
3. Guardrails: a list-price ceiling (REPLENISH_MAX_COST_USD, default 10) that stops examining candidates once
   reached (REPLENISH_FREE_TIER_ONLY=true lowers it to what Google's free monthly usage still covers), the run lock, the CRM resend queue, retries in every client, and a row per run in `replenish_runs`.
   The month's API calls are kept in `api_usage` so the report shows the cost after Google's free monthly usage.
4. Without --commit everything goes to the CRM as a dry run (nothing is written); --plan only prints the plan.
5. Dead phones (☎️) first: another number for CRM leads with a dead line, sent as `new_phone`
   (dead_phones.py; DEAD_PHONES_MAX_COST_USD, default 1; REPLENISH_DEAD_PHONES=false turns it off).
6. SLACK_WEBHOOK_URL: Pool before / after, leads added, % with email, areas used, cost, alerts.
"""

from __future__ import annotations

import json
import math
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from . import costs
from .config import settings
from .state import Ledger

# Highest yield first (live run 2026-11-22, list price per lead added: onsite US$ 0.036, CAB 0.042, portfolio
# 0.091 because 143 of its buildings had no phone in Google). The plan runs kinds in this order, so a budget
# that runs out cuts the costliest source.
DEFAULT_MIX = {"condo_onsite": 0.45, "cab_firm": 0.40, "condo_portfolio": 0.15}
# US$ 0 sources (official phone in the DBPR lodging registry, no Places) run first. They join the default mix
# only with REPLENISH_LODGING=true (LODGING_MIX shares), so nothing imports them before the CRM is ready.
FREE_KINDS = ("multifamily", "hotel")
LODGING_MIX = {"multifamily": 0.35, "hotel": 0.10}
PRIORITY = ("multifamily", "hotel", "condo_onsite", "cab_firm", "condo_portfolio", "commercial", "plaza")
KINDS = {
    # kind: (pipeline source, strategy, vertical)
    "condo_onsite": ("dbpr", "onsite", None),
    "condo_portfolio": ("dbpr", "portfolio", None),
    "cab_firm": ("cab", "portfolio", None),
    "commercial": ("pa", "onsite", "commercial"),
    "plaza": ("pa", "onsite", "plaza"),
    "multifamily": ("lodging", "onsite", "multifamily"),
    "hotel": ("lodging", "onsite", "hotel"),
}
PLACES_SKUS = ("places_text_search", "places_text_search_reviews", "places_details_enterprise", "places_nearby_reviews")
CAB_AREAS = {"Miami-Dade": "23", "Broward": "16"}
COMMERCIAL_AREAS = ["Miami", "Miami Beach", "Doral", "Coral Gables", "Aventura", "Hialeah"]
ALERT_DAYS = 5          # warn when a source has fewer pending candidates than this many days of its quota

SCHEMA = """
CREATE TABLE IF NOT EXISTS territories (
  kind TEXT, area TEXT, last_run_at TEXT, runs INTEGER DEFAULT 0, accepted INTEGER DEFAULT 0,
  exhausted INTEGER DEFAULT 0, rank INTEGER DEFAULT 0, PRIMARY KEY (kind, area)
);
CREATE TABLE IF NOT EXISTS replenish_runs (
  run_at TEXT PRIMARY KEY, committed INTEGER, pool_before INTEGER, pool_after INTEGER, target INTEGER,
  deficit INTEGER, inserted INTEGER, accepted INTEGER, with_email INTEGER, cost_list_usd REAL,
  cost_net_usd REAL, summary TEXT
);
CREATE TABLE IF NOT EXISTS api_usage (month TEXT, key TEXT, count INTEGER, PRIMARY KEY (month, key));
"""


# ── demand (pure) ───────────────────────────────────────────────────────────

def env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def demand(health: dict[str, Any] | None, *, floor_days: float | None = None, target_days: float | None = None,
           max_leads: int | None = None) -> dict[str, Any]:
    """{run, pool, daily, floor, target, deficit, why}. The CRM's pool_target is 2 days of need."""
    from .daily import pool_count

    floor_days = env_float("REPLENISH_FLOOR_DAYS", 2) if floor_days is None else floor_days
    target_days = env_float("REPLENISH_TARGET_DAYS", 3) if target_days is None else target_days
    max_leads = int(env_float("REPLENISH_MAX_LEADS", 400)) if max_leads is None else max_leads
    if not health:
        return {"run": False, "why": "sin lectura del CRM (/api/public/health)", "pool": None, "deficit": 0}
    pool = pool_count(health)
    crm_target = health.get("pool_target")
    if pool is None or not isinstance(crm_target, (int, float)) or crm_target <= 0:
        return {"run": False, "why": "el CRM no informa Pool ni objetivo", "pool": pool, "deficit": 0}
    daily = crm_target / 2
    floor, target = math.ceil(daily * floor_days), math.ceil(daily * target_days)
    out = {"pool": pool, "daily": round(daily, 1), "floor": floor, "target": target}
    if pool >= floor:
        return {**out, "run": False, "deficit": 0,
                "why": f"Pool {pool} ≥ piso de {floor_days:g} días ({floor}); no hace falta cargar"}
    deficit = min(target - pool, max_leads)
    return {**out, "run": deficit > 0, "deficit": deficit,
            "why": f"Pool {pool} < piso {floor}: se completan {deficit} para llegar a {target_days:g} días ({target})"
                   + (f" (tope {max_leads})" if target - pool > max_leads else "")}


def lodging_enabled() -> bool:
    return os.getenv("REPLENISH_LODGING", "").strip().lower() in ("1", "true", "yes")


def free_tier_only() -> bool:
    return os.getenv("REPLENISH_FREE_TIER_ONLY", "").strip().lower() in ("1", "true", "yes")


def mix() -> dict[str, float]:
    """REPLENISH_MIX (or DEFAULT_MIX); with REPLENISH_LODGING=true the US$ 0 lodging kinds are added with their
    LODGING_MIX shares unless the mix already names one of them (then it is used as written)."""
    base = dict(DEFAULT_MIX)
    raw = os.getenv("REPLENISH_MIX")
    if raw:
        try:
            m = {k: float(v) for k, v in json.loads(raw).items() if k in KINDS and float(v) > 0}
            if m:
                base = m
        except (ValueError, AttributeError):
            logger.warning("REPLENISH_MIX inválido; se usa el mix por defecto")
    if lodging_enabled() and not any(k in base for k in FREE_KINDS):
        base = {**LODGING_MIX, **base}
    return base


def ordered(plan: dict[str, int]) -> dict[str, int]:
    """The plan in run order (PRIORITY), whatever order REPLENISH_MIX was written in."""
    return {k: plan[k] for k in sorted(plan, key=lambda k: PRIORITY.index(k) if k in PRIORITY else len(PRIORITY))}


def details_max(kind: str) -> int | None:
    """PLACES_DETAILS_MAX_<KIND> (e.g. PLACES_DETAILS_MAX_CONDO_PORTFOLIO=1): Place Details per lookup for one
    source; None = the global PLACES_DETAILS_MAX."""
    raw = os.getenv(f"PLACES_DETAILS_MAX_{kind.upper()}")
    try:
        return max(1, int(raw)) if raw else None
    except ValueError:
        return None


def split(total: int, shares: dict[str, float]) -> dict[str, int]:
    """Largest-remainder split of `total` by share (sums exactly to total)."""
    weight = sum(shares.values()) or 1
    raw = {k: total * v / weight for k, v in shares.items()}
    q = {k: int(x) for k, x in raw.items()}
    for k in sorted(raw, key=lambda k: -(raw[k] - q[k]))[: total - sum(q.values())]:
        q[k] += 1
    return q


# ── territory queue ─────────────────────────────────────────────────────────

def _conn(ledger: Ledger):
    ledger.conn.executescript(SCHEMA)
    if "rank" not in {r[1] for r in ledger.conn.execute("PRAGMA table_info(territories)")}:
        ledger.conn.execute("ALTER TABLE territories ADD COLUMN rank INTEGER DEFAULT 0")
    return ledger.conn


def areas_for(kind: str) -> list[str]:
    from .config import cities_for

    if kind == "cab_firm":
        return list(CAB_AREAS)
    if kind in ("commercial", "plaza"):
        return list(COMMERCIAL_AREAS)
    if kind in FREE_KINDS:                            # the tenant's service regions (Miami-Dade, South Broward)
        from . import zone
        return list(zone.regions())
    strategy = KINDS[kind][1]
    return list(dict.fromkeys(cities_for(strategy)))


def sync_territories(ledger: Ledger) -> None:
    conn = _conn(ledger)
    for kind in KINDS:
        for rank, area in enumerate(areas_for(kind)):       # the tenant's own priority order
            conn.execute("INSERT INTO territories (kind, area, rank) VALUES (?, ?, ?) ON CONFLICT(kind, area) "
                         "DO UPDATE SET rank = excluded.rank", (kind, area, rank))
    conn.commit()


def next_areas(ledger: Ledger, kind: str) -> list[str]:
    """Areas of a kind not exhausted: never-run ones first in the tenant's order, then worked longest ago.
    Areas the tenant no longer lists (an old city after the service area changed) are never offered."""
    current = set(areas_for(kind))
    rows = _conn(ledger).execute(
        "SELECT area FROM territories WHERE kind = ? AND exhausted = 0 ORDER BY last_run_at IS NOT NULL, "
        "last_run_at, rank, area", (kind,)).fetchall()
    return [r[0] for r in rows if r[0] in current]


def record_area(ledger: Ledger, kind: str, area: str, accepted: int, exhausted: bool) -> None:
    conn = _conn(ledger)
    conn.execute("UPDATE territories SET last_run_at = ?, runs = runs + 1, accepted = accepted + ?, "
                 "exhausted = ? WHERE kind = ? AND area = ?",
                 (datetime.now(timezone.utc).isoformat(), accepted, int(exhausted), kind, area))
    conn.commit()


def remaining_inventory(ledger: Ledger, kind: str) -> int | None:
    """Candidates of a source not yet worked and not already in the CRM (local registries only, no network);
    None for sources without a local list (cadastre seeds)."""
    from . import crm_names
    from .collectors import cab_seed, dbpr_seed, lodging_seed

    source, strategy, vertical = KINDS[kind]
    if source not in ("cab", "dbpr", "lodging"):
        return None
    try:
        if source == "lodging":
            leads = (lodging_seed.to_lead(g, vertical) for g in lodging_seed.candidates(vertical, region_names=[]))
        elif source == "cab":
            leads = (cab_seed.to_lead(f) for f in cab_seed.candidates())
        else:
            leads = dbpr_seed.collect(strategy, 10 ** 6)
        return sum(1 for l in leads if not ledger.should_skip(l) and not crm_names.known(l))
    except Exception as exc:                          # noqa: BLE001 — a missing registry is not an alert
        logger.warning("inventario de {} no disponible: {}", kind, exc)
        return None


def inventory_alerts(ledger: Ledger, plan: dict[str, int], daily: float | None = None,
                     inventory: dict[str, int | None] | None = None) -> list[str]:
    """Warn only when a source is really running out: no area left to work, or fewer pending candidates than
    ALERT_DAYS of its daily share (CAB has just 2 areas by design; that alone is no alert)."""
    alerts = []
    shares = mix()
    weight = sum(shares.values()) or 1
    for kind in plan:
        if not next_areas(ledger, kind):
            alerts.append(f"{kind}: todas las zonas agotadas (sumar ciudades / bajar min_units)")
            continue
        left = (inventory or {}).get(kind) if inventory and kind in inventory else remaining_inventory(ledger, kind)
        need = (daily or 0) * shares.get(kind, 0) / weight * ALERT_DAYS
        if left is not None and need and left < need:
            alerts.append(f"{kind}: quedan {left} candidatos sin trabajar (< {ALERT_DAYS} días de su cupo, "
                          f"~{round(need)})")
    return alerts


# ── free monthly usage guard ────────────────────────────────────────────────

def places_sku() -> str:
    """The Places SKU this configuration bills (the one whose free monthly usage matters)."""
    if settings.places_mode == "details":
        return "places_details_enterprise"
    return "places_text_search_reviews" if settings.places_reviews else "places_text_search"


def free_tier_caps(ledger: Ledger) -> dict[str, int]:
    """Hard call ceilings for REPLENISH_FREE_TIER_ONLY: the SKU this configuration bills may use only what its free
    monthly usage still covers; every other Places SKU (Place Details, Nearby, reviews…) gets 0 calls."""
    used = usage_this_month(ledger)
    sku = places_sku()
    caps = {k: 0 for k in PLACES_SKUS}
    caps[sku] = max(0, costs.FREE_MONTHLY.get(sku, 0) - used.get(sku, 0))
    return caps


def free_tier_budget(ledger: Ledger, claude_allowance: float | None = None) -> dict[str, Any]:
    """With REPLENISH_FREE_TIER_ONLY=true the run's ceiling is what the SKU's free monthly usage still covers
    (calls left × list price) plus a small Claude allowance, so no Places call is billed."""
    sku = places_sku()
    used = usage_this_month(ledger).get(sku, 0)
    left = max(0, costs.FREE_MONTHLY.get(sku, 0) - used)
    allowance = env_float("REPLENISH_CLAUDE_ALLOWANCE_USD", 0.5) if claude_allowance is None else claude_allowance
    return {"sku": sku, "used": used, "free_left": left,
            "budget_usd": round(left * costs.tracker.price(sku) + allowance, 4)}


# ── monthly API usage (free tier) ───────────────────────────────────────────

def month_key(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m")


def usage_this_month(ledger: Ledger, month: str | None = None) -> dict[str, int]:
    rows = _conn(ledger).execute("SELECT key, count FROM api_usage WHERE month = ?", (month or month_key(),)).fetchall()
    return dict(rows)


def add_usage(ledger: Ledger, counts: dict[str, int], month: str | None = None) -> None:
    conn = _conn(ledger)
    for k, n in counts.items():
        conn.execute("INSERT INTO api_usage VALUES (?,?,?) ON CONFLICT(month, key) DO UPDATE SET "
                     "count = api_usage.count + excluded.count", (month or month_key(), k, int(n)))
    conn.commit()


# ── one slice ───────────────────────────────────────────────────────────────

@contextmanager
def _area(kind: str, area: str):
    """Restrict the seed of one slice to one area (tenant city list / CAB county / cadastre city)."""
    before_cities, before_vertical = settings.target_cities, settings.seed_vertical
    before_details = settings.places_details_max
    before_cab = os.environ.get("CAB_COUNTIES")
    before_regions = os.environ.get("LODGING_REGIONS")
    source, strategy, vertical = KINDS[kind]
    try:
        if details_max(kind):
            object.__setattr__(settings, "places_details_max", details_max(kind))
        if kind == "cab_firm":
            os.environ["CAB_COUNTIES"] = CAB_AREAS[area]
        elif source == "lodging":
            os.environ["LODGING_REGIONS"] = area
        else:
            object.__setattr__(settings, "target_cities", {**(before_cities or {}), strategy: [area]})
        if vertical:
            object.__setattr__(settings, "seed_vertical", vertical)
        yield
    finally:
        object.__setattr__(settings, "target_cities", before_cities)
        object.__setattr__(settings, "seed_vertical", before_vertical)
        object.__setattr__(settings, "places_details_max", before_details)
        for name, value in (("CAB_COUNTIES", before_cab), ("LODGING_REGIONS", before_regions)):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _batch_stats(out) -> dict[str, Any]:
    qr = json.loads((out / "quality_report.json").read_text(encoding="utf-8"))
    leads = [json.loads(l) for l in (out / "leads.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    crm = qr.get("crm") or {}
    by_api = ((qr.get("cost_estimate_usd") or {}).get("by_api") or {})
    return {"batch": out.name, "accepted": len(leads),
            "with_email": sum(1 for l in leads if l.get("email") and l.get("email_status") in ("mx", "a_only")),
            "inserted": crm.get("inserted") or 0, "would_insert": crm.get("would_insert") or 0,
            "crm_error": crm.get("error"), "counts": {k: v.get("count", 0) for k, v in by_api.items()},
            "stopped_by_cap": bool(qr.get("stopped_by_places_cap")),
            "cost_usd": (qr.get("cost_estimate_usd") or {}).get("total_usd") or 0.0}


def run_slice(kind: str, area: str, n: int, *, commit: bool, budget_left: float, use_ai: bool = True) -> dict:
    from . import pipeline

    source, strategy, _ = KINDS[kind]
    costs.tracker.budget_usd = max(0.0, budget_left)
    with _area(kind, area):
        out = pipeline.run(strategy=strategy, limit=n, sources=[source], use_ai=use_ai, send=True, commit=commit,
                           remember=commit, make_pdfs=False)
    return {"kind": kind, "area": area, "quota": n, **_batch_stats(out)}


# ── the run ─────────────────────────────────────────────────────────────────

def summary_text(s: dict[str, Any]) -> str:
    if s.get("skipped"):
        return f"*Lead Engine · auto-replenish*: {s['why']}."
    mode = "cargados al Pool" if s["committed"] else "listos (dry run, sin escribir)"
    pct = f"{round(100 * s['with_email'] / s['accepted'])}%" if s["accepted"] else "—"
    dp = s.get("dead_phones") or {}
    lines = [f"*Lead Engine · auto-replenish* · {s['why']}",
             f"Pool: {s['pool_before']} → {s.get('pool_after', '?')} (objetivo {s['target']}) · "
             f"{s['inserted'] if s['committed'] else s['accepted']} leads {mode} · con email {pct}",
             "Zonas: " + ", ".join(f"{x['kind']}/{x['area']} {x['accepted']}" for x in s["slices"]),
             f"Costo: US$ {s['cost_list_usd']:.2f} lista · US$ {s['cost_net_usd']:.2f} después del cupo gratis"]
    if dp.get("dead_leads"):
        lines.insert(2, f"☎️ Teléfonos muertos: {dp['dead_leads']} · número nuevo para {dp['crm']['written'] if s['committed'] else dp['with_candidate']}"
                        + (f" · rechazados por el CRM {dp['crm']['refused']}" if dp['crm'].get('refused') else ""))
    if s.get("alerts"):
        lines.append("⚠️ " + " · ".join(s["alerts"]))
    return "\n".join(lines)


def run(*, commit: bool = False, plan_only: bool = False, use_ai: bool = True, slack: bool = True,
        max_cost: float | None = None) -> dict[str, Any]:
    from . import daily, pipeline, runlock

    with runlock.hold("auto-replenish"):
        ledger = Ledger()
        sync_territories(ledger)
        started = datetime.now(timezone.utc)
        # The CRM resend queue and the outcomes feedback go first, exactly as in `daily`.
        if not plan_only and settings.crm_webhook_secret:
            resent = pipeline.resend_pending()
            if resent["still_pending"]:
                s = {"skipped": True, "why": f"el CRM sigue sin confirmar {len(resent['still_pending'])} lote(s); "
                                            "no se arma uno nuevo"}
                if slack:
                    daily.post_slack(summary_text(s))
                return s
            from . import feedback
            feedback.sync(ledger)
        health = daily.fetch_health()
        d = demand(health)
        shares = mix()
        plan = ordered({k: q for k, q in split(d.get("deficit") or 0, shares).items() if q > 0})
        budget = env_float("REPLENISH_MAX_COST_USD", 10.0) if max_cost is None else max_cost
        free = free_tier_budget(ledger)
        caps = free_tier_caps(ledger) if free_tier_only() else {}
        if free_tier_only():
            budget = min(budget, free["budget_usd"])
        if plan_only or not d["run"]:
            s = {"skipped": not d["run"], "plan_only": plan_only, "why": d["why"], "demand": d, "plan": plan,
                 "areas": {k: next_areas(ledger, k)[:3] for k in plan or shares},
                 "places": {"mode": settings.places_mode, "reviews": settings.places_reviews,
                            "nearby": settings.competitor_nearby, "details_max": settings.places_details_max,
                            "details_max_by_kind": {k: details_max(k) for k in plan if details_max(k)}},
                 "free_tier": free, "budget_usd": budget, "places_call_caps": caps}
            if plan_only:
                s["inventory"] = {k: remaining_inventory(ledger, k) for k in plan}
            if slack and not plan_only:
                daily.post_slack(summary_text(s))
            return s

        spent, slices, alerts = 0.0, [], []
        month_used = usage_this_month(ledger)
        costs.tracker.set_caps(caps)                  # hard call ceilings for the whole job (free tier only)
        counts_total: dict[str, int] = {}
        dead = None
        if os.getenv("REPLENISH_DEAD_PHONES", "true").strip().lower() not in ("0", "false", "no"):
            from . import dead_phones
            try:
                dead = dead_phones.run(commit=commit, limit=int(env_float("DEAD_PHONES_LIMIT", 50)),
                                       max_cost=min(env_float("DEAD_PHONES_MAX_COST_USD", 1.0), budget))
                spent += dead["costs"]["total_usd"]
                for k, v in (dead["costs"].get("by_api") or {}).items():
                    counts_total[k] = counts_total.get(k, 0) + v["count"]
            except Exception as exc:                        # noqa: BLE001 — never blocks the refill
                logger.exception("teléfonos muertos: {}", exc)
                alerts.append(f"teléfonos muertos falló: {exc.__class__.__name__}")
        shortfall = 0
        from .collectors import google_places
        for kind, quota in plan.items():
            left = quota
            paid = KINDS[kind][0] in ("dbpr", "pa", "cab")
            for area in next_areas(ledger, kind):
                if left <= 0 or spent >= budget:
                    break
                if paid and settings.google_places_api_key and not google_places.lookup_allowed():
                    alerts.append(f"{kind}: cupo gratis de Places agotado; {area} queda para la próxima pasada")
                    break
                try:
                    r = run_slice(kind, area, left, commit=commit, budget_left=budget - spent, use_ai=use_ai)
                except Exception as exc:                    # noqa: BLE001 — one slice never stops the run
                    logger.exception("auto-replenish {} / {}: {}", kind, area, exc)
                    alerts.append(f"{kind}/{area} falló: {exc.__class__.__name__}")
                    continue
                spent += r["cost_usd"]
                for k, v in r["counts"].items():
                    counts_total[k] = counts_total.get(k, 0) + v
                got = r["inserted"] if commit else r["accepted"]
                # An area is exhausted only when it really gave nothing, not when the call ceiling stopped it.
                record_area(ledger, kind, area, r["accepted"],
                            exhausted=r["accepted"] == 0 and not r.get("stopped_by_cap"))
                slices.append(r)
                left -= got
                if r.get("crm_error"):
                    alerts.append(f"CRM: {r['crm_error']}")
            if left > 0:
                alerts.append(f"{kind}: faltaron {left} (zonas agotadas o tope de costo)")
                shortfall += left
        # What a paid source could not fill (free tier used up, budget, areas exhausted) goes to the US$ 0 sources.
        for kind in (k for k in FREE_KINDS if k in plan and shortfall > 0):
            for area in next_areas(ledger, kind):
                if shortfall <= 0:
                    break
                try:
                    r = run_slice(kind, area, shortfall, commit=commit, budget_left=max(0.0, budget - spent),
                                  use_ai=use_ai)
                except Exception as exc:                    # noqa: BLE001
                    logger.exception("auto-replenish {} / {}: {}", kind, area, exc)
                    continue
                spent += r["cost_usd"]
                for k, v in r["counts"].items():
                    counts_total[k] = counts_total.get(k, 0) + v
                record_area(ledger, kind, area, r["accepted"], exhausted=r["accepted"] == 0)
                slices.append({**r, "spill": True})
                shortfall -= r["inserted"] if commit else r["accepted"]
        costs.tracker.budget_usd = None
        costs.tracker.set_caps(None)
        if spent >= budget:
            alerts.append(f"se alcanzó el tope de costo US$ {budget:g}")
        alerts += inventory_alerts(ledger, plan, d.get("daily"))
        net = costs.net_of_free_tier(counts_total, month_used)
        add_usage(ledger, counts_total)
        after = daily.pool_count(daily.fetch_health() or {}) if commit else None
        s = {"skipped": False, "committed": commit, "why": d["why"], "pool_before": d["pool"], "pool_after": after,
             "target": d["target"], "deficit": d["deficit"], "slices": slices,
             "accepted": sum(x["accepted"] for x in slices), "inserted": sum(x["inserted"] for x in slices),
             "with_email": sum(x["with_email"] for x in slices), "cost_list_usd": round(spent, 4),
             "cost_net_usd": net, "alerts": alerts, "dead_phones": dead}
        _conn(ledger).execute("INSERT OR REPLACE INTO replenish_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                              (started.isoformat(), int(commit), s["pool_before"], after, s["target"], s["deficit"],
                               s["inserted"], s["accepted"], s["with_email"], s["cost_list_usd"], net,
                               json.dumps({k: v for k, v in s.items() if k != "slices"}, ensure_ascii=False)))
        ledger.conn.commit()
        if slack:
            s["slack_sent"] = daily.post_slack(summary_text(s))
        return s
