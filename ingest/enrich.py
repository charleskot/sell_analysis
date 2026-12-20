"""Read a listing's own page to recover what the alert email left out.

Alert emails are summaries. Many carry price, m² and rooms and nothing
else — 58% of listings never state their condition — so a flat advertised
as "para reformar" arrives looking identical to one ready to move into.
That single missing word is worth tens of thousands of euros in works the
bank will not lend for.

This runs only for listings that already matched a profile: a handful a
day, not the whole feed. Failure is expected and harmless — Idealista and
Fotocasa refuse datacenter IPs, so their pages stay unreadable from a
scheduled runner, and the listing simply keeps its "condition unknown"
flag rather than gaining a false one.
"""
import logging
import re

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 20

# A real browser's headers. Not evasion — these portals serve a different
# page to clients that look automated, and the goal is the page a buyer sees.
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,ca;q=0.8",
}

# Where each portal keeps the descriptive text, tried after the meta tag.
# Ordered most to least specific — a loose selector matches the page's
# advice sidebar, which is identical on every listing and mentions nothing
# about the flat.
_DESCRIPTION_SELECTORS = [
    ".desctext", ".primer-bloque",                          # Habitaclia
    ".detail-description", ".comment", "#details",          # Idealista
    ".fc-detail-text", "[class*='DetailDescription']",      # Fotocasa
    ".description__content",                                # Pisos.com
    "[itemprop='description']",
]

_MAX_CHARS = 4000


