"""Aliseda (a fund's property arm), read directly.

"Podemos agregar los buenos… Sareb, Aliseda, Altamira… de manera segura,
que siempre se actualice, que no haya errores." Of the three, Aliseda
answers a plain request with its results rendered in the page; Sareb
refuses the runner outright and Altamira draws its results in the browser.

Each result card names the flat's state when it is not free: "Alquilado
hasta 03/2031", "Ocupado", "Sin posesión". Those words are carried into the
description, where the bot's usual wording check refuses them. Every page,
cards and adverts alike, also carries a menu offering "inmuebles
alquilados, ocupados, sin posesión" — so an advert is read for its
description block only, never as a whole page, or every flat would be
condemned as occupied.

Cards give the street, not the barri, so a Barcelona flat could never meet
a search that names barris; only whole towns are read.
"""
from __future__ import annotations

import logging
import re
import time
from urllib.parse import urljoin

logger = logging.getLogger(__name__)

BASE = "https://www.alisedainmobiliaria.com"
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
_STATE_WORDS = {
    "alquilado": "inmueble alquilado",
    "ocupado": "inmueble ocupado",
    "sin posesión": "inmueble sin posesión",
    "sin posesion": "inmueble sin posesión",
}


def _number(text: str | None) -> float | None:
    digits = re.sub(r"[^\d]", "", text or "")
    return float(digits) if digits else None


def card_to_listing(card, town: str) -> dict | None:
    link = card.find("a", href=re.compile(r"^/inmueble/"))
    if link is None:
        return None
    ext_id = link["href"].split("/inmueble/")[1].split("#")[0].split("?")[0]
    text = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
    price = card.select_one(".card__price--bold")
    price = _number(price.get_text()) if price else None
    if not ext_id or not price:
        return None
    title_el = card.select_one(".card__title")
    title = re.sub(r"\s+", " ", title_el.get_text(" ", strip=True)) if title_el else ""
    area = re.search(r"Sup\.\s*Total\s*([\d\.]+)\s*m", text)
    rooms = re.search(r"Habit\.\s*(\d+)", text)
    baths = re.search(r"Baños\s*(\d+)", text)
    # The label before the photo counter: "Alquilado hasta 03/2031", "Ocupado"…
    label = text.split(" imagesmode")[0] if " imagesmode" in text else ""
    notes = [phrase for word, phrase in _STATE_WORDS.items() if word in label.lower()]
    if "obra nueva" in label.lower():
        notes.append("obra nueva")
    return {
        "portal": "aliseda", "external_id": ext_id, "url": urljoin(BASE, f"/inmueble/{ext_id}"),
        "title": title or f"Vivienda en {town}", "price": price,
        "area_m2": _number(area.group(1)) if area else None,
        "rooms": int(rooms.group(1)) if rooms else None,
        "bathrooms": int(baths.group(1)) if baths else None,
        "city": town, "district": None, "floor": None,
        "description": " · ".join(dict.fromkeys(notes)) + (f" ({label})" if notes else ""),
        "photo_urls": [img["src"] for img in card.select("img[src]")
                       if img["src"].startswith("http") and "logo" not in img["src"]][:10],
    }


def scrape_town(slug: str, town: str, max_pages: int = 6, pause_s: float = 1.0) -> list[dict]:
    """Every flat Aliseda lists in one town, page by page."""
    import requests
    from bs4 import BeautifulSoup

    out: list[dict] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        url = f"{BASE}/comprar-viviendas/cataluna/barcelona/{slug}" + (f"?page={page}" if page > 1 else "")
        resp = requests.get(url, headers={"User-Agent": _UA, "Accept-Language": "es-ES"}, timeout=30)
        if resp.status_code != 200:
            logger.info(f"Aliseda: {resp.status_code} en {url}")
            break
        cards = BeautifulSoup(resp.text, "lxml").select("article.container-card")
        found = [x for x in (card_to_listing(c, town) for c in cards) if x and x["external_id"] not in seen]
        if not found:
            break
        for x in found:
            seen.add(x["external_id"])
        out.extend(found)
        if len(cards) < 12:
            break
        time.sleep(pause_s)
    return out


def advert_text(url: str | None) -> str | None:
    """The seller's description, or None if the advert could not be read."""
    import requests
    from bs4 import BeautifulSoup

    if not url:
        return None
    try:
        resp = requests.get(url, headers={"User-Agent": _UA, "Accept-Language": "es-ES"}, timeout=30)
    except Exception as e:
        logger.info(f"Aliseda: no pude leer {url[-40:]}: {e}")
        return None
    if resp.status_code != 200:
        return None
    block = BeautifulSoup(resp.text, "lxml").select_one("div.description")
    if block is None:
        return None
    return re.sub(r"\s+", " ", block.get_text(" ", strip=True)).removeprefix("Descripción").strip()
