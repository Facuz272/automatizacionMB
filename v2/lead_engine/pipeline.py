"""Orchestrates one run:

  1. collect     Google Places / OSM / seed CSV candidates for a strategy
  2. gate        phone E.164 + street address (a website crawl may fill either first)
  3. precheck    dry-run against the CRM: drop phones it already has (before paying enrichment)
  4. enrich      per lead, in this order:
                   site crawl (+Playwright for SPAs, hydrated JSON) → labelled phones, people, emails
                   DBPR registry (association, units, care-of management/officer)
                   external search API when the site/registry leave gaps
                   Apollo → OSM building profile → pain detector → email MX
                   → Claude (evidence-guarded) → rules → lead_score
  5. rank        sort by lead_score (CRM appends in order → 6 AM distribution gives the best first)
  6. output      out/<batch_id>/{leads.jsonl, crm_payload.json, rejected.jsonl, quality_report.json}
  7. send        optional: POST to the CRM (dry_run unless --commit)

Stops as soon as `limit` leads are fully enriched, so `--limit 20` bounds spend.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator
from zoneinfo import ZoneInfo

from loguru import logger

from . import (ai_enrich, apollo, appraiser, cam, competitor_intel, costs, crm_importer, dbpr, email_verify, geo,
               geocode, lodging, mgmt_domains, municipal_signals, npi, portfolio_consolidation, quality, render,
               scoring, search, valuation,
               verticals)
from .roles import pick_primary
from .collectors import dbpr_seed, google_places, osm, seed_csv
from .config import settings
from .models import Lead
from .normalize import address_problem, clean_email, phone_key, rank_email
from .qualify import contactability_problem, detect_pain, has_pain, rule_qualify
from .state import Ledger
from .web_extract import LABEL_PRIORITY, SiteFacts, better_label, crawl


def new_batch_id(strategy: str) -> str:
    now = datetime.now(ZoneInfo("America/New_York")).strftime("%Y%m%d-%H%M")
    return f"le2-{now}-{strategy}-{secrets.token_hex(2)}"


def _candidates(strategy: str, sources: list[str], max_candidates: int, seed: str | None) -> Iterator[Lead]:
    for src in sources:
        if src == "places" and settings.google_places_api_key:
            yield from google_places.collect(strategy, max_candidates)
        elif src == "places":
            logger.warning("Fuente 'places' omitida: falta GOOGLE_PLACES_API_KEY")
        elif src == "osm":
            yield from osm.collect(strategy, max_candidates)
        elif src == "dbpr":
            yield from dbpr_seed.collect(strategy, max_candidates)
        elif src == "npi":
            from .config import cities_for
            yield from npi.collect(strategy, max_candidates, cities_for(strategy))
        elif src == "pa":
            from .collectors import appraiser_seed
            yield from appraiser_seed.collect(strategy, max_candidates, vertical=settings.seed_vertical)
        elif src == "cab":
            from .collectors import cab_seed
            yield from cab_seed.collect(strategy, max_candidates)
        elif src == "lodging":                        # DBPR lodging operators: official phone, no Places
            from .collectors import lodging_seed
            yield from lodging_seed.collect(settings.seed_vertical, max_candidates, strategy=strategy)
        elif src == "needs_phone":
            from .collectors import needs_phone
            yield from needs_phone.collect(seed, strategy, max_candidates)
        elif src == "csv":
            if not seed:
                raise SystemExit("--source csv requiere --seed archivo.csv")
            yield from seed_csv.collect(seed, strategy, max_candidates)


# ── phones ──────────────────────────────────────────────────────────────────

def merge_phones(lead: Lead, facts: SiteFacts) -> None:
    for p in facts.phones:
        if p["label"] == "fax":
            continue
        existing = next((x for x in lead.phones if x["number"] == p["number"]), None)
        if existing is None:
            lead.phones.append(dict(p))
        elif better_label(existing["label"], p["label"]):
            existing.update(label=p["label"], context=p.get("context", ""), source=p["source"])


def choose_primary_phone(lead: Lead) -> None:
    """Management office / property manager line beats Google's main number; front desk/leasing never win.
    A firm line chosen because the CRM said the building is run externally stays primary."""
    if lead.evidence.get("phone_feedback") == "external_management" and lead.phone:
        return
    usable = [p for p in lead.phones if p["label"] != "fax"]
    if not usable:
        return
    best = sorted(usable, key=lambda p: LABEL_PRIORITY.get(p["label"], 9))[0]
    current = next((p for p in usable if p["number"] == lead.phone), None)
    if current is None or LABEL_PRIORITY.get(best["label"], 9) < LABEL_PRIORITY.get(current["label"], 9):
        if lead.phone and lead.phone != best["number"]:
            lead.evidence["phone_replaced"] = {"from": lead.phone, "to": best["number"], "label": best["label"]}
        lead.phone = best["number"]


# ── CRM feedback: phones proven wrong for this building, firm preferred ────

def drop_bad_phones(lead: Lead, bad: set[str]) -> list[str]:
    """Remove every number the CRM proved wrong / dead for this building; re-pick the primary among the rest."""
    if not bad:
        return []
    removed = [p["number"] for p in lead.phones if phone_key(p["number"]) in bad]
    lead.phones = [p for p in lead.phones if phone_key(p["number"]) not in bad]
    if lead.phone and phone_key(lead.phone) in bad:
        removed.append(lead.phone)
        lead.phone = None
        if lead.evidence.get("phone_from"):
            lead.evidence["phone_from_discarded"] = lead.evidence.pop("phone_from")
    if removed:
        lead.evidence["bad_phones_excluded"] = sorted(set(removed) | set(lead.evidence.get("bad_phones_excluded") or []))
    lead.evidence["bad_phone_keys"] = sorted(bad)
    if not lead.phone:
        choose_primary_phone(lead)
    return removed


def apply_prefer_firm(lead: Lead, bad: set[str]) -> bool:
    """The CRM reported 'external management': dial the firm's published office line first (the building's own
    line stays as a backup in the Ficha). Uses the firm named by DBPR / the site; no firm line → unchanged."""
    from . import phone_resolver

    rec = lead.public_records.get("dbpr") or {}
    company = lead.management_company or rec.get("management_company")
    fp = phone_resolver.firm_phone(company) if company else None
    lead.evidence["prefer_firm"] = True
    if not fp or phone_key(fp["number"]) in bad or phone_key(fp["number"]) == phone_key(lead.phone or ""):
        lead.evidence["prefer_firm_unresolved"] = company or "administradora desconocida"
        return False
    if not any(phone_key(p["number"]) == phone_key(fp["number"]) for p in lead.phones):
        lead.phones.append({"number": fp["number"], "label": "firm_central", "source": fp["source"],
                            "context": f"{fp['firm']} · administración externa (CRM)"})
    if lead.phone:
        lead.evidence["phone_replaced"] = {"from": lead.phone, "to": fp["number"], "label": "firm_central"}
    lead.phone = fp["number"]
    lead.management_company = lead.management_company or company
    lead.management_type = "third_party"
    lead.evidence["phone_from"] = "firm_central"
    lead.evidence["phone_feedback"] = "external_management"
    return True


def _fill_from_site(lead: Lead, facts: SiteFacts) -> None:
    merge_phones(lead, facts)
    if not lead.phone and facts.best_phone():
        lead.phone = facts.best_phone()["number"]
        lead.evidence["phone_from"] = "website"
    if address_problem(lead.address, settings.target_state) and facts.addresses:
        for a in facts.addresses:
            if not address_problem(a, settings.target_state):
                lead.evidence["address_from"] = "website_jsonld"
                lead.address = a
                break
    lead.web_text = facts.text


# ── DBPR seed: find the contact channel for a known building ───────────────

def resolve_seed(lead: Lead, use_search: bool) -> None:
    """Phone / website / coordinates / reviews for a DBPR seed lead.

    Places by name + address (when the key exists) → OpenStreetMap address tags → web search
    for the official site. The website crawl in the gate then fills a missing phone.
    """
    if settings.google_places_api_key:
        found = google_places.find_place(lead.company_name, lead.address or "", lead.strategy_kind,
                                         vertical=lead.vertical)
        if found:
            for attr in ("phone", "website_url", "domain", "maps_url", "google_rating", "total_reviews", "place_types",
                         "reviews", "lat", "lng", "phones"):
                if getattr(found, attr) and not getattr(lead, attr):
                    setattr(lead, attr, getattr(found, attr))
            lead.evidence["places_match"] = found.evidence.get("places_match")
            if lead.source == "pa" and found.company_name:      # cadastre has the owner, Places has the business name
                lead.evidence["owner_as_name"] = lead.company_name
                lead.company_name = found.company_name
            lead.evidence["place_id"] = found.source_id
            lead.evidence["phone_raw"] = found.evidence.get("phone_raw")
    if lead.lat is None or not lead.phone:
        hit = osm.lookup_address(lead.address, lead.company_name) if settings.geo_enabled else None
        if hit:
            lead.lat = lead.lat if lead.lat is not None else hit["lat"]
            lead.lng = lead.lng if lead.lng is not None else hit["lng"]
            if hit["phone"] and not lead.phone:
                lead.phone = hit["phone"]
                lead.phones.append({"number": hit["phone"], "label": "unlabeled", "source": "osm", "context": ""})
            if hit["website"] and not lead.website_url:
                lead.website_url = hit["website"]
            lead.evidence["osm_address_match"] = hit["osm_id"]
    if not lead.phone:
        from . import phone_resolver
        step = phone_resolver.resolve(lead, steps=("lodging",))
        if step:
            lead.evidence["phone_cascade"] = step
    if not lead.website_url and use_search:
        url = search.find_website(lead.company_name, search.city_of(lead.address))
        if url:
            lead.website_url = url
            lead.evidence["website_from"] = "search"
    if lead.website_url and not lead.domain:
        from .normalize import extract_domain
        lead.domain = extract_domain(lead.website_url)


# ── enrichment steps ────────────────────────────────────────────────────────

def apply_licenses(lead: Lead) -> None:
    """Verify the contact (CAM) and the management firm (CAB) against the DBPR licence registry."""
    try:
        person = cam.verify_person(lead.contact_name) if lead.contact_name else None
        firm = cam.verify_firm(lead.management_company) if lead.management_company else None
    except Exception as exc:  # noqa: BLE001 - registry missing/corrupt must not stop the run
        logger.debug("CAM registry: {}", exc)
        return
    if person:
        lead.licenses["contact"] = person
        if person["active"] and (not lead.contact_title or "DBPR" in lead.contact_title or "Contacto" in lead.contact_title):
            lead.contact_title = "LCAM (licencia activa)"
    if firm:
        lead.licenses["firm"] = firm


# ZIPs within ~3 miles of the Atlantic / Biscayne Bay in Miami-Dade and Broward (milestone at 25 years).
COASTAL_3MI_ZIPS = {
    "33109", "33139", "33140", "33141", "33154", "33160", "33180", "33181", "33162", "33149", "33129", "33130",
    "33131", "33132", "33133", "33137", "33138", "33136", "33125", "33128", "33156", "33157", "33158", "33176",
    "33009", "33019", "33020", "33004", "33062", "33064", "33060", "33301", "33304", "33305", "33306", "33308",
    "33316", "33315", "33441", "33432", "33431", "33480", "33062", "33308",
}


def coastal_3mi(lead: Lead) -> bool:
    b = lead.building or {}
    if b.get("coast_distance_m") is not None:
        return b["coast_distance_m"] <= 4828
    return bool(b.get("coastal")) or (dbpr.zip5(lead.address) or "") in COASTAL_3MI_ZIPS


def apply_official_building(lead: Lead) -> None:
    """Miami-Dade Property Appraiser facts override estimates (floors, units, area, year)."""
    p, b = lead.cadastre, lead.building
    if not p:
        return
    if p.get("floors") and (p.get("floors_source") == "appraiser" or not b.get("levels")):
        if b.get("levels") and b["levels"] != p["floors"]:
            b["levels_osm"] = b["levels"]
        b["levels"] = p["floors"]
        b["levels_source"] = p.get("floors_source")
    if p.get("units") and not b.get("units"):
        b["units"] = p["units"]
    if p.get("building_sqft"):
        b["building_sqft"] = p["building_sqft"]
        if not b.get("footprint_m2") and p.get("kind") == "property" and b.get("levels"):
            b["footprint_m2"] = round(p["building_sqft"] / b["levels"] / 10.7639)
            b["footprint_source"] = "appraiser"
        if p["building_sqft"] >= 100_000:
            b["large"] = True
    if p.get("year_built"):
        b["year_built"] = p["year_built"]
    if p.get("lot_sqft"):
        b["lot_sqft"] = p["lot_sqft"]
    b["vertical"] = lead.vertical


def apply_property_owner(lead: Lead) -> None:
    """Plazas / office buildings: the registered owner and the c/o management firm from the cadastre."""
    p = lead.cadastre
    if not p or lead.vertical == "community":
        return
    if p.get("care_of") and not lead.management_company:
        lead.management_company = p["care_of"].title()
        lead.management_type = "third_party"
        lead.evidence["management_from"] = "appraiser_care_of"
    if p.get("owner_name"):
        lead.evidence["owner"] = {"name": p["owner_name"], "mailing": p.get("owner_mailing")}


def apply_lodging(lead: Lead) -> None:
    lg = lead.lodging
    if not lg or not lg.get("phone"):
        return
    if not any(x["number"] == lg["phone"] for x in lead.phones):
        lead.phones.append({"number": lg["phone"], "label": "front_desk", "source": "dbpr_lodging",
                            "context": f"{lg.get('kind')} {lg.get('business_name')}"})
    if not lead.phone:
        lead.phone = lg["phone"]


def apply_cluster(lead: Lead) -> None:
    rec = lead.public_records.get("dbpr") or {}
    cl = dbpr.cluster(company=lead.management_company, person=lead.contact_name,
                      exclude_project=rec.get("project_number"), near_zip=dbpr.zip5(lead.address),
                      near_city=dbpr.city_of(lead.address))
    if cl:
        lead.portfolio_cluster = cl



def apply_dbpr(lead: Lead, rec: dict | None) -> None:
    if not rec:
        return
    lead.public_records["dbpr"] = {**rec, **{k: rec.get(k) for k in (
        "project_number", "condo_name", "association", "units", "projects_at_address", "status", "route_raw",
        "management_company", "contact_name", "contact_title", "management_type", "registered_agent", "matched_by")}}
    lead.association_name = lead.association_name or rec.get("association")
    if rec.get("management_company") and not lead.management_company:
        lead.management_company = rec["management_company"]
        lead.management_type = "third_party"
    elif rec.get("management_type") in ("onsite", "self_managed") and lead.management_type == "unknown":
        lead.management_type = rec["management_type"]
    if rec.get("contact_name") and not lead.contact_name:
        lead.contact_name = rec["contact_name"]
        lead.contact_title = rec.get("contact_title") or "Contacto registrado de la asociación (DBPR)"
        lead.evidence["contact_from"] = "dbpr"


def apply_sunbiz(lead: Lead) -> None:
    """Board officers of the association (local Sunbiz index, matched by DBPR legal name + ZIP / city):
    contacts for the Ficha's Plan B, and President / VP as the contact when nobody else is known.
    Only names and titles; never an address."""
    from . import sunbiz

    rec = lead.public_records.get("dbpr") or {}
    legal = rec.get("association") or lead.association_name
    if not legal:
        return
    hit = sunbiz.match(legal, dbpr.zip5(lead.address), dbpr.city_of(lead.address))
    if not hit:
        return
    lead.public_records["sunbiz"] = hit
    people = [o for o in hit["officers"] if o["name"] and o.get("kind") != "C"]
    for o in people:
        lead.add_contact(o["name"], sunbiz.board_title(o["title"]), "sunbiz")
    if not lead.contact_name and hit["active"]:
        top = next((o for o in people if (o["title"] or "").split(" /")[0] in ("President", "Vice President")), None)
        if top and len(top["name"].split()) >= 2:
            lead.contact_name, lead.contact_title = top["name"], sunbiz.board_title(top["title"])
            lead.evidence["contact_from"] = "sunbiz"


def apply_search(lead: Lead, found: dict) -> None:
    if not found:
        return
    lead.search_hits = found.get("hits", [])[:8]
    lead.evidence["search_query"] = found.get("query")
    lead.evidence["search_companies"] = found.get("companies", [])
    lead.evidence["search_people"] = found.get("people", [])
    companies = found.get("companies") or []
    if companies and not lead.management_company:
        lead.management_company = companies[0][0]
        lead.management_type = "third_party"
        lead.evidence["management_from"] = "search"


def pick_email(lead: Lead, candidates: dict[str, str], check_mx: bool) -> None:
    """Best email whose domain is alive. Order: current, then ranked candidates."""
    ordered: list[str] = []
    original, original_source = lead.email, lead.email_source
    if lead.email:
        ordered.append(lead.email)
    ranked = sorted({c for c in (clean_email(e) for e in candidates) if c},
                    key=lambda e: rank_email(e, lead.domain, lead.contact_name or ""))
    ordered += [e for e in ranked if e not in ordered]
    if not ordered:
        lead.email, lead.email_status = None, "unchecked"
        return
    if not check_mx:
        lead.email, lead.email_status = ordered[0], "unchecked"
    else:
        costs.tracker.add("dns", len(ordered))
        chosen, status = email_verify.first_deliverable(ordered)
        dropped = [e for e in ordered[: ordered.index(chosen)]] if chosen else ordered
        if dropped:
            lead.evidence["emails_dropped_dns"] = dropped
        lead.email, lead.email_status = chosen, (email_verify.email_status(chosen) if chosen else status)
    if lead.email:
        lead.email_source = original_source if lead.email == original and original_source else candidates.get(lead.email, "text")


def enrich(lead: Lead, facts: SiteFacts | None, *, use_apollo: bool, use_ai: bool, use_search: bool,
           use_geo: bool, use_dbpr: bool, check_mx: bool) -> None:
    facts = facts or SiteFacts()
    choose_primary_phone(lead)

    # Site: every person with a title (PM, facilities/engineering, board…), office hours, managed-by.
    for name, title in facts.people:
        lead.add_contact(name, title, "website")
    lead.office_hours = lead.office_hours or facts.office_hours
    if not lead.contact_name and lead.contacts:
        best = pick_primary(lead.contacts)
        if best:
            lead.contact_name, lead.contact_title = best["name"], best["title"]
            lead.evidence["contact_from"] = best["source"]
    if not lead.management_company and facts.managed_by:
        lead.management_company = facts.managed_by[0]
        lead.management_type = "third_party"

    # Official registry (seed leads already carry their record).
    if use_dbpr:
        if lead.public_records.get("dbpr"):
            apply_dbpr(lead, {**lead.public_records["dbpr"]})
        else:
            apply_dbpr(lead, dbpr.match(lead.address, lead.company_name))
        apply_sunbiz(lead)

    # External search when the site and registry left gaps.
    emails: dict[str, str] = dict(facts.emails)
    if use_search and (not lead.website_url or not (lead.contact_name and lead.management_company)):
        found = search.discover(lead.company_name, search.city_of(lead.address))
        apply_search(lead, found)
        for e in found.get("emails", []) if found else []:
            emails.setdefault(e, "search")

    # Apollo by domain.
    ap = None
    if use_apollo and lead.domain and (not lead.contact_name or not lead.email):
        ap = apollo.find_contact(lead.domain)
        if ap and not lead.contact_name:
            lead.contact_name, lead.contact_title = ap["name"], ap["title"]
            lead.evidence["contact_from"] = "apollo"
        if ap and ap.get("email") and not lead.email:
            lead.email, lead.email_source = ap["email"], "apollo"

    # Official cadastre + lodging licence, then the business vertical.
    if lead.source != "pa" or not lead.cadastre:  # cadastre seeds carry their exact folio (unless re-seeded
        cad = appraiser.lookup(lead.address)                # from needs_phone.csv by enrich-phones)
        if appraiser.single_residential_unit(cad):
            lead.evidence["cadastre_rejected"] = {"folio": cad.get("folio"), "land_use": cad.get("land_use"),
                                                  "building_sqft": cad.get("building_sqft"), "why": "una sola unidad"}
            cad = None
        lead.cadastre = cad or lead.cadastre
    if use_dbpr:
        lead.lodging = lodging.match(lead.address, building_units=(lead.public_records.get("dbpr") or {}).get("units")
                                     or lead.cadastre.get("units")) or {}
    lead.vertical = verticals.classify(appraiser=lead.cadastre.get("vertical"), source=lead.source,
                                       places_types=lead.place_types, name=lead.company_name,
                                       lodging_kind=lead.lodging.get("kind"))
    apply_property_owner(lead)
    apply_lodging(lead)
    if lead.vertical == "clinic" and lead.source != "npi" and settings.npi_enabled:
        npi.enrich(lead)
    if not lead.contact_name and lead.contacts:
        best = pick_primary(lead.contacts)
        if best:
            lead.contact_name, lead.contact_title = best["name"], best["title"]
            lead.evidence["contact_from"] = best["source"]

    # Licences (CAM person / CAB firm) and the firm's other buildings in the area.
    if use_dbpr:
        apply_licenses(lead)
        apply_cluster(lead)

    # Coordinates for leads that came without them (free Census geocoder).
    if lead.lat is None and lead.address:
        hit = geocode.geocode(lead.address)
        if hit:
            lead.lat, lead.lng = hit
            lead.evidence["coords_from"] = "census_geocoder"

    # Physical profile (official cadastre overrides estimates) + annual contract estimate.
    osm_profile = geo.fetch_profile(lead.lat, lead.lng) if use_geo else {}
    units = (lead.public_records.get("dbpr") or {}).get("units") or lead.cadastre.get("units")
    lead.building = geo.merge_profile(osm_profile, lead.web_text, lead.address, units)
    lead.building["vertical"] = lead.vertical
    apply_official_building(lead)
    if not osm_profile:
        # OSM unavailable (or geo off): garage / pool deck / parking lot inferred from the cadastre & DBPR scale,
        # labelled as estimates (never listed as observed amenities).
        inferred = {k: v for k, v in valuation.infer_surfaces(lead.building, lead.cadastre, lead.vertical,
                                                              hotel=bool(lead.lodging)).items()
                    if k not in (lead.building.get("amenities") or {})}     # site text already confirmed those
        if inferred:
            lead.building["inferred"] = inferred
    lead.estimated_deal = valuation.estimate(lead.building) or {}

    # Municipal urgency (open data) + milestone window, then pain + email.
    lead.municipal = municipal_signals.lookup(lead.address, lat=lead.lat, lng=lead.lng,
                                              dbpr_county=(lead.public_records.get("dbpr") or {}).get("county"))
    ms = appraiser.milestone_signal(lead.cadastre.get("year_built"), lead.building.get("levels"),
                                    coastal_3mi(lead), units=lead.building.get("units"),
                                    condo=lead.vertical == "community")
    if ms and lead.vertical in ("community", "commercial", "clinic", "plaza"):
        lead.municipal.insert(0, ms)
    detect_pain(lead)
    pick_email(lead, emails, check_mx)

    # No direct email but a known management firm: its verified corporate domain/inbox.
    if lead.management_company and not lead.email:
        md = mgmt_domains.resolve(lead.management_company, use_search=use_search, check_mx=check_mx)
        if md:
            lead.management_domain = md

    # Claude, guarded by the evidence.
    if use_ai and ai_enrich.available():
        candidate_emails = sorted(set(emails) | ({lead.email} if lead.email else set()))
        if check_mx:
            candidate_emails = [e for e in candidate_emails if email_verify.email_status(e) not in email_verify.drop_statuses()]
        evidence = ai_enrich.build_evidence(lead, facts.people, candidate_emails, facts.managed_by, ap)
        result = ai_enrich.enrich(lead, evidence)
        if result:
            before = lead.email
            ai_enrich.apply(lead, result, evidence)
            if lead.email != before and check_mx:
                lead.email_status = email_verify.email_status(lead.email)
    rule_qualify(lead)  # fills whatever is still empty
    apply_firm_backup_phone(lead)
    drop_bad_phones(lead, set(lead.evidence.get("bad_phone_keys") or []))
    apply_plan_b_fallback(lead)
    scoring.apply(lead)
    lead.evidence["site_pages"] = facts.pages[:6]
    if facts.rendered:
        lead.evidence["rendered_pages"] = facts.rendered[:4]


FALLBACK_ROLES = {
    "community": "Chief Engineer / Director of Facilities / In-House Maintenance",
    "plaza": "Property Manager / Facilities Manager del centro",
    "commercial": "Property Manager / Chief Engineer del edificio",
    "clinic": "Facilities Director / Plant Operations",
}


def firm_line(lead: Lead) -> tuple[str, str] | None:
    """(number, firm) of the management firm's / commercial operator's published office line, when the
    building is managed by a third party and that line differs from the lead's own phone."""
    if lead.management_type != "third_party" and not lead.evidence.get("commercial_operator"):
        return None
    op = lead.evidence.get("commercial_operator")
    number, who = None, None
    if op and op.get("phone_scope") == "florida" and op.get("phone"):
        number, who = op["phone"], op["name"]
    elif lead.management_company:
        from . import phone_resolver
        fp = phone_resolver.firm_phone(lead.management_company)
        if fp:
            number, who = fp["number"], fp.get("firm") or lead.management_company
    if number and phone_key(number) != phone_key(lead.phone or "") and \
            phone_key(number) not in set(lead.evidence.get("bad_phone_keys") or []):
        return number, who
    return None


