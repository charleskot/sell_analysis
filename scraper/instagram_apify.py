"""Agencies' Instagram posts, read through Apify.

"Las agencias publican cosas que ni siquiera están en Idealista. Pero es
imposible pillarlas." Each agency posts on its own account and there is no
account that gathers them, so the bot reads a list of agencies working in
his zones (config `apify.instagram.input.username`), only their posts newer
than the last pass — the actor bills per post, about 0,0017 $.

A post is not an advert: the price, the m² and the barri are as often in
the picture as in the caption, and plenty of posts are not flats for sale at
all. A caption that cannot be a sale is skipped without asking; the rest go
to Claude with their first photos, which answers in a fixed shape. What
comes back is written into the listing in the words the profile and the
occupation screen already read, so an Instagram flat goes through the same
search, the same judge and the same duplicate guard as any other.

Only public posts are read, through Apify; stories need a login and are
not read.
"""
from __future__ import annotations

import json
import logging
import os
import re

logger = logging.getLogger(__name__)

ACTOR = "apify~instagram-post-scraper"
NEEDS_CONFIG = True

# Words that make a caption worth a question; any one of them is enough
_SALE_RE = re.compile(
    r"\bventa\b|\bvende\b|\bvendo\b|\ben\s+venda\b|\bes\s+ven\b|\bvenda\b|exclusiva|"
    r"€|\beur\b|\d\s*m2|\d\s*m²|\bm2\b|\bhab\b|habitaci|dormitori|\bpiso\b|\bpis\b|"
    r"[aà]tic|ático|d[uú]plex|\bcasa\b|\bplanta\b",
    re.I)
# And words that rule it out: let, already sold, or the agency talking about itself
_NOT_SALE_RE = re.compile(
    r"alquiler|lloguer|\balquila|\bes\s+llog|\brent\b|vendid[oa]|\bvenut|"
    r"reservad[oa]|\breservat|\bsold\b|compramos tu|valoraci[oó]n gratu|"
    r"buscamos pisos|necesitamos pisos|estamos contratando",
    re.I)

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "es_vivienda_en_venta": {"type": "boolean"},
        "vendido_o_reservado": {"type": "boolean"},
        "precio_eur": {"type": "integer"},
        "m2": {"type": "integer"},
        "habitaciones": {"type": "integer"},
        "banos": {"type": "integer"},
        "planta": {"type": "string"},
        "ascensor": {"type": "string", "enum": ["si", "no", "desconocido"]},
        "exterior": {"type": "string", "enum": ["si", "no", "desconocido"]},
        "estado": {"type": "string",
                   "enum": ["obra nueva", "reformado", "buen estado", "a reformar", "desconocido"]},
        "ocupado_o_alquilado": {"type": "boolean"},
        "municipio": {"type": "string"},
        "barrio": {"type": "string"},
        "calle": {"type": "string"},
    },
    "required": ["es_vivienda_en_venta", "vendido_o_reservado", "precio_eur", "m2",
                 "habitaciones", "banos", "planta", "ascensor", "exterior", "estado",
                 "ocupado_o_alquilado", "municipio", "barrio", "calle"],
    "additionalProperties": False,
}

