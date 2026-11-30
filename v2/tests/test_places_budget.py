"""Places budget hardening (2026-11-30): Google's Pacific-Time billing month, 0 Places calls whenever nothing is
imported, the free-tier ceiling in every CLI command, CRM-safe verticals, local-first lodging, recurring condo hooks."""

import json
from datetime import datetime, timezone

import pytest

from lead_engine import auto_replenish as ar
from lead_engine import costs, places_budget, tenant
from lead_engine.collectors import google_places, lodging_seed
from lead_engine.config import settings
from lead_engine.models import Lead
from lead_engine.state import Ledger
from lead_engine.verticals import CRM_VERTICALS, crm_key


# ── 1. billing month in Pacific Time ────────────────────────────────────────

@pytest.mark.parametrize("utc,month", [
    ("2026-12-01T00:00:00", "2026-11"),        # 19:00 ET on Nov 30: still November for Google
    ("2026-12-01T07:59:59", "2026-11"),        # 02:59 ET / 23:59 PT
    ("2026-12-01T08:00:00", "2026-12"),        # 03:00 ET = 00:00 PT: December starts
    ("2027-07-01T06:59:59", "2027-06"),        # daylight saving time: PT = UTC-7
    ("2027-07-01T07:00:00", "2027-07"),
])
def test_month_key_follows_googles_pacific_billing_month(utc, month):
    now = datetime.fromisoformat(utc).replace(tzinfo=timezone.utc)
    assert places_budget.month_key(now) == month == ar.month_key(now)


def test_the_evening_of_the_last_day_still_sees_the_used_free_calls():
    led = Ledger()
    places_budget.add_usage(led, {"places_text_search": 1000}, month="2026-11")
    object.__setattr__(settings, "places_mode", "search")
    object.__setattr__(settings, "places_reviews", False)
    evening = datetime(2026, 12, 1, 2, 30, tzinfo=timezone.utc)       # 21:30 ET on Nov 30
    assert places_budget.free_tier_caps(led, evening)["places_text_search"] == 0   # UTC would have said 1,000
    morning = datetime(2026, 12, 1, 8, 5, tzinfo=timezone.utc)        # 03:05 ET on Dec 1
    assert places_budget.free_tier_caps(led, morning)["places_text_search"] == 1000


# ── 2. dry runs never reach Google; the free-tier ceiling in every command ──

def test_no_import_means_zero_places_calls_of_any_kind(monkeypatch):
    caps = places_budget.caps_for(Ledger(), commit=False)
    assert caps == {k: 0 for k in places_budget.ALL_PLACES_KEYS} and caps["places_text_search_ids"] == 0
    monkeypatch.setenv("PLACES_IN_DRY_RUN", "true")                    # explicit opt-in for a paid rehearsal
    monkeypatch.delenv("REPLENISH_FREE_TIER_ONLY", raising=False)
    assert places_budget.caps_for(Ledger(), commit=False) == {}


def test_commit_with_free_tier_only_gets_the_free_calls_left(monkeypatch):
    monkeypatch.setenv("REPLENISH_FREE_TIER_ONLY", "true")
    object.__setattr__(settings, "places_mode", "search")
    object.__setattr__(settings, "places_reviews", False)
    led = Ledger()
    places_budget.add_usage(led, {"places_text_search": 900})
    caps = places_budget.caps_for(led, commit=True)
    assert caps["places_text_search"] == 100 and caps["places_details_enterprise"] == 0
    monkeypatch.delenv("REPLENISH_FREE_TIER_ONLY")
    assert places_budget.caps_for(led, commit=True) == {}


def test_run_guarded_refuses_requests_and_records_usage(monkeypatch):
    object.__setattr__(settings, "google_places_api_key", "k")
    object.__setattr__(settings, "places_mode", "search")
    sent = []
    monkeypatch.setattr(google_places.requests, "post", lambda *a, **k: sent.append(1))

    def job():
        with pytest.raises(google_places.PlacesError):
            google_places._search("q", None, with_reviews=False)
        with pytest.raises(google_places.PlacesError):
            google_places._search_ids("q")
        costs.tracker.add("claude_input_token", 10)
        return "ok"
    led = Ledger()
    assert places_budget.run_guarded(job, commit=False, ledger=led) == "ok"
    assert sent == [] and costs.tracker.caps == {}                       # ceilings cleared afterwards
    assert places_budget.usage_this_month(led) == {"claude_input_token": 10}


@pytest.mark.parametrize("argv,commit", [
    (["run", "--seed", "dbpr", "--dry-run"], False),
    (["run", "--seed", "dbpr"], False),
    (["run", "--seed", "dbpr", "--commit"], True),
    (["daily", "--no-slack"], False),
    (["backfill-crm"], False),
])
def test_every_places_command_runs_under_the_ceilings(monkeypatch, argv, commit):
    from lead_engine import __main__ as cli
    seen = {}
    monkeypatch.setenv("REPLENISH_FREE_TIER_ONLY", "true")
    monkeypatch.setattr(cli, "_dispatch", lambda args: seen.update(costs.tracker.caps) or 0)
    assert cli.main(argv) == 0
    if commit:
        assert seen.get("places_details_enterprise") == 0 and "places_text_search_ids" not in seen
    else:
        assert seen == places_budget.dry_run_caps()
    assert costs.tracker.caps == {}