def apply_firm_backup_phone(lead: Lead) -> None:
    """The firm's office line as a direct backup in the Ficha's other phones (never the primary)."""
    line = firm_line(lead)
    if line and not any(phone_key(p["number"]) == phone_key(line[0]) for p in lead.phones):
        lead.phones.append({"number": line[0], "label": "firm_central", "source": "firm_backup",
                            "context": f"central de {line[1]}"})


def apply_plan_b_fallback(lead: Lead) -> None:
    """Second door for the setter when the site names nobody else (no site, closed resident portals):
      1. the management firm's / commercial operator's published office line, when it differs from the lead's phone;
      2. otherwise, ask reception / the concierge for the in-house facilities role of the vertical."""
    if lead.plan_b():
        return
    line = firm_line(lead)
    if line:
        lead.plan_b_fallback = {"text": f"administradora {line[1]} (pedir por el Property Manager del edificio)",
                                "phone": line[0], "source": "management_firm"}
        return
    role = FALLBACK_ROLES.get(lead.vertical, FALLBACK_ROLES["community"])
    lead.plan_b_fallback = {"text": f"pedir en recepción/conserjería por el {role}", "source": "tactical"}


def apply_competitor_intel(leads: list[Lead], pool: list[dict]) -> None:
    """Zone weaknesses of cleaning vendors (neighbours' reviews) → evidence + one closing line in the hook."""
    for lead in leads:
        neighbors = competitor_intel.neighbors_from_pool(lead.lat, lead.lng, pool, exclude_id=lead.source_id)
        if lead.lat is not None and settings.competitor_nearby:
            seen = {n.get("name") for n in neighbors}
            neighbors += [n for n in competitor_intel.nearby_from_places(lead.lat, lead.lng)
                          if n.get("name") not in seen and n.get("name") != lead.company_name]
        summary = competitor_intel.analyze(neighbors, own_reviews=lead.reviews)
        if summary.get("neighbors_scanned") or summary.get("mentions"):
            lead.competitor_intel = summary
        line = competitor_intel.hook_line(summary, address=lead.address, own_name=lead.company_name)
        if line and lead.sales_strategy and line not in lead.sales_strategy:
            lead.sales_strategy = f"{lead.sales_strategy} {line}"


