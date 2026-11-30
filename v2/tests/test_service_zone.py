"""Strict service area (Miami-Dade + South Broward by ZIP), hard Places call ceilings, explicit CRM vertical and the
US$ 0 lodging collectors (DBPR NAPT multifamily, HOTL inland hotels)."""

import json

import pytest

from lead_engine import auto_replenish as ar
from lead_engine import costs, dbpr, lodging, pipeline, tenant, zone
from lead_engine.collectors import dbpr_seed, google_places, lodging_seed
from lead_engine.config import settings
from lead_engine.models import Lead
from lead_engine.state import Ledger


@pytest.fixture
def mb():
    return tenant.use("mb_softwash")


# ── zone ────────────────────────────────────────────────────────────────────

def test_expand_ranges_and_single_zips():
    assert zone.expand(["33010-33012", "33039", 33004]) == {"33010", "33011", "33012", "33039", "33004"}


def test_miami_dade_and_south_broward_exactly(mb):
    for z in ("33010", "33018", "33030", "33035", "33039", "33054", "33056", "33101", "33130", "33199",
              "33004", "33009", "33019", "33023", "33029", "33312", "33314", "33328", "33330"):
        assert zone.allowed(z), z
    # the old 33010–33199 range let Broward north (33060–33099) and the Keys (33036/33037) through
    for z in ("33060", "33065", "33071", "33099", "33036", "33037", "33022", "33301", "33308", "33316", "33324",
              "33326", "33327", "33331", "33332", "33401", "33431"):
        assert not zone.allowed(z), z
    assert zone.region_of("33130") == "Miami-Dade" and zone.region_of("33027") == "South Broward"
    assert zone.region_of("33316") is None


def test_coast_is_excluded_only_for_hotels(mb):
    for z in ("33109", "33139", "33140", "33141", "33154", "33160", "33149", "33019"):
        assert not zone.allowed(z, "hotel") and zone.allowed(z, "condo") and zone.allowed(z, "multifamily")
    assert zone.allowed("33126", "hotel")
    assert zone.problem("1 Ocean Dr, Miami Beach, FL 33139", "hotel") == "ZIP 33139 excluido para hotel"
    assert zone.problem("100 Las Olas Blvd, Fort Lauderdale, FL 33301") == "fuera de la zona de servicio (ZIP 33301)"
    assert zone.problem("Miami, FL") is None                      # unknown ZIP: decided later by the source


def test_without_service_zips_nothing_changes():
    object.__setattr__(settings, "service_zips", {})
    assert zone.allowed("33301") and zone.problem("x, FL 33401") is None


def test_tenant_rejects_malformed_zip_lists():
    with pytest.raises(tenant.TenantError):
        tenant.apply({"service_zips": {"Miami-Dade": ["33a10"]}})
    with pytest.raises(tenant.TenantError):
        tenant.apply({"service_zips": {"Miami-Dade": ["3301"]}})


def test_region_names_select_their_zips_in_the_condo_seed(mb):
    md = dbpr_seed.area_filter(["Miami-Dade"])
    assert dbpr_seed.in_area("POMPANO BEACH", "33130", md)       # route city is the firm's office; the ZIP decides
    assert not dbpr_seed.in_area("HOLLYWOOD", "33021", md)         # South Broward is another region (slice)
    both = dbpr_seed.area_filter(["Miami-Dade", "South Broward"])
    assert dbpr_seed.in_area("HOLLYWOOD", "33021", both) and dbpr_seed.in_area("MIAMI", "33056", both)
    assert not dbpr_seed.in_area("FORT LAUDERDALE", "33316", both) and not dbpr_seed.in_area("MIAMI", "33037", both)
    # a city named in an old list can never reach a ZIP outside the strict list
    legacy = dbpr_seed.area_filter(["Fort Lauderdale", "Hollywood FL"])
    assert not dbpr_seed.in_area("FORT LAUDERDALE", "33316", legacy)
    assert dbpr_seed.in_area("HOLLYWOOD", "33020", legacy)


def test_tenant_profile_is_the_strict_zone(mb):
    assert settings.target_cities == {"onsite": ["Miami-Dade", "South Broward"],
                                      "portfolio": ["Miami-Dade", "South Broward"]}
    assert settings.min_units == 30 and settings.zip_restrictions == {} and settings.exclude_zips == []


