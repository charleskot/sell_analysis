"""A per-tick memo for zone price statistics.

Every listing's metrics ask the database for its zone's €/m² — two full
scans of the listings table per flat. With 45.000 listings stored, a sweep
over them took longer than the whole tick was allowed, so the tick was cut
off before it ever reached the steps that send anything: no alert went out
for two days while every source kept bringing flats in.

A zone's prices barely move within a few minutes, so inside a tick each
(city, district) is asked once. The memo is off unless `enable()` is called
— only the tick does — so tests and one-off commands see the database as it
is at each call.
"""
from __future__ import annotations

import time
from typing import Any, Callable

_enabled_until_ttl: float | None = None
_memo: dict[tuple, tuple[float, Any]] = {}
_table: tuple[float, dict, dict] | None = None


def enable(ttl_seconds: float = 600) -> None:
    global _enabled_until_ttl, _table
    _enabled_until_ttl = ttl_seconds
    _memo.clear()
    _table = None


def disable() -> None:
    global _enabled_until_ttl, _table
    _enabled_until_ttl = None
    _memo.clear()
    _table = None


def active() -> bool:
    return _enabled_until_ttl is not None


def prices(city: str, district: str | None = None) -> list[float]:
    """Every stored €/m² of the town, or of the district when given.

    Read in one pass over the table and kept for the memo's lifetime: the
    districts are free text, so a sweep meets hundreds of them, and one scan
    each cost as much as no memo at all.
    """
    global _table
    now = time.monotonic()
    if _table is None or now - _table[0] >= (_enabled_until_ttl or 0):
        from sqlalchemy import select
        from models.db import get_engine
        from models.schema import listings

        by_city: dict = {}
        by_zone: dict = {}
        with get_engine().connect() as conn:
            for c, d, v in conn.execute(select(listings.c.city, listings.c.district,
                                               listings.c.price_per_m2)
                                        .where(listings.c.price_per_m2.isnot(None))):
                by_city.setdefault(c, []).append(v)
                by_zone.setdefault((c, d), []).append(v)
        _table = (now, by_city, by_zone)
    if district is None:
        return _table[1].get(city, [])
    return _table[2].get((city, district), [])


def cached(key: tuple, compute: Callable[[], Any]) -> Any:
    if _enabled_until_ttl is None:
        return compute()
    now = time.monotonic()
    hit = _memo.get(key)
    if hit is not None and now - hit[0] < _enabled_until_ttl:
        return hit[1]
    value = compute()
    _memo[key] = (now, value)
    return value
