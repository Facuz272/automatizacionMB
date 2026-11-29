"""Service area as an explicit ZIP allowlist (tenant `service_zips`), plus ZIPs excluded per vertical.

The tenant lists the ZIPs it serves per region, as single ZIPs or inclusive ranges:
    "service_zips": {"Miami-Dade": ["33010-33018", "33101-33199", ...], "South Broward": ["33004", ...]}
    "vertical_exclude_zips": {"hotel": ["33109", "33139", ...]}
A lead is in the area only when its 5-digit ZIP is listed (no city-name guessing, so a city that spans the
boundary — Fort Lauderdale, Davie, Pembroke Pines — never lets a northern ZIP through), and its vertical
does not exclude that ZIP. Without `service_zips` the area is not restricted here (older tenants keep their
city lists, `zip_restrictions` and `exclude_zips`).
"""

from __future__ import annotations

import re
from functools import lru_cache

from .config import settings

_ZIP = re.compile(r"\b(3\d{4})(?:-\d{4})?\b")


def expand(items) -> frozenset[str]:
    """["33010-33018", "33039", 33004] → every 5-digit ZIP listed (ranges inclusive)."""
    out: set[str] = set()
    for raw in items or []:
        s = str(raw).strip()
        parts = [p.strip() for p in s.split("-", 1)] if s else []
        if not parts or not all(re.fullmatch(r"\d{5}", p) for p in parts):
            raise ValueError(f"ZIP o rango inválido: {raw!r} (5 dígitos, o 33010-33018)")
        lo, hi = int(parts[0]), int(parts[-1])
        if lo > hi:
            raise ValueError(f"rango invertido: {raw!r}")
        out |= {f"{z:05d}" for z in range(lo, hi + 1)}
    return frozenset(out)


@lru_cache(maxsize=8)
def _regions(key: tuple) -> dict[str, frozenset[str]]:
    return {name: expand(items) for name, items in key}


def _freeze(d: dict | None) -> tuple:
    return tuple(sorted((k, tuple(v or [])) for k, v in (d or {}).items()))


def regions() -> dict[str, frozenset[str]]:
    """{region name: ZIPs} from the tenant (e.g. Miami-Dade, South Broward)."""
    return _regions(_freeze(settings.service_zips))


def service_zips() -> frozenset[str]:
    out: frozenset[str] = frozenset()
    for zips in regions().values():
        out |= zips
    return out


def restricted() -> bool:
    return bool(settings.service_zips)


def excluded_for(vertical: str | None) -> frozenset[str]:
    if not vertical:
        return frozenset()
    return _regions(_freeze(settings.vertical_exclude_zips)).get(vertical, frozenset())


def zip_of(address: str | None) -> str | None:
    """Last Florida-style ZIP in an address ("…, Miami, FL 33130" → "33130")."""
    hits = _ZIP.findall(address or "")
    return hits[-1] if hits else None


def region_of(zip5: str | None) -> str | None:
    z = (zip5 or "")[:5]
    return next((name for name, zips in regions().items() if z in zips), None)


def allowed(zip5: str | None, vertical: str | None = None) -> bool:
    """True when the ZIP is served (and not excluded for this vertical). Unrestricted tenants: always True,
    except for vertical exclusions."""
    z = (zip5 or "")[:5]
    if z and z in excluded_for(vertical):
        return False
    if not restricted():
        return True
    return z in service_zips()


def problem(address: str | None, vertical: str | None = None) -> str | None:
    """Why a lead's address is outside the area (None = fine or unknown ZIP)."""
    z = zip_of(address)
    if not z:
        return None
    if z in excluded_for(vertical):
        return f"ZIP {z} excluido para {vertical}"
    if restricted() and z not in service_zips():
        return f"fuera de la zona de servicio (ZIP {z})"
    return None