def test_auto_replenish_dry_run_spends_no_free_calls(monkeypatch):
    from lead_engine import daily, feedback, pipeline
    tenant.use("mb_softwash")
    monkeypatch.setenv("REPLENISH_FREE_TIER_ONLY", "true")
    monkeypatch.setenv("REPLENISH_MIX", json.dumps({"condo_onsite": 1}))
    monkeypatch.setenv("REPLENISH_DEAD_PHONES", "false")
    object.__setattr__(settings, "google_places_api_key", "k")
    object.__setattr__(settings, "places_mode", "search")
    object.__setattr__(settings, "places_reviews", False)
    object.__setattr__(settings, "crm_webhook_secret", "s")
    monkeypatch.setattr(daily, "fetch_health", lambda timeout=20: {"pool_available": 0, "pool_target": 40})
    monkeypatch.setattr(daily, "post_slack", lambda text, url=None: True)
    monkeypatch.setattr(pipeline, "resend_pending", lambda: {"resent": [], "still_pending": []})
    monkeypatch.setattr(feedback, "sync", lambda ledger=None: {"ok": True})
    monkeypatch.setattr(ar, "run_slice", lambda *a, **k: pytest.fail("a dry run never starts a paid slice"))
    s = ar.run(commit=False, slack=False)
    assert any("dry run sin búsquedas de Places" in a for a in s["alerts"])
    assert places_budget.usage_this_month(Ledger()).get("places_text_search", 0) == 0


# ── 3. verticals the CRM accepts ────────────────────────────────────────────

CRM_CHECK = ("condo", "cab_firm", "multifamily", "hotel", "plaza", "hoa", "restaurant", "food_retail", "gas_station",
             "school_daycare", "clinic", "industrial", "other")   # mbguiaclientes 0081 leads_vertical_check


def test_engine_verticals_map_onto_the_crm_check():
    assert CRM_VERTICALS == CRM_CHECK
    assert crm_key("commercial") == "other" and crm_key("community") == "condo" and crm_key("weird") == "other"
    lead = Lead(source="pa", source_id="pa:1", strategy_kind="onsite", company_name="Office Tower", vertical="commercial")
    assert lead.crm_payload("b")["vertical"] == "other"
    lead.evidence["crm_vertical"] = "commercial"
    assert lead.crm_vertical() == "other"
    for v in ("community", "plaza", "commercial", "clinic"):
        assert Lead(source="x", source_id="x", strategy_kind="onsite", company_name="X", vertical=v).crm_vertical() in CRM_CHECK


# ── 4. lodging: local phones first, multi-building first, phone + SMS ───────

def _row(lic, rank, name, zipc, phone, units):
    return {"License Number": lic, "Rank Code": rank, "Licensee Name": name, "Business Name": name, "Mailing Name": "",
            "Location Street Address": f"{lic[-1]}00 NW 7 ST", "Location City": "MIAMI", "Location Zip Code": zipc,
            "Location County": "Dade", "Primary Phone Number": phone, "Number of Seats or Rental Units": str(units),
            "Primary Status Code": "20"}


def test_local_phones_first_then_more_buildings():
    from lead_engine import dbpr, lodging
    tenant.use("mb_softwash")
    conn = dbpr.connect()
    lodging.load_rows(conn, [
        _row("A1", "NAPT", "CHICAGO OWNER ONE", "33125", "3124561201", 300),   # out of area, 3 buildings
        _row("A2", "NAPT", "CHICAGO OWNER TWO", "33126", "3124561201", 200),
        _row("A3", "NAPT", "CHICAGO OWNER TRE", "33127", "3124561201", 100),
        _row("B1", "NAPT", "LOCAL SINGLE", "33135", "3053741301", 40),         # local, 1 building
        _row("C1", "NAPT", "LOCAL PAIR ONE", "33142", "7865551302", 30),       # local, 2 buildings
        _row("C2", "NAPT", "LOCAL PAIR TWO", "33144", "7865551302", 30),
    ])
    order = [g["main"]["license_number"] for g in lodging_seed.candidates("multifamily", conn)]
    assert order == ["C1", "B1", "A1"]
    groups = lodging_seed.candidates("multifamily", conn)
    local, corporate = lodging_seed.to_lead(groups[0], "multifamily"), lodging_seed.to_lead(groups[2], "multifamily")
    assert lodging_seed.CHANNEL_NOTE in local.brief() and "Teléfono + SMS (sin email en padrón)" in local.brief()
    assert "fuera del área" in corporate.brief() and "fuera del área" not in local.brief()


# ── 5. condo hooks sell the recurring plan ──────────────────────────────────

def test_condo_hooks_are_recurring_without_board_or_recertification():
    from lead_engine import appraiser
    from lead_engine.qualify import default_hook, detect_pain
    from datetime import date
    for kw in ({}, {"management_company": "Castle Group"}, {"strategy_kind": "portfolio"}):
        lead = Lead(source="dbpr", source_id="d", strategy_kind=kw.pop("strategy_kind", "onsite"), company_name="Bay Tower",
                    vertical="community", municipal=[appraiser.milestone_signal(1985, 20, True, today=date(2026, 11, 8))],
                    **kw)
        detect_pain(lead)
        hook = default_hook(lead)
        assert "recurrente (mensual o bimensual)" in hook
        for old in ("Milestone", "recertific", "junta", "presupuesto", "inspección gratis"):
            assert old not in hook, (old, hook)
