"""Every test gets its own state directory (no test can write data/*.db inside the repo) and leaves the
shared settings, valuation rates and Broward switch exactly as it found them (tenant profiles mutate them)."""

import dataclasses

import pytest

from lead_engine import broward, valuation
from lead_engine.config import settings


@pytest.fixture(autouse=True)
def _no_firm_site_crawl(monkeypatch):
    """Plan B looks up the management firm's published phone; tests never crawl real firm sites.
    Email checks never fall back to DNS-over-HTTPS (tests that need it simulate it)."""
    from lead_engine import email_verify, phone_resolver
    monkeypatch.setattr(phone_resolver, "firm_site_phone", lambda domain: None)

    def no_doh(*a, **k):
        raise email_verify._NoDNS("DoH disabled in tests")
    monkeypatch.setattr(email_verify, "_doh", no_doh)
    email_verify.backend.cache_clear()
    email_verify.domain_status.cache_clear()
    yield
    for fn in (email_verify.backend, email_verify.domain_status):     # tests may have replaced them
        getattr(fn, "cache_clear", lambda: None)()


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    saved = {f.name: getattr(settings, f.name) for f in dataclasses.fields(settings)}
    rates = dict(valuation.RATES)
    monkeypatch.delenv("INSPECTORS", raising=False)
    object.__setattr__(settings, "state_db", tmp_path / "state" / "state.db")
    # No test reaches the production CRM (.env's CRM_BASE_URL): an unmocked call fails fast instead.
    object.__setattr__(settings, "crm_base_url", "http://127.0.0.1:9")
    yield
    for k, v in saved.items():
        object.__setattr__(settings, k, v)
    valuation.RATES.clear()
    valuation.RATES.update(rates)
    broward.reset()


# The east-Broward corridor profile MB used until 2026-11-29 (city lists + zip_restrictions, no strict ZIP list).
# The production tenant now uses strict service ZIPs; the corridor feature itself stays supported and tested.
LEGACY_CORRIDOR = {
    "target_cities": {"onsite": ["Miami Beach", "Sunny Isles Beach", "Aventura", "Brickell Miami", "Key Biscayne",
                                 "Bal Harbour", "North Miami Beach", "Hallandale Beach", "Hollywood FL",
                                 "Fort Lauderdale"],
                      "portfolio": ["Miami", "Doral", "Coral Gables", "Aventura", "Fort Lauderdale", "Hialeah"]},
    "zip_restrictions": {"Fort Lauderdale": ["33301", "33304", "33305", "33306", "33308", "33309", "33311", "33312",
                                             "33315", "33316", "33334"],
                         "Hollywood FL": ["33019", "33020", "33021"], "Hallandale Beach": ["33009"]},
    "exclude_zips": ["33325", "33326", "33327", "33330", "33331", "33332"],
    "service_zips": {}, "vertical_exclude_zips": {}, "min_units": 50,
}


@pytest.fixture
def legacy_corridor():
    """mb_softwash with the old city-corridor geography."""
    from lead_engine import tenant

    data = tenant.use("mb_softwash")
    tenant.apply(LEGACY_CORRIDOR)
    return data