def write_needs_phone(path: Path, leads: list[Lead]) -> None:
    """DBPR buildings that passed every filter but no source gave a phone: a ready list for manual lookup."""
    import csv

    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["condo", "address", "units", "association", "management", "dbpr_project", "website",
                    "source", "source_id", "strategy", "consolidated_into", "firm_phone"])
        for l in leads:
            rec = l.public_records.get("dbpr") or {}
            w.writerow([l.company_name, l.address, rec.get("units"), rec.get("association"),
                        rec.get("management_company") or l.management_company or rec.get("management_type") or "",
                        rec.get("project_number"), l.website_url or "", l.source, l.source_id, l.strategy_kind,
                        l.evidence.get("consolidated_into") or "",
                        l.phone if l.evidence.get("phone_from") == "firm_central" else ""])


def default_sources() -> list[str]:
    """Google Places when its key exists; otherwise the DBPR seed (zero Places cost)."""
    return ["places"] if settings.google_places_api_key else ["dbpr"]


# ── run ─────────────────────────────────────────────────────────────────────

def run(strategy: str = "onsite", limit: int = 20, sources: Iterable[str] | None = None, seed: str | None = None,
        use_ai: bool = True, use_apollo: bool = True, precheck: bool = True, send: bool = False,
        commit: bool = False, max_candidates: int | None = None, out_dir: Path | None = None,
        use_search: bool = True, use_geo: bool = True, use_dbpr: bool = True, check_mx: bool | None = None,
        make_pdfs: bool = False, pdf_lang: str | None = None, ignore_seen: bool = False,
        retry_needs_phone: bool = False, remember: bool | None = None,
        skip_keys: set[str] | None = None) -> Path:
    """One batch. `remember` (default: `commit`) decides whether this run writes definitive outcomes
    (rejections, in-CRM, imported) to the memory: dry runs never consume a building, and accepted leads
    are only recorded once the CRM confirms them (finalize). `skip_keys` (source ids / address keys)
    excludes buildings already produced earlier in the same daily mix."""
    from . import runlock

    with runlock.hold(f"run {strategy}"):
        return _run(strategy, limit, sources, seed, use_ai, use_apollo, precheck, send, commit, max_candidates,
                    out_dir, use_search, use_geo, use_dbpr, check_mx, make_pdfs, pdf_lang, ignore_seen,
                    retry_needs_phone, commit if remember is None else remember, skip_keys or set())