def test_cab_firms_only_with_an_office_in_the_zone(mb, tmp_path):
    from lead_engine import cam
    from lead_engine.collectors import cab_seed
    conn = dbpr.connect(tmp_path / "d.db")
    cam.ensure(conn)
    rows = [("CAB1", "CAB", "IN ZONE MGMT", None, "IN ZONE MGMT", None, "Miami", "33130", "23", "C", None, None, 1),
            ("CAB2", "CAB", "NORTH MGMT", None, "NORTH MGMT", None, "Fort Lauderdale", "33308", "16", "C", None, None, 1)]
    conn.executemany("INSERT INTO cam_licenses VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    names = [f["name"] for f in cab_seed.candidates(conn)]
    assert names == ["In Zone Mgmt"]


# ── hard Places call ceilings ───────────────────────────────────────────────

def test_caps_refuse_the_call_before_it_is_sent(monkeypatch):
    object.__setattr__(settings, "google_places_api_key", "k")
    object.__setattr__(settings, "places_mode", "search")
    sent = []
    monkeypatch.setattr(google_places.requests, "post", lambda *a, **k: sent.append(1))
    monkeypatch.setattr(google_places.requests, "get", lambda *a, **k: sent.append(1))
    costs.tracker.set_caps({k: 0 for k in ar.PLACES_SKUS})       # .env may turn reviews on: every paid SKU
    try:
        with pytest.raises(google_places.PlacesError):
            google_places._search("q", None, with_reviews=False)
        with pytest.raises(google_places.PlacesError):
            google_places._details("id")
        assert sent == []
        assert google_places.find_place("Bay Tower", "1 Main St, Miami, FL 33130", "onsite") is None   # caught
    finally:
        costs.tracker.set_caps(None)


def test_caps_count_across_runs_and_reset_keeps_them():
    costs.tracker.set_caps({"places_text_search": 2})
    try:
        costs.tracker.add("places_text_search")
        costs.tracker.reset()                       # a new pipeline run inside the same job
        costs.tracker.add("places_text_search")
        assert not costs.tracker.allow("places_text_search") and costs.tracker.allow("places_text_search_ids")
    finally:
        costs.tracker.set_caps(None)
    assert costs.tracker.allow("places_text_search")


def test_free_tier_caps_use_only_what_is_left_and_zero_details(monkeypatch):
    led = Ledger()
    ar.add_usage(led, {"places_text_search": 466, "places_details_enterprise": 910})
    object.__setattr__(settings, "places_mode", "search")
    object.__setattr__(settings, "places_reviews", False)
    caps = ar.free_tier_caps(led)
    assert caps["places_text_search"] == 534
    assert caps["places_details_enterprise"] == 0 and caps["places_nearby_reviews"] == 0
    assert caps["places_text_search_reviews"] == 0


def test_free_tier_plan_reports_the_caps(monkeypatch, mb):
    from lead_engine import daily
    monkeypatch.setattr(daily, "fetch_health", lambda timeout=20: {"pool_available": 100, "pool_target": 300})
    monkeypatch.setenv("REPLENISH_FREE_TIER_ONLY", "true")
    object.__setattr__(settings, "places_mode", "search")
    object.__setattr__(settings, "places_reviews", False)
    monkeypatch.setattr(ar, "remaining_inventory", lambda led, kind: 1)
    s = ar.run(plan_only=True, slack=False)
    assert s["places_call_caps"]["places_details_enterprise"] == 0
    assert s["places_call_caps"]["places_text_search"] == 1000


# ── explicit CRM vertical ───────────────────────────────────────────────────

def test_crm_vertical_is_derived_or_explicit():
    assert Lead(source="dbpr", source_id="d", strategy_kind="onsite", company_name="X").crm_vertical() == "condo"
    assert Lead(source="cab", source_id="c", strategy_kind="portfolio", company_name="X").crm_vertical() == "cab_firm"
    h = Lead(source="places", source_id="p", strategy_kind="onsite", company_name="X", vertical="commercial")
    h.lodging = {"kind": "hotel"}
    assert h.crm_vertical() == "hotel"
    m = Lead(source="lodging", source_id="l", strategy_kind="onsite", company_name="X",
             evidence={"crm_vertical": "multifamily"})
    assert m.crm_vertical() == "multifamily"


# ── lodging collectors (US$ 0) ──────────────────────────────────────────────

def _row(lic, rank, name, street, city, zipc, phone, units, licensee=None, status="20"):
    return {"License Number": lic, "Rank Code": rank, "Licensee Name": licensee or name, "Business Name": name,
            "Mailing Name": "", "Location Street Address": street, "Location City": city, "Location Zip Code": zipc,
            "Location County": "Dade", "Primary Phone Number": phone, "Number of Seats or Rental Units": str(units),
            "Primary Status Code": status}


ROWS = [
    _row("N1", "NAPT", "PALM GARDENS APTS", "1000 NW 7 ST", "MIAMI", "33125", "3053741101", 120, "PG HOLDINGS LLC"),
    _row("N2", "NAPT", "PALM GARDENS II", "1100 NW 7 ST", "MIAMI", "33125", "(305) 374-1101", 60, "PG HOLDINGS LLC"),
    _row("N3", "NAPT", "HOLLYWOOD LOFTS", "2000 HOLLYWOOD BLVD", "HOLLYWOOD", "33020", "9549211102", 40),
    _row("N4", "NAPT", "TINY APTS", "3000 SW 8 ST", "MIAMI", "33135", "3053741103", 12),            # < 25 units
    _row("N5", "NAPT", "NORTH TOWER", "500 E LAS OLAS", "FORT LAUDERDALE", "33301", "9549211104", 200),  # out
    _row("N6", "NAPT", "NO PHONE APTS", "4000 SW 8 ST", "MIAMI", "33135", "", 80),
    _row("N7", "NAPT", "CLOSED APTS", "4100 SW 8 ST", "MIAMI", "33135", "3053741106", 80, status="40"),
    _row("H1", "HOTL", "DORAL INN", "8000 NW 36 ST", "DORAL", "33166", "3053742201", 110),
    _row("H2", "HOTL", "SOUTH BEACH HOTEL", "1500 COLLINS AVE", "MIAMI BEACH", "33139", "3053742202", 90),  # coast
    _row("H3", "HOTL", "BIG AIRPORT HOTEL", "5000 NW 36 ST", "MIAMI", "33166", "3053742203", 400),      # > 150
    _row("H4", "MOTL", "ROADSIDE MOTEL", "9000 S DIXIE HWY", "MIAMI", "33156", "3053742204", 40),       # motel
    _row("H5", "HOTL", "MIRAMAR SUITES", "3000 SW 145 AVE", "MIRAMAR", "33027", "9549212205", 25),
]


@pytest.fixture
def lodging_db(mb):
    conn = dbpr.connect()
    lodging.load_rows(conn, ROWS)
    return conn


def test_multifamily_groups_by_phone_inside_the_zone(lodging_db, monkeypatch):
    groups = lodging_seed.candidates("multifamily", lodging_db)
    assert [[r["license_number"] for r in g["properties"]] for g in groups] == [["N1", "N2"], ["N3"]]
    assert groups[0]["units"] == 180
    monkeypatch.setenv("LODGING_MULTIFAMILY_MIN_UNITS", "10")              # the reserve
    assert any(g["main"]["license_number"] == "N4" for g in lodging_seed.candidates("multifamily", lodging_db))
    assert [g["main"]["license_number"] for g in lodging_seed.candidates("multifamily", lodging_db,
                                                                          region_names=["South Broward"])] == ["N3"]


def test_hotels_inland_20_to_150_rooms_only(lodging_db, monkeypatch):
    assert [g["main"]["license_number"] for g in lodging_seed.candidates("hotel", lodging_db)] == ["H1", "H5"]
    monkeypatch.setenv("LODGING_HOTEL_RANKS", "HOTL,MOTL")
    assert "H4" in [g["main"]["license_number"] for g in lodging_seed.candidates("hotel", lodging_db)]


def test_lodging_lead_carries_phone_vertical_and_recurring_pitch(lodging_db):
    g = lodging_seed.candidates("multifamily", lodging_db)[0]
    lead = lodging_seed.to_lead(g, "multifamily")
    assert (lead.source, lead.phone, lead.properties_count) == ("lodging", "+13053741101", 2)
    assert lead.address == "1000 NW 7 St, Miami, FL 33125" and lead.crm_vertical() == "multifamily"
    assert "recurrente" in lead.sales_strategy and "multi-edificio" in lead.sales_strategy
    brief = lead.brief()
    assert brief.startswith("Ficha: Multifamily (edificio de alquiler)") and "mismo teléfono: 2 edificios" in brief
    p = lead.crm_payload("b1")
    assert p["vertical"] == "multifamily" and p["phone"] == "+13053741101" and p["properties_count"] == 2
    h = lodging_seed.to_lead(lodging_seed.candidates("hotel", lodging_db)[0], "hotel")
    assert h.crm_vertical() == "hotel" and "quincenal o mensual" in h.sales_strategy
    assert h.brief().startswith("Ficha: Hotel · 110 habitaciones")


def test_lodging_seed_needs_a_strict_zone(lodging_db):
    object.__setattr__(settings, "service_zips", {})
    assert lodging_seed.candidates("multifamily", lodging_db) == []


def test_lodging_run_never_calls_places(lodging_db, monkeypatch, tmp_path):
    object.__setattr__(settings, "google_places_api_key", "k")
    object.__setattr__(settings, "crm_webhook_secret", None)
    object.__setattr__(settings, "seed_vertical", "hotel")

    def no_places(*a, **k):
        raise AssertionError("Places must not be called for lodging seeds")
    for name in ("_search", "_search_ids", "_details", "find_place"):
        monkeypatch.setattr(google_places, name, no_places)
    monkeypatch.setattr(pipeline.appraiser, "lookup", lambda address: None)
    monkeypatch.setattr(pipeline.geocode, "geocode", lambda address: None)
    monkeypatch.setattr(pipeline.geo, "fetch_profile", lambda lat, lng: {})
    monkeypatch.setattr(pipeline.municipal_signals, "lookup", lambda address, **kw: [])
    monkeypatch.setattr(pipeline.mgmt_domains, "resolve", lambda firm, **kw: None)
    out = pipeline.run(strategy="onsite", limit=5, sources=["lodging"], use_ai=False, use_apollo=False,
                       precheck=False, use_search=False, check_mx=False, out_dir=tmp_path / "out")
    leads = [json.loads(l) for l in (out / "leads.jsonl").read_text().splitlines()]
    assert sorted(l["company_name"] for l in leads) == ["Doral Inn", "Miramar Suites"]
    payload = json.loads((out / "crm_payload.json").read_text())["leads"]
    assert {p["vertical"] for p in payload} == {"hotel"} and all(p["phone"].startswith("+1") for p in payload)
    assert costs.tracker.counts.get("places_text_search", 0) == 0


def test_lodging_kinds_join_the_mix_only_when_enabled(monkeypatch, mb):
    assert "multifamily" not in ar.mix()
    monkeypatch.setenv("REPLENISH_LODGING", "true")
    m = ar.mix()
    assert m["multifamily"] > 0 and m["hotel"] > 0
    assert list(ar.ordered({"condo_onsite": 1, "hotel": 1, "multifamily": 1})) == ["multifamily", "hotel",
                                                                                   "condo_onsite"]
    assert ar.areas_for("hotel") == ["Miami-Dade", "South Broward"]


def test_lodging_inventory_counts_locally(lodging_db, monkeypatch):
    monkeypatch.setattr(dbpr, "connect", lambda path=None: lodging_db)
    assert ar.remaining_inventory(Ledger(), "multifamily") == 2
    assert ar.remaining_inventory(Ledger(), "hotel") == 2


def test_shortfall_of_paid_sources_spills_to_free_ones(monkeypatch, mb):
    from lead_engine import daily, feedback
    monkeypatch.setenv("REPLENISH_LODGING", "true")
    monkeypatch.setenv("REPLENISH_MIX", json.dumps({"condo_onsite": 0.5, "multifamily": 0.5}))
    monkeypatch.setenv("REPLENISH_DEAD_PHONES", "false")
    object.__setattr__(settings, "crm_webhook_secret", "s")
    monkeypatch.setattr(daily, "fetch_health", lambda timeout=20: {"pool_available": 0, "pool_target": 40})
    monkeypatch.setattr(daily, "post_slack", lambda text, url=None: True)
    monkeypatch.setattr(pipeline, "resend_pending", lambda: {"resent": [], "still_pending": []})
    monkeypatch.setattr(feedback, "sync", lambda ledger=None: {"ok": True})
    calls = []

    def fake_slice(kind, area, n, *, commit, budget_left, use_ai=True):
        calls.append((kind, area, n))
        got = 0 if kind == "condo_onsite" else n          # free tier used up: condos give nothing
        return {"kind": kind, "area": area, "quota": n, "batch": "b", "accepted": got, "with_email": 0,
                "inserted": 0, "would_insert": got, "crm_error": None, "counts": {}, "cost_usd": 0.0}
    monkeypatch.setattr(ar, "run_slice", fake_slice)
    s = ar.run(commit=False, slack=False)
    assert calls[0][0] == "multifamily"                          # US$ 0 first
    assert s["accepted"] == s["deficit"] == 60 and any(x.get("spill") for x in s["slices"])


# ── the call ceiling stops the batch, it never consumes buildings ──────────

def test_cap_stops_the_seed_without_marking_buildings(monkeypatch, tmp_path, mb):
    """Regression (2026-11-29): with the free calls used up, buildings were rejected as 'sin teléfono' and
    remembered, so they would never be looked up again. Now the batch stops before them."""
    object.__setattr__(settings, "google_places_api_key", "k")
    object.__setattr__(settings, "places_mode", "search")
    object.__setattr__(settings, "places_reviews", False)
    object.__setattr__(settings, "crm_webhook_secret", None)
    seeds = [Lead(source="dbpr", source_id=f"dbpr:{i}", strategy_kind="onsite", company_name=f"Tower {i}",
                  address=f"{100 + i} Brickell Ave, Miami, FL 33131") for i in range(3)]
    monkeypatch.setattr(pipeline, "_candidates", lambda *a, **k: iter(seeds))
    sent = []
    monkeypatch.setattr(google_places, "find_place", lambda *a, **k: sent.append(a) or None)
    costs.tracker.set_caps({"places_text_search": 0})
    try:
        out = pipeline.run(strategy="onsite", limit=3, sources=["dbpr"], use_ai=False, use_apollo=False,
                           precheck=False, use_search=False, commit=True, remember=True, out_dir=tmp_path / "o")
    finally:
        costs.tracker.set_caps(None)
    report = json.loads((out / "quality_report.json").read_text())
    assert sent == [] and report["stopped_by_places_cap"] is True
    led = Ledger()
    assert not any(led.should_skip(l) for l in seeds)              # nothing consumed: retried next month


def test_cap_stop_never_marks_an_area_exhausted(monkeypatch, mb):
    from lead_engine import daily, feedback
    monkeypatch.setenv("REPLENISH_MIX", json.dumps({"condo_portfolio": 1}))
    monkeypatch.setenv("REPLENISH_DEAD_PHONES", "false")
    monkeypatch.setenv("REPLENISH_FREE_TIER_ONLY", "true")
    object.__setattr__(settings, "google_places_api_key", "k")
    object.__setattr__(settings, "places_mode", "search")
    object.__setattr__(settings, "places_reviews", False)
    object.__setattr__(settings, "crm_webhook_secret", "s")
    monkeypatch.setattr(daily, "fetch_health", lambda timeout=20: {"pool_available": 0, "pool_target": 40})
    monkeypatch.setattr(daily, "post_slack", lambda text, url=None: True)
    monkeypatch.setattr(pipeline, "resend_pending", lambda: {"resent": [], "still_pending": []})
    monkeypatch.setattr(feedback, "sync", lambda ledger=None: {"ok": True})
    ar.add_usage(Ledger(), {"places_text_search": 999})            # one free call left this month
    calls = []

    def fake_slice(kind, area, n, *, commit, budget_left, use_ai=True):
        calls.append(area)
        costs.tracker.add("places_text_search")                     # the last free call goes in this slice
        return {"kind": kind, "area": area, "quota": n, "batch": "b", "accepted": 0, "with_email": 0, "inserted": 0,
                "would_insert": 0, "crm_error": None, "counts": {"places_text_search": 1}, "cost_usd": 0.035,
                "stopped_by_cap": True}
    monkeypatch.setattr(ar, "run_slice", fake_slice)
    s = ar.run(commit=True, slack=False)
    assert calls == ["Miami-Dade"]                                  # the second area is not even started
    assert any("cupo gratis de Places agotado" in a for a in s["alerts"])
    assert ar.next_areas(Ledger(), "condo_portfolio") == ["South Broward", "Miami-Dade"]   # none exhausted


def test_lodging_flag_extends_an_explicit_mix(monkeypatch):
    monkeypatch.setenv("REPLENISH_MIX", json.dumps(ar.DEFAULT_MIX))       # the AWS template sets one
    assert "multifamily" not in ar.mix()
    monkeypatch.setenv("REPLENISH_LODGING", "true")
    m = ar.mix()
    assert m["multifamily"] == ar.LODGING_MIX["multifamily"] and m["condo_onsite"] == ar.DEFAULT_MIX["condo_onsite"]
    monkeypatch.setenv("REPLENISH_MIX", json.dumps({"multifamily": 0.9, "condo_onsite": 0.1}))
    assert ar.mix() == {"multifamily": 0.9, "condo_onsite": 0.1}           # explicit shares win