def fetch_page_text_direct(url: str) -> str | None:
    """The advert page's visible text, read straight from the portal.

    Habitaclia answers the runner with the whole page, and its advert text
    is in it. On 20 December the public reader below started answering 401
    to every request; for four hours every Habitaclia flat was held as
    unreadable although the page itself was there all along. So the page is
    asked for first, and the reader is only the fallback for the portals
    that refuse the runner (Idealista, Fotocasa).

    Like the reader's text, this includes the portal's own navigation, so it
    is used only to scan for disqualifying wording and for the header's
    barri and floor, never as the flat's description.
    """
    if not url or not url.startswith("http"):
        return None
    try:
        import requests
        from bs4 import BeautifulSoup
    except ImportError:
        return None
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=TIMEOUT_SECONDS,
                            allow_redirects=True, proxies=_proxies())
    except Exception as e:
        logger.info(f"enrich: lectura directa falló para {url[:60]}: {e}")
        return None
    # A refusal, or an anti-bot interstitial served as a small 200
    if resp.status_code != 200 or len(resp.text) < 20_000:
        logger.info(f"enrich: lectura directa {resp.status_code}, {len(resp.text)} bytes")
        return None
    try:
        soup = BeautifulSoup(resp.text, "lxml")
    except Exception:
        return None
    for tag in soup(["script", "style", "noscript", "template", "svg"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    # A page built in the browser carries almost no text in its HTML: that
    # is not the advert, and the reader may still manage it
    if len(text) < 1_000:
        logger.info(f"enrich: lectura directa sin texto ({len(text)} caracteres)")
        return None
    return text[:20_000]


def fetch_page_text_fallback(url: str) -> str | None:
    """Read a listing page: straight from the portal, else through the
    public r.jina.ai reader.

    Habitaclia, Idealista and Fotocasa refuse the runner's address, so the
    advert that says "NO SE PUEDE VISITAR" in capitals was unreadable and
    occupied flats kept reaching the user marked merely as suspicious. The
    reader fetches from its own infrastructure and returns plain text.

    Used ONLY to scan for disqualifying wording. The text includes the
    portal's own navigation — which contains phrases like "Obra nueva" — so
    treating it as the flat's description would fabricate a condition the
    seller never stated.
    """
    if not url or not url.startswith("http"):
        return None
    direct = fetch_page_text_direct(url)
    if direct:
        return direct
    import time

    import requests

    # The reader rate-limits by IP and GitHub runners share theirs, so a
    # sweep of twenty listings back-to-back gets refused halfway through.
    # Pace the calls and retry once: a second request a few seconds later
    # usually lands in the next window. An audit found 19 of 34 sent cards
    # were occupied — every one readable — because refusals were silent.
    for attempt in (1, 2):
        _pace()
        try:
            resp = requests.get(f"https://r.jina.ai/{url}", timeout=45,
                                headers={"X-Return-Format": "text"})
        except Exception as e:
            logger.warning(f"enrich: fallback reader intento {attempt} falló "
                           f"para {url[:60]}: {e}")
            resp = None
        if resp is not None and resp.status_code == 200 and len(resp.text) >= 500:
            return resp.text[:20_000]
        if resp is not None:
            logger.warning(f"enrich: fallback reader intento {attempt} → "
                           f"{resp.status_code}, {len(resp.text)} bytes")
        if attempt == 1:
            time.sleep(6)
    return None


_LAST_READER_CALL = [0.0]


def _pace(min_gap_s: float = 3.5) -> None:
    """Keep reader calls under its per-IP rate limit."""
    import time

    wait = _LAST_READER_CALL[0] + min_gap_s - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _LAST_READER_CALL[0] = time.monotonic()


def _proxies() -> dict | None:
    """Route through a residential proxy when one is configured.

    This is the one request in the whole bot that a portal actively refuses.
    Idealista and Fotocasa answer 403 to a datacenter address, so the flats
    they list can never have their condition checked, and an investment
    profile that insists on checking then matches nothing at all.

    Unset by default: without SCRAPER_PROXY the behaviour is exactly what it
    was. A proxy is not a promise either — these portals fingerprint more
    than the address — but it is the part we can control.
    """
    import os

    proxy = os.environ.get("SCRAPER_PROXY", "").strip()
    return {"http": proxy, "https": proxy} if proxy else None


def fetch_description(url: str) -> str | None:
    """Return the listing's description text, or None if unreachable.

    None means "could not read", never "the flat has no description" — the
    caller must keep treating condition as unknown in that case.
    """
    if not url or not url.startswith("http"):
        return None

    try:
        import requests
        from bs4 import BeautifulSoup
    except ImportError as e:
        logger.warning(f"enrich: missing dependency ({e})")
        return None

    try:
        resp = requests.get(url, headers=_HEADERS, timeout=TIMEOUT_SECONDS,
                            allow_redirects=True, proxies=_proxies())
    except Exception as e:
        logger.info(f"enrich: request failed for {url[:60]}: {e}")
        return None

    if resp.status_code != 200:
        # 403/405 is the portal refusing this IP, not a broken listing
        logger.info(f"enrich: {resp.status_code} from {url[:60]}")
        return None

    # An anti-bot interstitial returns 200 with a tiny body
    if len(resp.text) < 20_000:
        logger.info(f"enrich: page too small ({len(resp.text)}b), probably a block page")
        return None

    try:
        soup = BeautifulSoup(resp.text, "lxml")
    except Exception as e:
        logger.info(f"enrich: parse failed: {e}")
        return None

    # The meta description is tried first and works across portals: every one
    # of them fills it from the advert itself. It is also immune to layout
    # changes, unlike a CSS selector, and short enough to carry no furniture.
    # Pisos.com's meta description is a generic line; its advert text is here
    own = soup.select_one(".description__content")
    if own and len(own.get_text(strip=True)) > 80:
        return re.sub(r"\s+", " ", own.get_text(" ", strip=True))[:_MAX_CHARS]
    # Habitaclia's redesign (December 2026) dropped .desctext; the advert is
    # now the one pre-wrapped paragraph in <main>, and its meta description
    # is only "… Consulta los detalles en habitaclia."
    if "habitaclia." in url:
        own = soup.select_one("main p.whitespace-pre-wrap")
        if own and len(own.get_text(strip=True)) > 40:
            return re.sub(r"\s+", " ", own.get_text(" ", strip=True))[:_MAX_CHARS]

    meta = soup.find("meta", attrs={"name": "description"})
    if meta and meta.get("content") and len(meta["content"]) > 60:
        return re.sub(r"\s+", " ", meta["content"])[:_MAX_CHARS]

    for selector in _DESCRIPTION_SELECTORS:
        for el in soup.select(selector):
            text = el.get_text(" ", strip=True)
            if len(text) > 80:
                return re.sub(r"\s+", " ", text)[:_MAX_CHARS]

    logger.info(f"enrich: no description found in {url[:60]}")
    return None


def final_url(url: str | None) -> str | None:
    """Where a link actually lands, without its tracking query.

    Alert emails link through redirects: Habitaclia's
    "/i37637000027523/…/alertas/email/….htm" answers with three 301s before
    reaching "/comprar/…/<uuid>/d". The public reader, given the email link,
    returns a 288-byte stub, so an Esplugues flat whose page says "inmueble
    alquilado. No es posible coordinar visitas al interior" went out as
    unread-and-clean. Given the landing page, the same reader returns the
    whole advert.
    """
    if not url:
        return None
    try:
        import requests

        resp = requests.get(url, headers=_HEADERS, timeout=TIMEOUT_SECONDS,
                            allow_redirects=True, proxies=_proxies(), stream=True)
        landed = resp.url
        resp.close()
        return landed.split("?")[0] if landed else None
    except Exception as e:
        logger.info(f"enrich: no pude seguir la redirección de {url[:60]}: {e}")
        return None


# Fotocasa's advert header, set apart by a blank line from the town under it:
#   "Piso en venta en Carrer D'antonio Machado, 10, Canyelles\n\nBarcelona Capital"
#   "Piso en venta en La Prosperitat\n\nBarcelona Capital"
# The barri is the last comma part. The footer's "Pisos en venta en Madrid"
# links run on without blank lines, so they never match.
_HEADER_PLACE_RE = re.compile(r"(?m)^[^\n]{2,40}? en venta en ([^\n]+)\n\n[^\n]+\n")
# The line above that header is the floor: "2ª Planta", "Bajo", "Sótano".
_HEADER_FLOOR_RE = re.compile(r"(?m)^([^\n]{1,20})\n[^\n]{2,40}? en venta en [^\n]+\n\n[^\n]+\n")
_FLOOR_WORD_RE = re.compile(r"planta|bajo|entresuelo|principal|[áa]tico|s[óo]tano", re.I)


def district_from_page(text: str | None) -> str | None:
    """The barri an advert page names in its header, or None.

    Fotocasa's alert emails give only the street, "Carrer d'Antonio Machado
    10, Barcelona", and a street is no barri: every Fotocasa flat in
    Barcelona failed the zone check, wherever it was. The advert itself says
    "…, Canyelles" right under the price.
    """
    if not text:
        return None
    m = _HEADER_PLACE_RE.search(text)
    if not m:
        return None
    barri = m.group(1).rsplit(",", 1)[-1].strip(" .")
    if not barri or barri.isdigit():
        return None
    return barri


def floor_from_page(text: str | None) -> str | None:
    """The floor an advert page states above its header, or None.

    Fotocasa's emails leave the floor out, and without it a basement in
    Vilapicina passed as a flat of unknown floor.
    """
    if not text:
        return None
    m = _HEADER_FLOOR_RE.search(text)
    if not m or not _FLOOR_WORD_RE.search(m.group(1)):
        return None
    return m.group(1).strip()


def area_from_page_title(url: str | None) -> float | None:
    """The m² a bank's advert states in its page title, when the alert left
    them out: Servihabitat's emails carry only price and street, and its
    pages open with "Vivienda, Piso de 76 m² en venta, Sant Boi…"."""
    if not url:
        return None
    try:
        import requests

        resp = requests.get(url, headers=_HEADERS, timeout=TIMEOUT_SECONDS, proxies=_proxies())
    except Exception as e:
        logger.info(f"enrich: request failed for {url[:60]}: {e}")
        return None
    found = re.search(r"<title>[^<]*?\b(\d{2,4})\s*m(?:²|2)", resp.text or "", re.I)
    return float(found.group(1)) if found else None