def _run(strategy, limit, sources, seed, use_ai, use_apollo, precheck, send, commit, max_candidates, out_dir,
         use_search, use_geo, use_dbpr, check_mx, make_pdfs, pdf_lang, ignore_seen, retry_needs_phone, remember,
         skip_keys) -> Path:
    sources = list(sources) if sources else default_sources()
    batch_id = new_batch_id(strategy)
    out = Path(out_dir or settings.out_dir) / batch_id
    out.mkdir(parents=True, exist_ok=True)
    ledger = Ledger()
    costs.tracker.reset()
    check_mx = settings.email_mx_check if check_mx is None else check_mx
    max_candidates = max_candidates or limit * 6
    logger.info("Lote {} · estrategia={} · límite={} · fuentes={} · búsqueda={} · render={}",
                batch_id, strategy, limit, list(sources), search.provider() or "off",
                settings.render_js if render.available() else "off")

    rejected: list[dict] = []
    review_pool: list[dict] = []          # every building seen in this run with reviews (zone competitor intel)
    needs_phone: list[Lead] = []
    municipal_signals.reset()
    from . import overpass
    overpass.reset()
    gated: list[tuple[Lead, SiteFacts | None]] = []
    held: list[Lead] = []                 # same firm central phone as a gated lead
    seen_keys: set[str] = set()

    def reject(lead: Lead, reason: str) -> None:
        lead.rejected_reason = reason
        rejected.append({"company_name": lead.company_name, "source": lead.source, "source_id": lead.source_id,
                         "phone": lead.phone, "address": lead.address, "website": lead.website_url, "reason": reason})
        if remember:                      # dry runs never consume a building
            ledger.mark(lead.source_id, lead.source, lead.phone, "rejected", reason, batch_id)
            ledger.mark_seen(lead, "needs_phone" if lead in needs_phone else "in_crm" if reason == "ya existe en el CRM"
                             else "rejected", batch_id, reason)

    # ── 1-2: collect + contactability gate ────────────────────────────────────
    attempts = skipped_seen = 0
    stopped_by_cap = False
    for lead in _candidates(strategy, list(sources), max_candidates, seed):
        if ledger.should_skip(lead, ignore_seen=ignore_seen, retry_needs_phone=retry_needs_phone):
            skipped_seen += 1                 # worked on in an earlier run: the ranking moves on
            continue
        if skip_keys and (lead.source_id in skip_keys or (dbpr.address_key(lead.address) or "") in skip_keys):
            continue                          # already produced earlier in this daily mix
        from . import crm_names, zone
        same = crm_names.known(lead)
        if same:                              # in the CRM under another phone: rejected before any paid lookup
            lead.evidence["crm_same_name"] = same
            reject(lead, "ya existe en el CRM")
            continue
        out_of_area = zone.problem(lead.address, lead.crm_vertical())
        if out_of_area:                       # strict service ZIPs: rejected before any paid lookup
            reject(lead, out_of_area)
            continue
        attempts += 1
        if attempts > max_candidates:
            break
        if costs.tracker.over_budget():
            logger.warning("Tope de costo de la corrida alcanzado (US$ {}): no se examinan más candidatos",
                           costs.tracker.budget_usd)
            break
        if (lead.source in ("dbpr", "pa", "cab") and not lead.phone and settings.google_places_api_key
                and not google_places.lookup_allowed()):
            # The free monthly calls are used up: stop here, so no building is consumed without a lookup.
            logger.warning("Tope de llamadas de Places alcanzado: no se examinan más candidatos")
            stopped_by_cap = True
            break
        bad = ledger.bad_phones_for(lead)        # CRM feedback: numbers proven wrong / dead for this building
        if lead.source in ("dbpr", "pa"):
            resolve_seed(lead, use_search)
        elif lead.source == "cab":
            from .collectors import cab_seed
            cab_seed.resolve(lead)
        if bad and drop_bad_phones(lead, bad) and not lead.phone and lead.source in ("dbpr", "pa"):
            from . import phone_resolver
            if phone_resolver.resolve(lead, steps=("lodging",)):     # Places had it; the lodging line is next
                drop_bad_phones(lead, bad)
        if lead.reviews and lead.lat is not None:
            review_pool.append({"id": lead.source_id, "name": lead.company_name, "lat": lead.lat, "lng": lead.lng,
                                "reviews": lead.reviews})
        facts: SiteFacts | None = None
        needs_site = not lead.phone or address_problem(lead.address, settings.target_state)
        if needs_site and lead.website_url:
            facts = crawl(lead.website_url)
            _fill_from_site(lead, facts)
            drop_bad_phones(lead, bad)
        if not lead.phone and lead.source in ("dbpr", "pa"):
            from . import phone_resolver
            if phone_resolver.resolve(lead, steps=("firm_central",)) and not drop_bad_phones(lead, bad):
                lead.evidence["phone_cascade"] = "firm_central"
        if ledger.flags_for(lead).get("prefer_firm"):
            apply_prefer_firm(lead, bad)
        problem = contactability_problem(lead, settings.target_state)
        if problem:
            if lead.source in ("dbpr", "pa") and not lead.phone:
                needs_phone.append(lead)
                problem = (f"sin teléfono (semilla {'DBPR' if lead.source == 'dbpr' else 'catastral'}: "
                           f"sin Places/OSM/web con teléfono)")
            reject(lead, problem)
            continue
        if strategy == "pain" and not has_pain(lead):
            reject(lead, "sin señales de dolor en reseñas")
            continue
        out_of_area = zone.problem(lead.address, lead.crm_vertical())
        if out_of_area:                       # the lookup moved the address outside the area
            reject(lead, out_of_area)
            continue
        key = phone_key(lead.phone or "")
        if key in seen_keys or ledger.is_imported(lead.phone):
            if lead.evidence.get("phone_from") == "firm_central":
                # The CRM keeps one lead per phone: the firm's line enters once, on the strongest building,
                # and the others are listed on it (portfolio_consolidation).
                held.append(lead)
            else:
                reject(lead, "teléfono repetido")
            continue
        seen_keys.add(key)
        gated.append((lead, facts))
        if len(gated) >= limit * 2:  # margin for CRM duplicates
            break

    # ── 2b: one firm central phone → the strongest building carries it, the rest are listed on it ──
    gated, leftovers = portfolio_consolidation.consolidate(gated, held)
    for lead in leftovers:
        needs_phone.append(lead)
        into = lead.evidence.get("consolidated_into")
        reject(lead, f"teléfono central de la administradora: consolidado en {into}" if into else
               "teléfono central de la administradora ya usado (el CRM no acepta teléfonos repetidos)")

    # ── 3: CRM precheck (drop what the CRM already has) ───────────────────────
    client = crm_importer.CrmClient()
    if precheck and client.configured and gated:
        try:
            in_crm = crm_importer.existing_phone_keys(
                [{"company_name": l.company_name, "phone": l.phone} for l, _ in gated], client)
        except crm_importer.CrmError as exc:
            logger.warning("Precheck CRM falló ({}); se sigue sin él", exc)
            in_crm = set()
        kept = []
        for lead, facts in gated:
            if phone_key(lead.phone or "") in in_crm:
                reject(lead, "ya existe en el CRM")
                if remember:
                    ledger.mark(lead.source_id, lead.source, lead.phone, "in_crm", None, batch_id)
            else:
                kept.append((lead, facts))
        gated = kept

    # ── 4: enrichment ─────────────────────────────────────────────────────────
    accepted: list[Lead] = []
    try:
        for lead, facts in gated[:limit]:
            try:
                if facts is None and lead.website_url:
                    facts = crawl(lead.website_url)
                    _fill_from_site(lead, facts)
                if lead.source == "cab":        # a management firm: its office is not a property to wash
                    from .backfill import _enrich_firm
                    _enrich_firm(lead, facts or SiteFacts(), use_ai, check_mx=check_mx)
                else:
                    enrich(lead, facts, use_apollo=use_apollo, use_ai=use_ai, use_search=use_search,
                           use_geo=use_geo, use_dbpr=use_dbpr, check_mx=check_mx)
                portfolio_consolidation.apply(lead)
            except Exception as exc:            # noqa: BLE001 — one lead never loses the rest of the batch
                logger.exception("Enriquecimiento de {} falló: {}", lead.company_name, exc)
                reject(lead, f"error de enriquecimiento: {exc.__class__.__name__}")
                continue
            accepted.append(lead)             # recorded in the memory only when the CRM confirms it (finalize)
            logger.success("[{:>3}] {} · {} · {} · contacto={} · admin={} · email={}({})", lead.lead_score,
                           lead.company_name, lead.phone, lead.segment, lead.contact_name or "—",
                           lead.management_company or lead.management_type, lead.email or "—", lead.email_status)
    finally:
        render.close()

    # ── 5: zone competitor intel, then rank ──────────────────────────────────
    apply_competitor_intel(accepted, review_pool)
    accepted = scoring.rank(accepted)

    return finalize(out, batch_id, strategy, accepted, rejected, needs_phone=needs_phone, send=send, commit=commit,
                    make_pdfs=make_pdfs, pdf_lang=pdf_lang, ledger=ledger, client=client,
                    extra={"skipped_seen_in_earlier_runs": skipped_seen, "stopped_by_places_cap": stopped_by_cap})


