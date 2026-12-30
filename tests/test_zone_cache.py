"""The tick must finish: zone prices read once, the sweep only over news.

14 December 2026: with 45.000 listings stored, scoring every one of them
asked the database for its zone twice per flat, the tick outran its 20
minutes and was killed before sending — two days without a single alert.
"""
from datetime import datetime, timedelta, timezone

import pytest

import models.db as models_db
from analysis import zone_cache
from analysis.scorer import InvestmentScorer
from scheduler.jobs import zone_market_stats


@pytest.fixture
def db(tmp_path):
    models_db.init_engine(str(tmp_path / "t.db"))
    models_db.create_all_tables()
    yield models_db
    zone_cache.disable()
    models_db._engine = None


def _store(db, uid, price, area, district="el clot", first_seen=None):
    raw = {"portal": "habitaclia", "external_id": uid, "url": f"https://h/{uid}",
           "title": "Piso", "price": price, "area_m2": area, "rooms": 3,
           "city": "barcelona", "district": district}
    if first_seen:
        raw["first_seen_at"] = first_seen
    db.upsert_listing(raw)


def _zone(db):
    for i, (p, a) in enumerate([(300000, 75), (320000, 80), (280000, 70),
                                (350000, 85), (310000, 72), (290000, 71)]):
        _store(db, f"c{i}", p, a)
    _store(db, "s1", 250000, 70, district="sants")


def test_memo_gives_the_same_answers_as_the_database(db):
    _zone(db)
    scorer = InvestmentScorer({})
    plain = (zone_market_stats("barcelona", "el clot"), zone_market_stats("barcelona", "sants"),
             scorer.get_zone_avg_price_per_m2("barcelona", "el clot"),
             scorer.get_zone_avg_price_per_m2("barcelona", None))
    zone_cache.enable()
    memo = (zone_market_stats("barcelona", "el clot"), zone_market_stats("barcelona", "sants"),
            scorer.get_zone_avg_price_per_m2("barcelona", "el clot"),
            scorer.get_zone_avg_price_per_m2("barcelona", None))
    assert memo[0] == plain[0]
    assert memo[1] == plain[1]  # one listing in Sants: falls back to the town
    assert memo[2] == pytest.approx(plain[2])
    assert memo[3] == pytest.approx(plain[3])


def test_off_unless_the_tick_turns_it_on(db):
    _zone(db)
    before = zone_market_stats("barcelona", "el clot")
    _store(db, "c9", 600000, 70)
    assert zone_market_stats("barcelona", "el clot") != before


def test_the_sweep_reads_only_what_is_new(db, monkeypatch):
    from scheduler.jobs import PipelineOrchestrator

    now = datetime.now(timezone.utc)
    _store(db, "old", 300000, 75, first_seen=now - timedelta(days=10))
    _store(db, "new", 310000, 76, first_seen=now - timedelta(hours=2))
    orch = PipelineOrchestrator.__new__(PipelineOrchestrator)
    seen = []
    orch._compute_metrics = lambda l: seen.append(l["external_id"]) or {}
    orch._minimal_metrics = lambda l: {}
    orch.profile_matcher = type("M", (), {"match": lambda self, l, m: [],
                                             "near_miss": lambda self, l, m, z, c=False: []})()
    orch._current_matches(now - timedelta(hours=24))
    assert seen == ["new"]