SYSTEM = (
    "Lees publicaciones de Instagram de agencias inmobiliarias de Barcelona y el "
    "Maresme y sacas los datos del piso anunciado. Mira el texto y las imágenes: "
    "muchas agencias ponen el precio, los m², las habitaciones o el barrio sobre la "
    "foto. Responde solo con lo que se lee o se ve con claridad; lo que no esté, "
    "0 en los números y cadena vacía en los textos. No inventes ni estimes.\n"
    "- es_vivienda_en_venta: true solo si anuncia UNA vivienda concreta en venta "
    "(no alquiler, no locales, parkings ni oficinas, no publicaciones sobre la agencia, "
    "consejos o equipo, no obra nueva con muchas viviendas sin datos de una).\n"
    "- vendido_o_reservado: true si dice vendido, venut, reservado o reservat.\n"
    "- planta: 'bajo', 'entresuelo', 'principal', 'atico' o el número de planta "
    "('1', '2', '3'…); vacío si no se dice.\n"
    "- municipio: el municipio en minúsculas, por ejemplo 'barcelona', 'el masnou', "
    "'premia de mar', 'badalona'.\n"
    "- barrio: el barrio oficial en minúsculas si se dice o se deduce sin duda de la "
    "calle o la ubicación, por ejemplo 'el clot', 'el camp de l arpa del clot', "
    "'la sagrera', 'navas', 'el congres i els indians', 'sant andreu', 'el baix "
    "guinardo', 'el guinardo', 'sagrada familia'. Vacío si no se sabe.\n"
    "- ocupado_o_alquilado: true si dice ocupado, con inquilino, alquilado, nuda "
    "propiedad, subasta o sin posesión."
)


def looks_like_sale(caption: str) -> bool:
    """Whether a caption may be a flat for sale — the cheap check before asking."""
    text = caption or ""
    return bool(_SALE_RE.search(text)) and not _NOT_SALE_RE.search(text)


def photos(item: dict, limit: int = 30) -> list[str]:
    urls = list(item.get("images") or [])
    for child in item.get("childPosts") or []:
        if isinstance(child, dict) and child.get("displayUrl"):
            urls.append(child["displayUrl"])
    if item.get("displayUrl"):
        urls.insert(0, item["displayUrl"])
    seen, out = set(), []
    for u in urls:
        if isinstance(u, str) and u.startswith("http") and u not in seen:
            seen.add(u)
            out.append(u)
    return out[:limit]


class Extractor:
    """Asks Claude for the flat's facts, a few cents' worth per post at most."""

    def __init__(self, config: dict):
        juez = config.get("juez") or {}
        ig = ((config.get("apify") or {}).get("instagram") or {})
        self.model = ig.get("model") or juez.get("model", "claude-opus-5-5")
        self.max_photos = ig.get("max_photos", 3)
        self.photo_px = ig.get("photo_px", 1000)
        self._client = None

    @property
    def enabled(self) -> bool:
        return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())

    def _api(self):
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic(timeout=120, max_retries=1)
        return self._client

    def facts(self, item: dict) -> dict | None:
        from analysis.taste_judge import _image_block

        blocks = [b for b in (_image_block(u, self.photo_px)
                              for u in photos(item, self.max_photos)) if b]
        text = (f"Cuenta: @{item.get('ownerUsername') or '?'}"
                f" ({item.get('ownerFullName') or ''})\n"
                f"Ubicación etiquetada: {item.get('locationName') or '—'}\n"
                f"Imágenes adjuntas: {len(blocks)}\n\n"
                f"Texto de la publicación:\n{(item.get('caption') or '').strip()[:4000]}")
        response = self._api().messages.create(
            model=self.model,
            max_tokens=4000,
            system=SYSTEM,
            messages=[{"role": "user", "content": blocks + [{"type": "text", "text": text}]}],
            output_config={"effort": "low",
                           "format": {"type": "json_schema", "schema": EXTRACT_SCHEMA}},
        )
        if response.stop_reason in ("refusal", "max_tokens"):
            logger.warning(f"Instagram: respuesta incompleta ({response.stop_reason})")
            return None
        body = next((b.text for b in response.content if b.type == "text"), "")
        return json.loads(body)


_extractor: Extractor | None = None


def _floor(planta: str) -> str | None:
    p = (planta or "").strip().lower()
    if not p:
        return None
    if p.isdigit():
        return f"{p}ª planta"
    if p.startswith("at") or p.startswith("àt") or p.startswith("át"):
        return "ático"
    if p in ("bajo", "baja", "planta baja"):
        return "bajo"
    return p


