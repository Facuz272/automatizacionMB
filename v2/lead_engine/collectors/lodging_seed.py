"""Seed: whole-property lodging operators from the DBPR lodging registry (local, US$ 0 — the phone is official).

`python -m lead_engine run --seed lodging` with SEED_VERTICAL=multifamily | hotel (auto-replenish kinds
`multifamily` / `hotel`). Never calls Google Places: the registry's own phone is the lead's phone.

  multifamily  rank NAPT (non-transient apartments), LODGING_MULTIFAMILY_MIN_UNITS+ units (default 25; 10 for the
               reserve), only inside the tenant's strict service ZIPs.
  hotel        ranks LODGING_HOTEL_RANKS (default HOTL), LODGING_HOTEL_MIN_ROOMS–LODGING_HOTEL_MAX_ROOMS rooms
               (default 20–150), service ZIPs minus the tenant's `vertical_exclude_zips.hotel` (coast).

One lead per phone: an owner or management firm with several buildings answers one line, so the largest
property carries the phone and the Ficha says how many buildings (and units) share it — the angle for one
recurring contract across the portfolio. Local area codes (305/786/954/754) come first, multi-building first
within them; the registry has no email, so the Ficha says "Teléfono + SMS". LODGING_REGIONS (comma-separated tenant region names, e.g.
"Miami-Dade") narrows the seed to some regions; auto-replenish sets it per territory.
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Iterator

from .. import zone
from ..dbpr import _title_case, connect
from ..models import Lead
from ..normalize import phone_key

KINDS = ("multifamily", "hotel")
HOTEL_COASTAL_NOTE = "tierra adentro"
# Miami-Dade / Broward area codes: a local line usually reaches the property or its local manager; other area
# codes are owners' or chains' head offices, called after the local ones.
LOCAL_AREA_CODES = ("305", "786", "954", "754")
CHANNEL_NOTE = "estrategia: Teléfono + SMS (sin email en padrón)"


def is_local(phone: str | None) -> bool:
    """+1305… / 305… → True for the South Florida area codes."""
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())[-10:]
    return digits[:3] in LOCAL_AREA_CODES


def rank_key(g: dict[str, Any]) -> tuple:
    """Local phones first; within each, more buildings first, then more units (stable on the licence)."""
    return (not is_local(g["phone"]), -len(g["properties"]), -g["units"], g["main"]["license_number"])


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def rules(kind: str) -> dict[str, Any]:
    """Ranks and unit range for a kind (env-tunable)."""
    if kind == "multifamily":
        return {"ranks": ("NAPT",), "min": _int_env("LODGING_MULTIFAMILY_MIN_UNITS", 25), "max": None}
    if kind == "hotel":
        ranks = tuple(r.strip().upper() for r in os.getenv("LODGING_HOTEL_RANKS", "HOTL").split(",") if r.strip())
        return {"ranks": ranks or ("HOTL",), "min": _int_env("LODGING_HOTEL_MIN_ROOMS", 20),
                "max": _int_env("LODGING_HOTEL_MAX_ROOMS", 150)}
    raise ValueError(f"tipo de alojamiento desconocido: {kind}")


def regions() -> list[str] | None:
    raw = os.getenv("LODGING_REGIONS")
    return [r.strip() for r in raw.split(",") if r.strip()] if raw else None


def _in_regions(zip5: str, names: list[str] | None) -> bool:
    if not names:
        return True
    region = zone.region_of(zip5)
    return bool(region) and region.upper() in {n.upper() for n in names}


def eligible(row: Any, kind: str, names: list[str] | None = None) -> bool:
    """Active operator licence of the kind, in size range, with a phone, in the service area of that vertical."""
    r = rules(kind)
    units = row["units"] or 0
    z = (row["zip"] or "")[:5]
    return (row["status"] == "20" and row["rank"] in r["ranks"] and units >= r["min"]
            and (r["max"] is None or units <= r["max"]) and bool(phone_key(row["phone"] or ""))
            and zone.restricted() and zone.allowed(z, kind) and _in_regions(z, names))


def candidates(kind: str, conn: sqlite3.Connection | None = None,
               region_names: list[str] | None = None) -> list[dict[str, Any]]:
    """One group per phone: {"phone", "main" (largest property row), "properties" [rows], "units"}; groups with
    more buildings / units first. Without a strict service area (tenant `service_zips`) nothing is seeded."""
    conn = conn or connect()
    names = region_names if region_names is not None else regions()
    try:
        rows = conn.execute("SELECT * FROM dbpr_lodging WHERE status = '20'").fetchall()
    except sqlite3.Error:
        return []
    groups: dict[str, dict[str, Any]] = {}
    seen_addr: set[str] = set()
    for row in sorted(rows, key=lambda r: (-(r["units"] or 0), r["license_number"])):
        if not eligible(row, kind, names):
            continue
        akey = row["address_key"] or row["license_number"]
        if akey in seen_addr:                      # two licences at one address: one property
            continue
        seen_addr.add(akey)
        k = phone_key(row["phone"])
        g = groups.setdefault(k, {"phone": row["phone"], "main": row, "properties": [], "units": 0})
        g["properties"].append(row)
        g["units"] += row["units"] or 0
    return sorted(groups.values(), key=rank_key)


def _address(row: Any) -> str:
    street = _title_case((row["address"] or "").split(",")[0])
    city = _title_case(row["city"] or "")
    return f"{street}, {city}, FL {(row['zip'] or '')[:5]}"


def _name(row: Any) -> str:
    return _title_case(row["business_name"] or row["licensee"] or "")


def hook(kind: str, g: dict[str, Any]) -> str:
    """Recurring-maintenance opener for the setter (Spanish, like every hook)."""
    main, n = g["main"], len(g["properties"])
    units = main["units"] or 0
    multi = (f" El mismo teléfono atiende {n} edificios ({g['units']} unidades): proponer un contrato único "
             f"multi-edificio." if n > 1 else "")
    if kind == "multifamily":
        return (f"Edificio de alquiler de {units} unidades: pedir por el/la Property o Community Manager y ofrecer "
                f"un plan de mantenimiento exterior recurrente (mensual o bimensual) de veredas, accesos, garaje y "
                f"pool deck, con precio fijo por visita.{multi}")
    return (f"Hotel de {units} habitaciones {HOTEL_COASTAL_NOTE}: pedir por el/la General Manager o el Chief Engineer "
            f"y ofrecer mantenimiento recurrente quincenal o mensual de porte-cochère, entrada, pool deck y pasillos "
            f"exteriores, sin molestar a los huéspedes.{multi}")


def ficha_facts(kind: str, g: dict[str, Any]) -> list[str]:
    main, n = g["main"], len(g["properties"])
    facts = []
    if kind == "hotel":
        facts.append(f"{main['units']} habitaciones")
    else:
        facts.append(f"{main['units']} unidades de alquiler")
    facts.append(f"licencia DBPR {main['rank']} {main['license_number']}")
    if main["licensee"] and _title_case(main["licensee"]) != _name(main):
        facts.append(f"titular {_title_case(main['licensee'])}")
    if n > 1:
        others = ", ".join(_name(r) for r in g["properties"][1:3])
        facts.append(f"mismo teléfono: {n} edificios, {g['units']} unidades (incl. {others})")
    facts.append("foco: mantenimiento recurrente " + ("quincenal/mensual" if kind == "hotel" else "mensual/bimensual"))
    if not is_local(main["phone"]):
        facts.append("teléfono de oficina central fuera del área (pedir el contacto local)")
    facts.append(CHANNEL_NOTE)
    return facts


def to_lead(g: dict[str, Any], kind: str, strategy: str = "onsite") -> Lead:
    main = g["main"]
    region = zone.region_of((main["zip"] or "")[:5])
    lead = Lead(source="lodging", source_id=f"lodging:{main['license_number']}",
                strategy_kind=strategy,  # type: ignore[arg-type]
                company_name=_name(main), address=_address(main), phone=main["phone"],
                properties_count=len(g["properties"]) if len(g["properties"]) > 1 else None,
                sales_strategy=hook(kind, g),
                evidence={"seed": "dbpr_lodging", "crm_vertical": kind, "lead_kind": "building",
                          "lodging_licence": main["license_number"], "region": region,
                          "ficha_facts": ficha_facts(kind, g),
                          "portfolio_properties": [{"license": r["license_number"], "name": _name(r),
                                                    "address": _address(r), "units": r["units"]}
                                                   for r in g["properties"]]})
    lead.phones.append({"number": main["phone"], "label": "front_desk" if kind == "hotel" else "management",
                        "source": "dbpr_lodging", "context": f"{main['rank']} {_name(main)}"})
    if main["mailing_name"]:
        lead.evidence["mailing_name"] = _title_case(main["mailing_name"])
    return lead


def collect(kind: str, max_candidates: int, conn: sqlite3.Connection | None = None,
            strategy: str = "onsite") -> Iterator[Lead]:
    if kind not in KINDS:
        raise ValueError(f"SEED_VERTICAL debe ser multifamily u hotel para --seed lodging (es {kind!r})")
    for g in candidates(kind, conn)[: max(0, max_candidates * 3)]:     # spare rows: buildings seen earlier skip
        yield to_lead(g, kind, strategy)