def record_commit(ledger: Ledger, batch_id: str, accepted: list[Lead], payloads: list[dict], report) -> None:
    """The CRM confirmed a committed batch: only now are its leads consumed (imported / already in the CRM)."""
    ledger.mark_imported(payloads, report)
    bad = {d["index"] for d in report.duplicates} | {r["index"] for r in report.rejected} | {
        x["index"] for x in report.skipped_local}
    for i, l in enumerate(accepted):
        ledger.mark_seen(l, "in_crm" if i in bad else "imported", batch_id)
    ledger.clear_pending(batch_id)


def resend_pending(client: crm_importer.CrmClient | None = None, ledger: Ledger | None = None) -> dict:
    """Re-send committed batches whose CRM import failed earlier (oldest first). Returns
    {"resent": [...], "still_pending": [...]}; a batch whose files are gone is dropped from the queue."""
    ledger = ledger or Ledger()
    client = client or crm_importer.CrmClient()
    out = {"resent": [], "still_pending": []}
    for p in ledger.pending():
        d = Path(p["out_dir"])
        if not (d / "crm_payload.json").exists() or not (d / "leads.jsonl").exists():
            logger.warning("Lote pendiente {} sin archivos en {}; se quita de la cola", p["batch_id"], d)
            ledger.clear_pending(p["batch_id"])
            continue
        payloads = json.loads((d / "crm_payload.json").read_text(encoding="utf-8"))["leads"]
        accepted = [Lead.from_record(json.loads(l)) for l in (d / "leads.jsonl").read_text(encoding="utf-8").splitlines()
                    if l.strip()]
        try:
            report = crm_importer.import_leads(payloads, p["batch_id"], dry_run=False, client=client)
        except crm_importer.CrmError as exc:
            ledger.add_pending(p["batch_id"], d, str(exc))
            out["still_pending"].append({"batch_id": p["batch_id"], "attempts": p["attempts"] + 1, "error": str(exc)})
            continue
        (d / "crm_response_commit.json").write_text(json.dumps(report.as_dict(), ensure_ascii=False, indent=2),
                                                    encoding="utf-8")
        record_commit(ledger, p["batch_id"], accepted, payloads, report)
        out["resent"].append({"batch_id": p["batch_id"], "inserted": report.inserted,
                              "duplicates": len(report.duplicates)})
        logger.success("Lote pendiente {} reenviado: {} insertados", p["batch_id"], report.inserted)
    return out