def from_facts(item: dict, f: dict) -> dict | None:
    """A post and what Claude read in it, as a listing — or None if it is not one."""
    code = item.get("shortCode") or item.get("id")
    if not code or not f.get("es_vivienda_en_venta") or f.get("vendido_o_reservado"):
        return None
    price = f.get("precio_eur") or 0
    if price < 20_000:
        # No price, or a monthly rent misread: nothing the search can weigh
        return None
    facts = []
    if f.get("ascensor") == "si":
        facts.append("con ascensor")
    elif f.get("ascensor") == "no":
        facts.append("sin ascensor")
    if f.get("exterior") == "si":
        facts.append("piso exterior")
    elif f.get("exterior") == "no":
        facts.append("piso interior")
    estado = f.get("estado")
    if estado == "a reformar":
        facts.append("para reformar")
    elif estado in ("buen estado", "reformado", "obra nueva"):
        facts.append(estado)
    if f.get("ocupado_o_alquilado"):
        facts.append("ocupado")

    city = (f.get("municipio") or "").strip().lower() or "desconocido"
    district = (f.get("barrio") or "").strip().lower() or None
    owner = item.get("ownerUsername") or "?"
    where = ", ".join(p.title() for p in (f.get("calle"), district, city if city != "desconocido" else "")
                      if p)
    caption = (item.get("caption") or "").strip()
    return {
        "portal": "instagram",
        "external_id": str(code),
        "url": item.get("url") or f"https://www.instagram.com/p/{code}/",
        "title": f"Instagram @{owner}: piso en venta" + (f" en {where}" if where else ""),
        "price": float(price),
        "area_m2": float(f["m2"]) if f.get("m2") else None,
        "rooms": f.get("habitaciones") or None,
        "bathrooms": f.get("banos") or None,
        "floor": _floor(f.get("planta")),
        "city": city,
        "district": district,
        "description": (" · ".join(facts) + "\n" + caption).strip(),
        "photo_urls": photos(item),
        "published_at": item.get("timestamp"),
        # The caption is all the advert there is: no page to read behind it
        "description_complete": True,
    }


def to_raw(item: dict, config: dict) -> dict | None:
    """One post into the listing shape every source shares, or None."""
    global _extractor
    if item.get("error") or item.get("isPinned"):
        return None
    if not looks_like_sale(item.get("caption") or ""):
        return None
    if _extractor is None:
        _extractor = Extractor(config)
    if not _extractor.enabled:
        return None
    try:
        f = _extractor.facts(item)
    except Exception as e:
        logger.warning(f"Instagram: no pude leer {item.get('url')}: {type(e).__name__}: {e}")
        return None
    if not f:
        return None
    raw = from_facts(item, f)
    if raw:
        logger.info(f"Instagram @{item.get('ownerUsername')}: {raw['price']:,.0f} € · "
                    f"{raw['area_m2'] or '?'} m² · {raw['district'] or raw['city']} · {raw['url']}")
    return raw


def filter_items(items: list[dict], since_iso: str | None, first_window_hours: int = 24) -> list[dict]:
    """Only posts published since the last pass — whatever the actor returned.

    The hashtag actor cannot be told a date and answers with a tag's latest
    and top posts, some of them weeks old: those are not news.
    """
    from datetime import datetime, timedelta, timezone

    if since_iso:
        since = datetime.fromisoformat(since_iso.replace("Z", "+00:00"))
    else:
        since = datetime.now(timezone.utc) - timedelta(hours=first_window_hours)
    out = []
    for item in items:
        stamp = item.get("timestamp")
        try:
            when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when >= since:
            out.append(item)
    return out


def actor_input(cfg: dict, since_iso: str | None) -> dict:
    """The actor's input for one pass: only posts since the last one."""
    base = dict(cfg.get("input") or {})
    base.setdefault("resultsLimit", 6)
    base.setdefault("skipPinnedPosts", True)
    base.setdefault("dataDetailLevel", "basicData")
    base["onlyPostsNewerThan"] = since_iso or cfg.get("first_window", "2 days")
    return base
