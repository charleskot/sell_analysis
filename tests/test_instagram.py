"""Agencies' Instagram posts, read as flats like any other source.

15 December 2026: "las agencias publican cosas que ni siquiera están en
Idealista. Pero es imposible pillarlas."
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import models.db as models_db
import scraper.instagram_apify as ig

POST = {
    "shortCode": "DAbc123", "url": "https://www.instagram.com/p/DAbc123/",
    "ownerUsername": "lacasaagencyclot", "timestamp": "2026-12-15T09:00:00.000Z",
    "caption": "🏡 EXCLUSIVA en El Clot! Piso de 3 hab, 82 m², 3ª planta con ascensor. 335.000 €",
    "displayUrl": "https://cdn/1.jpg", "images": ["https://cdn/1.jpg", "https://cdn/2.jpg"],
}
FACTS = {"es_vivienda_en_venta": True, "vendido_o_reservado": False, "precio_eur": 335000,
         "m2": 82, "habitaciones": 3, "banos": 1, "planta": "3", "ascensor": "si",
         "exterior": "si", "estado": "buen estado", "ocupado_o_alquilado": False,
         "municipio": "barcelona", "barrio": "el clot", "calle": ""}


@pytest.mark.parametrize("caption,ok", [
    (POST["caption"], True),
    ("Pis en venda a Premià de Mar, 90m2", True),
    ("¡VENDIDO! Gracias a nuestros clientes por confiar en nosotros. Piso en el Clot", False),
    ("Piso en alquiler 1.200 €/mes", False),
    ("Feliz Navidad de parte de todo el equipo 🎄", False),
    ("¿Quieres vender? Valoración gratuita de tu piso", False),
])
def test_only_captions_that_may_be_a_sale_are_asked_about(caption, ok):
    assert ig.looks_like_sale(caption) is ok


def test_a_post_becomes_a_listing_in_the_words_the_search_reads():
    raw = ig.from_facts(POST, FACTS)
    assert raw["portal"] == "instagram" and raw["external_id"] == "DAbc123"
    assert raw["price"] == 335000 and raw["area_m2"] == 82 and raw["rooms"] == 3
    assert raw["floor"] == "3ª planta" and raw["city"] == "barcelona" and raw["district"] == "el clot"
    assert "con ascensor" in raw["description"] and "piso exterior" in raw["description"]
    assert raw["photo_urls"] == ["https://cdn/1.jpg", "https://cdn/2.jpg"]
    assert raw["description_complete"] is True


@pytest.mark.parametrize("change", [
    {"es_vivienda_en_venta": False},
    {"vendido_o_reservado": True},
    {"precio_eur": 0},        # "precio por privado": nothing the search can weigh
    {"precio_eur": 1200},     # a rent misread as a price
])
def test_what_is_not_a_flat_for_sale_with_a_price_is_dropped(change):
    assert ig.from_facts(POST, {**FACTS, **change}) is None


def test_occupied_is_written_where_the_screen_reads_it():
    from ingest.email_parsers import _REJECT_RE

    raw = ig.from_facts(POST, {**FACTS, "ocupado_o_alquilado": True})
    assert _REJECT_RE.search(raw["description"])


def test_claude_is_not_asked_about_posts_that_cannot_be_a_sale(monkeypatch):
    asked = []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setattr(ig, "_extractor", SimpleNamespace(enabled=True, facts=lambda i: asked.append(i) or FACTS))
    assert ig.to_raw({**POST, "caption": "Feliz Navidad 🎄"}, {}) is None
    assert ig.to_raw({**POST, "isPinned": True}, {}) is None
    assert not asked
    assert ig.to_raw(POST, {})["price"] == 335000 and len(asked) == 1


def test_each_pass_asks_only_for_posts_since_the_last():
    cfg = {"input": {"username": ["a", "b"]}}
    first = ig.actor_input(cfg, None)
    assert first["onlyPostsNewerThan"] == "2 days" and first["dataDetailLevel"] == "basicData"
    assert ig.actor_input(cfg, "2026-12-15T08:30:00Z")["onlyPostsNewerThan"] == "2026-12-15T08:30:00Z"


@pytest.fixture
def db(tmp_path):
    models_db.init_engine(str(tmp_path / "t.db"))
    models_db.create_all_tables()
    yield models_db
    models_db._engine = None


def test_the_runner_reads_since_the_last_pass_and_alerts_from_the_first(db, monkeypatch):
    from scheduler.jobs import PipelineOrchestrator
    import scraper.idealista_apify as apify

    sent_inputs, ingested = [], []
    monkeypatch.setenv("APIFY_TOKEN", "bueno")
    monkeypatch.setattr(apify, "run", lambda token, inp, **k: sent_inputs.append(inp) or [POST])
    monkeypatch.setattr(ig, "to_raw", lambda item, config: ig.from_facts(item, FACTS))
    o = SimpleNamespace(config={"alerts": {"fresh_hours": 10_000},
                                "apify": {"instagram": {"enabled": True, "seed_first_run": False,
                                                        "input": {"username": ["lacasaagencyclot"]}}}})
    o._run_apify = PipelineOrchestrator._run_apify.__get__(o)
    o._warn_once = lambda *a, **k: None
    o._APIFY_SOURCES = PipelineOrchestrator._APIFY_SOURCES
    o._ingest_listing = lambda raw, stats, ps, alert=True: ingested.append((raw["external_id"], alert))

    last = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
    db.set_telegram_state("apify_instagram_last_run_at", last.isoformat())
    o._run_apify("instagram", force=True)
    assert sent_inputs[0]["onlyPostsNewerThan"] == "2026-12-15T08:30:00Z"
    assert sent_inputs[0]["username"] == ["lacasaagencyclot"] and "maxItems" not in sent_inputs[0]
    assert ingested == [("DAbc123", True)]


def test_only_posts_since_the_last_pass_are_kept():
    old = {**POST, "shortCode": "old", "timestamp": "2026-11-02T10:00:00.000Z"}
    new = {**POST, "shortCode": "new", "timestamp": "2026-12-15T09:10:00.000Z"}
    kept = ig.filter_items([old, new, {**POST, "timestamp": None}], "2026-12-15T08:30:00Z")
    assert [i["shortCode"] for i in kept] == ["new"]


def test_hashtags_are_read_with_no_date_and_filtered_after(db, monkeypatch):
    from scheduler.jobs import PipelineOrchestrator
    import scraper.idealista_apify as apify
    import scraper.instagram_hashtags as tags

    sent_inputs, ingested = [], []
    old = {**POST, "shortCode": "old", "timestamp": "2026-11-02T10:00:00.000Z"}
    new = {**POST, "shortCode": "new", "timestamp": "2026-12-15T09:10:00.000Z"}
    monkeypatch.setenv("APIFY_TOKEN", "bueno")
    monkeypatch.setattr(apify, "run", lambda token, inp, **k: sent_inputs.append((inp, k)) or [old, new])
    monkeypatch.setattr(tags, "to_raw", lambda item, config: ig.from_facts(item, FACTS))
    o = SimpleNamespace(config={"alerts": {"fresh_hours": 10_000},
                                "apify": {"instagram_hashtags": {
                                    "enabled": True, "seed_first_run": False,
                                    "input": {"hashtags": ["#elclot", "pisosbarcelona"]}}}})
    o._run_apify = PipelineOrchestrator._run_apify.__get__(o)
    o._warn_once = lambda *a, **k: None
    o._APIFY_SOURCES = PipelineOrchestrator._APIFY_SOURCES
    o._ingest_listing = lambda raw, stats, ps, alert=True: ingested.append(raw["external_id"])

    db.set_telegram_state("apify_instagram_hashtags_last_run_at",
                          datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc).isoformat())
    o._run_apify("instagram_hashtags", force=True)
    inp, kw = sent_inputs[0]
    assert inp["hashtags"] == ["elclot", "pisosbarcelona"] and "onlyPostsNewerThan" not in inp
    assert kw["actor"] == "apify~instagram-hashtag-scraper"
    assert ingested == ["new"]