def finalize(out: Path, batch_id: str, strategy: str, accepted: list[Lead], rejected: list[dict], *,
             needs_phone: list[Lead] | None = None, send: bool = False, commit: bool = False, make_pdfs: bool = False,
             pdf_lang: str | None = None, ledger: Ledger | None = None, client: crm_importer.CrmClient | None = None,
             extra: dict | None = None) -> Path:
    """Steps 6-7 of a batch (shared by run() and the daily multi-vertical mix): leads.jsonl, rejected.jsonl,
    needs_phone.csv, crm_payload.json, CRM send, PDFs + field sheets, outreach pack, quality report."""
    ledger = ledger or Ledger()
    client = client or crm_importer.CrmClient()
    extra = extra or {}
    skipped_seen = extra.get("skipped_seen_in_earlier_runs", 0)
    # ── 6: output ─────────────────────────────────────────────────────────────
    payloads = [l.crm_payload(batch_id, include_brief=settings.crm_include_brief) for l in accepted]
    with open(out / "leads.jsonl", "w", encoding="utf-8") as fh:
        for l in accepted:
            fh.write(json.dumps({**l.internal_record(), "import_batch_id": batch_id}, ensure_ascii=False) + "\n")
    with open(out / "rejected.jsonl", "w", encoding="utf-8") as fh:
        for r in rejected:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    if needs_phone:
        write_needs_phone(out / "needs_phone.csv", needs_phone)
    (out / "crm_payload.json").write_text(json.dumps(
        {"import_batch_id": batch_id, "source": "lead-engine-v2", "dry_run": True, "leads": payloads},
        ensure_ascii=False, indent=2), encoding="utf-8")

    # ── 7: send ───────────────────────────────────────────────────────────────
    crm_summary = None
    if send and payloads:
        if not client.configured:
            logger.warning("No se envía al CRM: falta CRM_WEBHOOK_SECRET")
        else:
            try:
                report = crm_importer.import_leads(payloads, batch_id, dry_run=not commit, client=client)
            except crm_importer.CrmError as exc:
                # Nothing is lost: crm_payload.json + leads.jsonl stay on disk and `daily` re-sends a
                # committed batch before building the next one. The leads are not marked as consumed.
                logger.error("CRM no confirmó el lote {} ({}); {}", batch_id, exc,
                             "queda en la cola de reenvío" if commit else "era un dry-run, no se reintenta")
                if commit:
                    ledger.add_pending(batch_id, out, str(exc))
                crm_summary = {"dry_run": not commit, "error": str(exc), "pending_resend": commit,
                               "would_insert": 0, "inserted": 0, "duplicates": [], "rejected": []}
            else:
                name = "crm_response_commit.json" if commit else "crm_response_dry.json"
                (out / name).write_text(json.dumps(report.as_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
                crm_summary = {k: v for k, v in report.as_dict().items() if k != "responses"}
                if commit:
                    record_commit(ledger, batch_id, accepted, payloads, report)

    pdfs: list[Path] = []
    if make_pdfs and accepted:
        from . import pdf_generator
        recs = [{**l.internal_record(), "import_batch_id": batch_id} for l in accepted]
        pdfs = pdf_generator.generate_batch(recs, out / "pdf", lang=pdf_lang)
        from . import inspector_sheet
        inspector_sheet.generate_batch(recs, out / "campo")      # internal Spanish field & costing sheets

    if accepted:
        from . import outreach_pack
        outreach_pack.build([{**l.internal_record(), "import_batch_id": batch_id} for l in accepted], out, pdfs)

    qr = quality.build(batch_id, strategy, accepted, rejected)
    qr["pdfs"] = len(pdfs)
    qr["consolidated_siblings"] = sum(len(l.portfolio_siblings) for l in accepted)
    qr.update(extra)
    if skipped_seen:
        logger.info("{} edificios ya trabajados en corridas anteriores fueron salteados (--ignore-seen para incluirlos)",
                    skipped_seen)
    if crm_summary:
        qr["crm"] = crm_summary
    (out / "quality_report.json").write_text(json.dumps(qr, ensure_ascii=False, indent=2), encoding="utf-8")
    if make_pdfs and accepted:
        from . import batch_report
        packs = json.loads((out / "outreach_pack.json").read_text(encoding="utf-8"))
        page = batch_report.build(out, [{**l.internal_record(), "import_batch_id": batch_id} for l in accepted],
                                  quality={**qr, "rejected": len(rejected)}, outreach=packs)
        logger.info("Panel del lote: {}", page)
    quality.print_report(qr, out)
    if crm_summary:
        c = crm_summary
        print(f"CRM (dry_run={c['dry_run']}): insertaría={c['would_insert']} insertados={c['inserted']} "
              f"duplicados={len(c['duplicates'])} rechazados={len(c['rejected'])}")
    return out
