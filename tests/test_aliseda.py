"""Aliseda read directly: cards, the state each card states, the advert's own words."""
from types import SimpleNamespace

from bs4 import BeautifulSoup

from ingest.email_parsers import _REJECT_RE
from scraper.aliseda import advert_text, card_to_listing


def card(label=""):
    html = f'''<article class="container-card"><a class="card" href="/inmueble/ant00030680403">
      <span>{label} imagesmode 1/24</span>
      <span class="card__title"><b>Piso</b> en calle Pilar, Premià de Mar, Barcelona</span>
      <span>Sup. Total 94 m²</span><span>Habit. 3</span><span>Baños 1</span>
      <div class="card__price"><span class="card__price--bold">310.000&nbsp;€</span></div></a>
      <a href="/inmueble/ant00030680403#visit-calendar">Agendar</a></article>'''
    return BeautifulSoup(html, "lxml").select_one("article")


def test_a_free_flat_reads_as_one():
    flat = card_to_listing(card(), "premia de mar")
    assert flat["external_id"] == "ant00030680403"
    assert flat["url"] == "https://www.alisedainmobiliaria.com/inmueble/ant00030680403"
    assert (flat["price"], flat["area_m2"], flat["rooms"], flat["bathrooms"]) == (310000.0, 94.0, 3, 1)
    assert flat["city"] == "premia de mar" and flat["description"] == ""
    assert flat["title"] == "Piso en calle Pilar, Premià de Mar, Barcelona"


def test_tenanted_occupied_or_without_possession_is_refused():
    for label in ("Alquilado hasta 03/2031", "Ocupado", "Sin posesión"):
        flat = card_to_listing(card(label), "premia de mar")
        assert _REJECT_RE.search(flat["description"]), label


def test_the_menu_on_every_page_does_not_condemn_a_free_flat(monkeypatch):
    page = ('<nav>Descubre todos los inmuebles alquilados, ocupados, sin posesión</nav>'
            '<div class="description">Descripción Vivienda luminosa en Premià de Mar, exterior, '
            'con ascensor y para entrar a vivir.</div>')
    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: SimpleNamespace(status_code=200, text=page))
    text = advert_text("https://www.alisedainmobiliaria.com/inmueble/x")
    assert text.startswith("Vivienda luminosa") and not _REJECT_RE.search(text)
