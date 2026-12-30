"""Search profiles: several searches running at once over the same feed.

Buying a home to live in and buying one to rent out are different questions
with contradictory criteria — one wants a specific set of streets and a flat
that needs no work, the other wants a number. A single filter cannot serve
both without making each worse.

Every listing is evaluated against every enabled profile. Matching any one is
enough to alert, and the alert names the profile so the user knows which of
their searches just fired.
"""
import logging
import re
import unicodedata

logger = logging.getLogger(__name__)

# Starts the reason of a flat sent although it misses one limit by a little.
NEAR_MISS_PREFIX = "Casi:"
# The wider lanes, for flats he would want to see although they are not what
# he asked for: cheap for their zone, a little over budget but open to an
# offer, or small and well laid out.
OPPORTUNITY_PREFIX = "Oportunidad:"
NEGOTIABLE_PREFIX = "Negociable:"
SMALL_PREFIX = "Pequeño:"
LANE_PREFIXES = (NEAR_MISS_PREFIX, OPPORTUNITY_PREFIX, NEGOTIABLE_PREFIX, SMALL_PREFIX)
_LANES = {NEAR_MISS_PREFIX: "casi", OPPORTUNITY_PREFIX: "oportunidad",
          NEGOTIABLE_PREFIX: "negociable", SMALL_PREFIX: "pequeno"}


def lane_of(reason: str | None) -> str | None:
    """Which lane a match reason came through; None for a full match."""
    return next((lane for prefix, lane in _LANES.items()
                 if (reason or "").startswith(prefix)), None)


def _euros(n: float) -> str:
    return f"{n:,.0f}".replace(",", ".")


def normalise(text: str | None) -> str:
    """Lowercase, strip accents and collapse punctuation.

    Place names arrive spelled every possible way: "Sagrada Família",
    "sagrada familia", "La Sagrera", "l'Hospitalet de Llobregat". Comparing
    them raw produces silent misses, which here means never being told about
    a whole neighbourhood.
    """
    if not text:
        return ""
    text = unicodedata.normalize("NFD", str(text).lower())
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    text = re.sub(r"[''`´]", " ", text)
    text = re.sub(r"[^a-z0-9 ]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


_ARTICLES_RE = re.compile(r"\b(?:el|la|els|les|los|las|lo|l)\b")


def _strip_articles(text: str) -> str:
    return re.sub(r"\s+", " ", _ARTICLES_RE.sub(" ", text)).strip()


def _place_matches(needle: str, haystack: str) -> bool:
    """Substring match on normalised place names, either direction.

    Config says "hospitalet", the portal says "hospitalet de llobregat";
    config says "sant andreu", the portal says "sant andreu de palomar".

    Articles are dropped on a second pass because the two sides rarely
    agree on them: config says "el guinardo", Habitaclia truncates the
    district to "Guinardó (Horta G" — no substring in either direction, and
    a 164.000 € flat squarely inside the wanted zone died on this check.
    The same miss let "Lloreda (Salut" in Badalona slip past the excluded
    zone written as "la salut".
    """
    n, h = normalise(needle), normalise(haystack)
    # A fragment this short is no place, and as a substring it is inside
    # every name: Fotocasa's "N/A, Barcelona" left a district of "a", which
    # matched every barri in the search.
    if len(n) < 3 or len(h) < 3:
        return False
    if _contains_word(h, n) or _contains_word(n, h):
        return True
    ns, hs = _strip_articles(n), _strip_articles(h)
    return bool(ns and hs and (_contains_word(hs, ns) or _contains_word(ns, hs)))


def _contains_word(text: str, part: str) -> bool:
    """`part` inside `text`, starting where a word starts.

    A plain substring put Calella — past Mataró, far outside the search —
    inside Alella. The start must be a word's start; the end may be cut
    short, since portals truncate ("Barcel...", "Guinardó (Horta G").
    """
    import re as _re

    # A very short name is only itself: "clot" starts "La Clota", which is
    # another barri, in Horta
    end = r"(?![a-z0-9])" if len(part) <= 4 else ""
    return bool(_re.search(r"(?<![a-z0-9])" + _re.escape(part) + end, text))


class Profile:
    """One saved search with its own criteria.

    `purpose` separates two opposite readings of the same numbers:

      home        the buyer lives there. There is no rent, so yield and
                  cashflow are meaningless, and stretching — a second loan
                  for the entry — is an accepted cost of getting the flat.

      investment  the flat has to fund itself. It must be reachable with
                  the cash in hand, and pay its own way from month one.
                  Borrowing to cover the entry defeats the point.
    """

    def __init__(self, spec: dict):
        self.name = spec.get("name", "sin_nombre")
        self.label = spec.get("label", self.name)
        self.enabled = spec.get("enabled", True)
        self.purpose = spec.get("purpose", "investment")
        self.spec = spec

    # ── Individual conditions ────────────────────────────────────────────

    def _budget(self, listing: dict | None) -> tuple[float | None, float | None]:
        """The budget and the stretch ceiling that apply where this flat is.

        `zone_budgets` raise the budget for the barris wanted most — "subamos
        a 350.000 pero solo para la zona que más quiero" — as a plain ceiling,
        with no stretch above it. Everywhere else the profile's own budget,
        with its stretch for an exceptional flat.
        """
        if listing is not None:
            city = listing.get("city") or ""
            barri = (listing.get("district") or "").split("(")[0]
            for zone in self.spec.get("zone_budgets") or []:
                if not _place_matches(zone.get("city", ""), city):
                    continue
                districts = zone.get("districts") or []
                # A zone with no barris is the whole town (the Maresme towns)
                if not districts or (barri and any(_place_matches(d, barri) for d in districts)):
                    return zone.get("max_price"), None
        return self.spec.get("max_price"), self.spec.get("stretch_max_price")

    def _check_price(self, price: float, listing: dict | None = None) -> str | None:
        max_price, stretch = self._budget(listing)
        if max_price and price > max_price:
            # A ceiling the buyer will break for the right flat. Between the
            # budget and `stretch_max_price` only an exceptional one passes —
            # "si fuera a más es porque estamos viendo un piso muy bueno que
            # amerita pagarlo" — and the card says why it was let through.
            if stretch and price <= stretch and listing is not None:
                why = self._exceptional(listing)
                if why:
                    return None
                return (f"precio {price:,.0f}€ > {max_price:,.0f}€ "
                        f"y no tiene nada que justifique pasarse")
            return f"precio {price:,.0f}€ > {max_price:,.0f}€"
        min_price = self.spec.get("min_price")
        if min_price and price < min_price:
            return f"precio {price:,.0f}€ < {min_price:,.0f}€"
        return None

    def _check_rooms(self, rooms: int | None) -> str | None:
        # Unknown room count is a parsing gap, not a reason to discard
        if rooms is None:
            return None
        min_rooms = self.spec.get("min_rooms")
        if min_rooms and rooms < min_rooms:
            return f"{rooms} hab < {min_rooms}"
        max_rooms = self.spec.get("max_rooms")
        if max_rooms and rooms > max_rooms:
            return f"{rooms} hab > {max_rooms}"
        return None

    def _check_size(self, area: float | None) -> str | None:
        min_area = self.spec.get("min_area_m2")
        if not min_area or area is None:
            return None
        if area < min_area:
            return f"{area:.0f}m² < mínimo {min_area}m²"
        return None

    def _check_floor(self, listing: dict) -> str | None:
        """Reject ground floors and the like.

        A bajo is darker, noisier and easier to break into, and resells worse
        — which matters as much for a home as the price does.
        """
        min_floor = self.spec.get("min_floor")
        if min_floor is None:
            return None

        from analysis.residence_scorer import parse_floor

        floor = parse_floor(listing.get("floor"))
        if floor is None:
            # Fall back to the description: portals often name the floor there
            # even when the structured field is empty.
            text = " ".join(str(listing.get(k) or "") for k in ("title", "description"))
            if re.search(r"\bbajos?\b|\bplanta\s+baja\b|\bentresuelo\b|\b(?:semi)?s[oó]tano\b",
                         text, re.I):
                return "es un bajo o entresuelo"
            if self.spec.get("reject_unknown_floor", False):
                return "planta no declarada"
            return None

        if floor < min_floor:
            return f"planta {floor} < mínimo {min_floor}"
        return None

    _OUTDOOR_RE = re.compile(r"\bbalc[oó]n|\bterraza|\bterrat\b|\bpatio\b", re.I)
    _BRIGHT_RE = re.compile(r"\bluminos[oa]|\bmucha\s+luz\b|\bsoleado\b|\bexterior\b|"
                            r"\btodo\s+exterior\b|\borientaci[oó]n\s+(?:sur|este|sureste|suroeste)\b",
                            re.I)
    _RENOVATED_RE = re.compile(r"\breformad[oa]\b|\bseminuev[oa]\b|\ba\s+estrenar\b|"
                               r"\bobra\s+nueva\b|\bcon\s+reforma\s+integral\b|"
                               r"\breforma\s+integral\s+(?:reciente|realizada|hecha)\b", re.I)

    def _exceptional(self, listing: dict) -> str | None:
        """Why a flat over budget is still worth showing, or None.

        Outdoor space is the price of entry — a terrace or balcony is the
        thing most worth paying extra for in a city flat — and on top of it
        one of: real size, real light, or no work to do.
        """
        text = " ".join(str(listing.get(k) or "") for k in ("title", "description"))
        if not self._OUTDOOR_RE.search(text):
            return None
        area = listing.get("area_m2") or 0
        if area >= self.spec.get("stretch_min_area_m2", 85):
            return f"{area:.0f}m² con exterior"
        if self._BRIGHT_RE.search(text):
            return "exterior y luminoso"
        if self._RENOVATED_RE.search(text):
            return "reformado y con exterior"
        return None

    _NO_LIFT_RE = re.compile(r"\bsin\s+ascensor\b|\bno\s+(?:tiene|dispone\s+de|hay)\s+ascensor\b|"
                             r"\bsin\s+elevador\b", re.I)

    def _check_lift(self, listing: dict) -> str | None:
        """A lift, or a floor low enough not to need one.

        "Con ascensor, y si es sin ascensor pues en primera o segunda
        planta." Only a stated absence counts against a flat: most adverts
        that have a lift say so, but many that are silent have one too, and
        rejecting on silence would throw away good flats for a missing word.
        """
        max_walkup = self.spec.get("lift_or_max_floor")
        if max_walkup is None:
            return None
        text = " ".join(str(listing.get(k) or "") for k in ("title", "description"))
        if not self._NO_LIFT_RE.search(text):
            return None

        from analysis.residence_scorer import parse_floor

        floor = parse_floor(listing.get("floor"))
        if floor is None:
            m = re.search(r"\b(\d{1,2})\s*[ªº°]\s*(?:planta)?|\bplanta\s+(\d{1,2})\b", text, re.I)
            if m:
                floor = int(m.group(1) or m.group(2))
        if floor is None:
            return "sin ascensor y no consta la planta"
        if floor > max_walkup:
            return f"sin ascensor en planta {floor}"
        return None

    _HEAVY_REFORM_RE = re.compile(
        r"\b(?:para|a)\s+reformar\s+(?:integral|íntegramente|integramente|por\s+completo|"
        r"completamente|entero|entera|totalmente)|"
        r"\b(?:necesita|precisa|requiere)\s+(?:una\s+)?reforma\s+(?:integral|completa|total)|"
        r"\b(?:para|a)\s+rehabilitar\b|\bpara\s+derribar\b|\bpara\s+demoler\b",
        re.I,
    )

    def _check_heavy_reform(self, listing: dict) -> str | None:
        """Light work is fine; a gutting is not.

        "Con reforma o para entrar a vivir, poca reforma si es necesario."
        Only a flat that *needs* the full job is refused. "Con reforma
        integral" in an advert usually means the job is already done, so
        it is not read as a defect.
        """
        if not self.spec.get("reject_heavy_reform"):
            return None
        text = " ".join(str(listing.get(k) or "") for k in ("title", "description"))
        if self._HEAVY_REFORM_RE.search(text):
            return "necesita reforma integral"
        return None

    _INTERIOR_RE = re.compile(
        r"\b(?:piso|vivienda|apartamento|estudio)\s+interior\b|\b(?:es|todo|totalmente)\s+interior\b",
        re.I,
    )

    def _check_interior(self, listing: dict) -> str | None:
        """Refuse a flat its own advert calls interior — no street windows.

        Narrow on purpose: "patio interior", "diseño interior" and "acceso
        al interior" describe something else, and silence about light is
        never read as darkness.
        """
        if not self.spec.get("reject_interior"):
            return None
        text = " ".join(str(listing.get(k) or "") for k in ("title", "description"))
        if self._INTERIOR_RE.search(text):
            return "es un piso interior"
        return None

    def _check_services(self, city: str) -> str | None:
        """Reject towns too small to have everyday services.

        Size stands in for supermarket, health centre, school and train —
        the things that decide whether a flat lets quickly and sells again
        without a year on the market. A village of 2.000 people may be
        cheap, but the exit is the problem, not the entry.
        """
        min_pop = self.spec.get("min_population")
        if not min_pop:
            return None

        from analysis.municipalities import population_of

        pop = population_of(city)
        if pop is None:
            # Unknown is not the same as small. Whether that is acceptable is
            # the profile's call: for an investment it usually is not.
            if self.spec.get("reject_unknown_population", False):
                return f"población de '{city}' desconocida"
            return None

        if pop < min_pop:
            return f"{city} tiene ~{pop:,} hab. (mínimo {min_pop:,})"
        return None

    def _check_location(self, city: str, district: str | None) -> str | None:
        """Match against areas, each tying a set of districts to its town.

        Districts must be scoped to a city or street names produce false
        matches: "Passeig Maragall" is a street in Gavà as well as a
        neighbourhood in Barcelona, and an unscoped match files the Gavà flat
        under a Barcelona search.
        """
        excluded = self.spec.get("excluded_cities") or []
        if excluded and any(_place_matches(x, city) for x in excluded):
            return f"ciudad '{city}' excluida"

        # Zones the buyer has ruled out. Matched against district and city
        # together, so either level can be named.
        excluded_zones = self.spec.get("excluded_zones") or []
        if excluded_zones:
            where = f"{district or ''} {city or ''}"
            if any(_place_matches(z, where) for z in excluded_zones):
                return f"zona excluida: {district or city}"

        areas = self.spec.get("areas") or []
        if not areas:
            return None

        matched_city = False
        for area in areas:
            area_city = area.get("city", "")
            if not _place_matches(area_city, city):
                continue
            matched_city = True

            districts = area.get("districts") or []
            if not districts:
                return None       # whole town accepted

            # District names sometimes arrive inside the city field, and are
            # often truncated by the portal, so match against both. Only the
            # barri itself counts, not the district Habitaclia appends to it:
            # "Carmel (Horta Gui..." is not Horta.
            barri = (district or "").split("(")[0].strip()
            where = f"{barri} {city or ''}"
            if any(_place_matches(d, where) for d in districts):
                return None
            # Cut short by the portal, the barri is the start of a wanted one:
            # Habitaclia's "provençals del po" is Provençals del Poblenou
            if len(barri) >= 10 and any(normalise(d).startswith(normalise(barri))
                                        for d in districts):
                return None

        if matched_city:
            return f"barrio '{district or '?'}' fuera de zona en {city}"
        return f"ciudad '{city}' fuera de zona"

    def _check_condition(self, listing: dict, price: float) -> str | None:
        """Move-in-ready requirement, with a discount escape hatch.

        Wanting a flat that needs no work is a preference, not an absolute:
        below a certain price a refurbishment becomes part of the deal rather
        than an inconvenience. `needs_work_below_price` is where that flips.
        """
        required = self.spec.get("condition_in") or []
        if not required:
            return None

        text = " ".join(
            str(listing.get(k) or "") for k in ("title", "description", "condition")
        )
        needs_work = re.search(r"\bpara\s+reformar\b|\ba\s+reformar\b|\breformar\b", text, re.I)

        if not needs_work:
            return None

        cheap_enough = self.spec.get("needs_work_below_price")
        if cheap_enough and price <= cheap_enough:
            return None
        return "necesita reforma"

    def _check_features(self, listing: dict) -> str | None:
        """Require at least one of a set of words to appear in the advert.

        Used for things a listing either mentions or does not — a balcony, a
        terrace. Absence is treated as absence: adverts that have one say so,
        because it sells the flat.
        """
        required = self.spec.get("require_any_of") or []
        if not required:
            return None

        text = normalise(
            " ".join(str(listing.get(k) or "") for k in ("title", "description"))
        )
        if any(normalise(term) in text for term in required):
            return None
        return f"no menciona {' ni '.join(required[:3])}"

    def _check_verified(self, metrics: dict) -> str | None:
        """Require the listing's own page to have been read and cleared.

        Alert emails omit the condition for most listings, and the cheapest
        flats are cheap precisely because they are occupied or unmortgageable.
        Silence is therefore not neutral: unverified plus suspiciously cheap
        is the shape of exactly the listing that must not be sent.
        """
        if not self.spec.get("require_verified_condition"):
            return None
        if metrics.get("condition_unknown"):
            return "estado sin verificar (no he podido leer el anuncio)"
        return None

    def _check_financials(self, metrics: dict) -> tuple[bool, str | None]:
        """Returns (has_financial_criteria, failure_reason)."""
        min_yield = self.spec.get("min_net_yield_pct")
        min_cashflow = self.spec.get("min_monthly_cashflow")
        max_cash = self.spec.get("max_cash_needed")
        max_gap = self.spec.get("max_cash_gap")

        if all(v is None for v in (min_yield, min_cashflow, max_cash, max_gap)):
            return False, None

        # Upfront cash is a hard constraint: no yield makes an unaffordable
        # deal affordable.
        if max_cash is not None:
            cash_needed = metrics.get("cash_needed")
            if cash_needed is not None and cash_needed > max_cash:
                return True, f"necesita {cash_needed:,.0f}€ > {max_cash:,.0f}€"

        # An investment that needs a loan just to cover its own entry is not
        # funding itself, however good the yield looks.
        if max_gap is not None:
            gap = metrics.get("cash_gap")
            if gap is not None and gap > max_gap:
                return True, f"habría que pedir {gap:,.0f}€ prestados para la entrada"

        net_yield = metrics.get("net_yield_pct") or 0
        cashflow = metrics.get("monthly_cashflow")

        # Both bars must clear when both are set: a flat that yields well on
        # paper but loses money every month is not paying its own way.
        if min_yield is not None and net_yield < min_yield:
            return True, f"rentabilidad neta {net_yield:.2f}% < {min_yield}%"

        if min_cashflow is not None:
            if cashflow is None:
                return True, "sin cashflow calculable"
            if cashflow <= min_cashflow:
                return True, f"cashflow {cashflow:+,.0f}€/mes"

        return True, None

    # ── Public API ───────────────────────────────────────────────────────

    def match(self, listing: dict, metrics: dict) -> tuple[bool, str]:
        """Evaluate a listing. Returns (matches, human-readable reason)."""
        price = listing.get("price") or 0
        city = listing.get("city") or ""
        district = listing.get("district")

        for failure in (
            self._check_price(price, listing),
            self._check_rooms(listing.get("rooms")),
            self._check_size(listing.get("area_m2")),
            self._check_floor(listing),
            self._check_location(city, district),
            self._check_services(city),
            self._check_condition(listing, price),
            self._check_features(listing),
            self._check_lift(listing),
            self._check_heavy_reform(listing),
            self._check_interior(listing),
            self._check_verified(metrics),
        ):
            if failure:
                return False, failure

        had_financials, failure = self._check_financials(metrics)
        if failure:
            return False, failure

        # The reason says which of the requirements this flat clears. It used
        # to restate the entry cash and the monthly payment, both of which the
        # alert already shows in full a few lines above — so it told the
        # reader nothing they could not already see, while the thing they
        # cannot derive, which search this answers and on what grounds, went
        # unsaid.
        criteria = self._criteria_met(listing)

        max_price = self._budget(listing)[0]
        if max_price and price > max_price:
            criteria.insert(0, f"⚠️ {price - max_price:,.0f}€ por encima de tus "
                               f"{max_price:,.0f}€ — te lo paso por: {self._exceptional(listing)}"
                            .replace(",", "."))

        if self.purpose == "home":
            return True, " · ".join(criteria) or "cumple zona, precio y estado"

        if had_financials:
            net_yield = metrics.get("net_yield_pct") or 0
            cashflow = metrics.get("monthly_cashflow")
            parts = [f"rentabilidad neta {net_yield:.2f}%"]
            if cashflow is not None:
                parts.append(f"cashflow {cashflow:+,.0f}€/mes".replace(",", "."))
            return True, " · ".join(parts + criteria)

        return True, " · ".join(criteria) or "cumple criterios de zona, precio y estado"

    # Any work at all, not only a gutting: a near miss has to be worth the
    # stretch as it stands — "buen piso a buen precio, sin reforma".
    _NEEDS_WORK_RE = re.compile(
        r"\b(?:para|a)\s+(?:reformar|actualizar|rehabilitar)\b|"
        r"\b(?:necesita|precisa|requiere)\s+(?:una\s+)?(?:reforma|actualizaci[oó]n|obras?)\b|"
        r"\bdar\s+tu\s+toque\b|\bcon\s+posibilidades\b|\bconservaci[oó]n\s+(?:regular|mala)\b",
        re.I,
    )
    _READY_RE = re.compile(
        r"\breformad[oa]\b|\bseminuev[oa]\b|\ba\s+estrenar\b|\bobra\s+nueva\b|"
        r"\b(?:muy\s+)?buen\s+estado\b|\bentrar\s+a\s+vivir\b|\blisto\s+para\s+vivir\b|"
        r"\bimpecable\b|\bcomo\s+nuevo\b",
        re.I,
    )

    def near_miss(self, listing: dict, metrics: dict, zone: dict | None,
                  confirm_ready: bool = False) -> str | None:
        """Why a flat outside the search is still worth a look, or None.

        "Creo que filtras cosas muy duras a veces y perdemos buenas
        oportunidades. Aunque no sea exactamente lo que queremos; a veces por
        precio es oportunidad." Tried from the strictest lane to the widest;
        the reason says which one, what is missed and what makes up for it.
        """
        why = self._casi(listing, metrics, zone, confirm_ready)
        if why:
            return why
        if not listing.get("price") or not listing.get("area_m2") or \
                self.match(listing, metrics)[0]:
            return None
        return (self._opportunity(listing, metrics, zone)
                or self._negotiable(listing, metrics, zone, confirm_ready)
                or self._small(listing, metrics, zone))

    _ENTRESUELO_RE = re.compile(r"^\s*en\b|entresuelo|entreplanta|principal", re.I)

    _PATIO_RE = re.compile(r"\bpatio\s+(?:privado|propio|de\s+uso\s+(?:privado|privativo|exclusivo))|"
                           r"\bjard[ií]n\s+(?:privado|propio)", re.I)
    _FLOOR_SAID_RE = re.compile(r"\b(?:[1-9]|1\d)\s*[ªº°]|\bplanta\s+(?:alta|\d)|"
                                r"\b(?:primera|segunda|tercera|cuarta|quinta|sexta|[uú]ltima)\s+planta\b|"
                                r"\b[aá]tico\b", re.I)

    @staticmethod
    def asks_full_works(listing: dict) -> bool:
        """Whether the advert itself says the flat needs gutting."""
        text = " ".join(str(listing.get(k) or "") for k in ("title", "description"))
        return bool(Profile._HEAVY_REFORM_RE.search(text))

    def _in_budget_zone(self, listing: dict) -> bool:
        """Whether the flat is where `zone_budgets` raises the budget."""
        return self._budget({**listing})[0] != self.spec.get("max_price")

    def _passes_with(self, listing: dict, metrics: dict, **changes) -> bool:
        return Profile({**self.spec, "stretch_max_price": None, "zone_budgets": [],
                        **changes}).match(listing, metrics)[0]

    def _opportunity(self, listing: dict, metrics: dict, zone: dict | None) -> str | None:
        """A flat clearly cheaper than its own zone, whatever it misses.

        Any barri of the towns in `oportunidad.cities`, a first floor, one
        bedroom fewer, a few metres fewer, a higher price in his own zone —
        two of those at most. Work, light or complete, is allowed when the
        flat is still cheap after paying for it: "los acabados son malos e
        implica reforma, pero el piso está a buen precio; entonces se puede
        reformar". Never eased: ground floors, a third floor without lift,
        interior flats; occupation and the like are screened from the advert
        like everywhere else.

        The discount is measured against the barri. In a town searched by
        barri, the town's median says nothing — every flat in a cheap barri
        would look like a bargain — so without enough flats there, no.
        """
        rules = self.spec.get("oportunidad")
        if not rules or not zone or zone.get("n", 0) < rules.get("min_zone_flats", 12):
            return None
        price, area = listing["price"], listing["area_m2"]
        city, district = listing.get("city") or "", listing.get("district")
        by_barri = any(a.get("districts") and _place_matches(a.get("city", ""), city)
                       for a in self.spec.get("areas") or [])
        if by_barri and normalise(str(zone.get("scope"))) != normalise(district):
            return None

        text = " ".join(str(listing.get(k) or "") for k in ("title", "description"))
        full_works = bool(self._HEAVY_REFORM_RE.search(text))
        works = full_works or bool(self._NEEDS_WORK_RE.search(text))
        median = zone["median"]
        discount = 100 * (1 - price / area / median)
        works_eur_m2 = (rules.get("full_works_eur_m2", 880) if full_works
                        else rules.get("works_eur_m2", 400) if works else 0)
        after_works = discount - 100 * works_eur_m2 / median
        outside = bool(self._check_location(city, district))
        # A completely renovated flat is worth more than the median, so there
        # it is enough to be under it with the works paid
        needed = (rules.get("full_works_min_pct", 5) if full_works else
                  rules.get("outside_min_discount_pct" if outside else "min_discount_pct", 12))
        most = rules.get("full_works_max_discount_pct" if full_works else "max_discount_pct", 35)
        if after_works < needed or discount > most:
            return None

        ceiling = rules.get("zone_max_price" if self._in_budget_zone(listing) else "max_price")
        min_area, min_rooms = self.spec.get("min_area_m2") or 0, self.spec.get("min_rooms") or 0
        areas = list(self.spec.get("areas") or []) + [{"city": c} for c in rules.get("cities") or []]
        excluded = (self.spec.get("excluded_zones") or []) + (rules.get("excluded_zones") or [])
        if not self._passes_with(
                listing, metrics, max_price=ceiling, areas=areas, excluded_zones=excluded,
                min_area_m2=min_area - rules.get("area_m2", 5),
                min_rooms=min_rooms - rules.get("rooms", 1),
                min_floor=rules.get("min_floor", 1), reject_heavy_reform=False):
            return None

        if self._ENTRESUELO_RE.search(str(listing.get("floor") or "")):
            return None                # a first floor will do; this is not one
        # A garden or a private patio and not a word about the floor: a bajo
        if not listing.get("floor") and self._PATIO_RE.search(text) and \
                not self._FLOOR_SAID_RE.search(text):
            return None

        misses = []
        budget = self._budget(listing)[0]
        if self._check_price(price, listing):
            misses.append(f"{_euros(price - budget)} € por encima de tus {_euros(budget)} €")
        if self._check_size(area):
            misses.append(f"{area:.0f} m² (pides {min_area})")
        if self._check_rooms(listing.get("rooms")):
            misses.append(f"{listing.get('rooms')} hab (pides {min_rooms})")
        if self._check_floor(listing):
            misses.append("es un primero")
        if outside:
            misses.append("fuera de tus barrios")
        if len(misses) > rules.get("max_misses", 2):
            return None
        why = (f"{OPPORTUNITY_PREFIX} {round(discount)}% más barato por m² que lo normal "
               f"en {str(zone['scope']).title()}")
        if misses:
            why += f". Ojo: {', '.join(misses)}"
        if full_works:
            return why + (f". Pide reforma completa, unos {_euros(round(area * works_eur_m2, -3))} €: "
                          f"aun así sale un {round(after_works)}% por debajo")
        return why + (". Pide algo de obra" if works else "")

    def _negotiable(self, listing: dict, metrics: dict, zone: dict | None,
                    confirm_ready: bool) -> str | None:
        """In his own zone, right in everything but asking a little too much.

        Sellers come down: Espronceda, a fifth floor with lift, renovated, at
        360.000 €, never reached him for 10.000 € that an offer covers.
        """
        rules = self.spec.get("negociable")
        if not rules or not self._in_budget_zone(listing):
            return None
        price, budget = listing["price"], self._budget(listing)[0]
        ceiling = budget * (1 + rules.get("over_pct", 10) / 100)
        # Paying more has to buy a real home, not 60 m²
        if not budget < price <= ceiling or \
                listing["area_m2"] < rules.get("min_area_m2", 70):
            return None
        if zone and price / listing["area_m2"] > \
                zone["median"] * (1 + rules.get("max_above_zone_pct", 15) / 100):
            return None
        text = " ".join(str(listing.get(k) or "") for k in ("title", "description"))
        if self._NEEDS_WORK_RE.search(text) or \
                (confirm_ready and not self._READY_RE.search(text)):
            return None
        if not self._passes_with(listing, metrics, max_price=ceiling):
            return None
        return (f"{NEGOTIABLE_PREFIX} pide {_euros(price - budget)} € más que tus "
                f"{_euros(budget)} €, para hacer oferta")

    def _small(self, listing: dict, metrics: dict, zone: dict | None) -> str | None:
        """Smaller than asked, cheap in total, in his own zone.

        "A veces un piso más pequeño pero bien distribuido: para empezar en
        mi primera vivienda igual me lo pienso." Whether it is well laid out
        is for the taste judge, which is told so.
        """
        rules = self.spec.get("pequeno")
        min_area = self.spec.get("min_area_m2") or 0
        if not rules or not self._in_budget_zone(listing):
            return None
        price, area = listing["price"], listing["area_m2"]
        if not rules.get("min_area_m2", 50) <= area < min_area:
            return None
        if zone and price / area > zone["median"] * (1 + rules.get("max_above_zone_pct", 5) / 100):
            return None
        text = " ".join(str(listing.get(k) or "") for k in ("title", "description"))
        if self._NEEDS_WORK_RE.search(text):
            return None
        if not self._passes_with(listing, metrics, max_price=rules.get("max_price"),
                                 min_area_m2=rules.get("min_area_m2", 50),
                                 min_rooms=rules.get("min_rooms", 1)):
            return None
        return (f"{SMALL_PREFIX} {area:.0f} m² (pides {min_area}), "
                f"por {_euros(price)} € en tu zona")

    def _casi(self, listing: dict, metrics: dict, zone: dict | None,
              confirm_ready: bool = False) -> str | None:
        """Why a flat that misses one limit by a little is still worth a look.

        "Si ves una oportunidad interesante, aunque se pase un poco de los
        límites, me la puedes enviar" — and then: "buen piso a buen precio,
        cerca de precio objetivo, sin reforma". A flat qualifies when it
        fails exactly one of size, price, rooms or barri, by no more than the
        tolerance in `near_miss`; passes every other condition untouched —
        floor, lift, light, occupation are never relaxed; needs no work at
        all; and asks at least `min_discount_pct` less per m² than its zone's
        median. Far below the zone is not a bargain but a warning, as the
        verification step already holds, so that is refused too.

        `confirm_ready` asks for the advert to say outright that the flat is
        ready to live in. The email rarely says; the advert, once read, does.
        """
        rules = self.spec.get("near_miss")
        if not rules or not zone:
            return None
        price = listing.get("price") or 0
        area = listing.get("area_m2")
        if not price or not area:
            return None
        ppm2 = price / area
        if ppm2 > zone["median"] * (1 - rules.get("min_discount_pct", 8) / 100):
            return None
        if ppm2 < zone["median"] * (1 - rules.get("max_discount_pct", 35) / 100):
            return None

        text = " ".join(str(listing.get(k) or "") for k in ("title", "description"))
        if self._NEEDS_WORK_RE.search(text):
            return None
        ready = bool(self._READY_RE.search(text))
        if confirm_ready and not ready:
            return None

        min_area = self.spec.get("min_area_m2")
        max_price = self._budget(listing)[0]
        min_rooms = self.spec.get("min_rooms")
        city, district = listing.get("city") or "", listing.get("district")

        misses = []
        if self._check_size(area):
            misses.append(f"{area:.0f} m² (pides {min_area})")
        if self._check_price(price, listing):
            misses.append(f"{price - max_price:,.0f} € por encima de tus {max_price:,.0f} €"
                          .replace(",", "."))
        if self._check_rooms(listing.get("rooms")):
            misses.append(f"{listing.get('rooms')} hab (pides {min_rooms})")
        nearby = {normalise(a.get("city", "")): a.get("nearby") or []
                  for a in self.spec.get("areas") or []}
        if self._check_location(city, district):
            near = next((n for c, n in nearby.items() if _place_matches(c, city)), [])
            # The barri itself, not the district Habitaclia appends to it:
            # "Carmel (Horta Gui..." is not Horta.
            barri = (district or "").split("(")[0]
            if not (barri and any(_place_matches(d, barri) for d in near)):
                return None
            misses.append(f"{district.title()} es vecino de tus barrios, no está en la lista")
        if len(misses) != 1:
            return None

        # Every limit eased by its tolerance, every other condition as set:
        # the flat must pass this, or it missed by more than "un poco".
        relaxed = dict(self.spec)
        if min_area:
            relaxed["min_area_m2"] = min_area - rules.get("area_m2", 5)
        ease = 1 + rules.get("price_pct", 15) / 100
        if self.spec.get("max_price"):
            relaxed["max_price"] = self.spec["max_price"] * ease
            relaxed["stretch_max_price"] = None
        relaxed["zone_budgets"] = [{**z, "max_price": z["max_price"] * ease}
                                   for z in self.spec.get("zone_budgets") or [] if z.get("max_price")]
        if min_rooms:
            relaxed["min_rooms"] = min_rooms - rules.get("rooms", 1)
        relaxed["areas"] = [{**a, "districts": (a.get("districts") or []) + (a.get("nearby") or [])}
                            if a.get("districts") else a
                            for a in self.spec.get("areas") or []]
        ok, _ = Profile(relaxed).match(listing, metrics)
        if not ok:
            return None

        cheaper = round(100 * (1 - ppm2 / zone["median"]))
        why = (f"{NEAR_MISS_PREFIX} {misses[0]} — pero {cheaper}% más barato por m² "
               f"que lo normal en {str(zone['scope']).title()}")
        return why + (", para entrar a vivir" if ready else "")

    def _criteria_met(self, listing: dict) -> list[str]:
        """The requirements this listing clears, named against the bar set.

        "66m² (pides ≥65)" is worth a line; "66m²" on its own is already in
        the card.
        """
        out = []

        area = listing.get("area_m2")
        min_area = self.spec.get("min_area_m2")
        if area and min_area:
            out.append(f"{area:.0f}m² (pides ≥{min_area:.0f})")

        rooms = listing.get("rooms")
        min_rooms = self.spec.get("min_rooms")
        if rooms is not None and min_rooms:
            out.append(f"{rooms} hab (pides ≥{min_rooms})")

        if self.spec.get("min_floor"):
            out.append("no es bajo")

        required = self.spec.get("require_any_of") or []
        if required:
            haystack = normalise(
                f"{listing.get('title', '')} {listing.get('description', '')}"
            )
            found = next((f for f in required if normalise(f) in haystack), None)
            if found:
                out.append(found)

        where = listing.get("district") or listing.get("city")
        if where and self.spec.get("areas"):
            out.append(f"{where.title()} está en tu lista")

        condition = listing.get("condition")
        if condition and self.spec.get("condition_in"):
            out.append({"nuevo": "obra nueva", "buen_estado": "buen estado",
                        "a_reformar": "a reformar"}.get(condition, condition))

        return out


class ProfileMatcher:
    """Evaluates listings against every enabled profile."""

    def __init__(self, config: dict):
        specs = config.get("search_profiles") or []
        self.profiles = [Profile(s) for s in specs if s.get("enabled", True)]
        if self.profiles:
            names = ", ".join(p.name for p in self.profiles)
            logger.info(f"Perfiles activos: {names}")
        else:
            logger.warning("No hay perfiles de búsqueda activos — no se enviará ninguna alerta")

    def needs_district(self, listing: dict, metrics: dict) -> bool:
        """Whether knowing the barri is all that stands between a miss and a hit.

        True when the town is one this search narrows by barri and the
        listing passes every other condition once placed in a wanted one —
        the only case worth reading the advert to find out where it is.
        """
        city = listing.get("city") or ""
        for profile in self.profiles:
            for area in profile.spec.get("areas") or []:
                districts = area.get("districts") or []
                if districts and _place_matches(area.get("city", ""), city):
                    ok, _ = profile.match({**listing, "district": districts[0]}, metrics)
                    if ok:
                        return True
                    break
        return False

    def near_miss(self, listing: dict, metrics: dict, zone: dict | None,
                  confirm_ready: bool = False) -> list[tuple[Profile, str]]:
        """Profiles this listing misses by a little while being a bargain."""
        hits = []
        for profile in self.profiles:
            reason = profile.near_miss(listing, metrics, zone, confirm_ready)
            if reason:
                hits.append((profile, reason))
        return hits

    def match(self, listing: dict, metrics: dict) -> list[tuple[Profile, str]]:
        """All profiles this listing satisfies, with the reason for each."""
        hits = []
        for profile in self.profiles:
            ok, reason = profile.match(listing, metrics)
            if ok:
                hits.append((profile, reason))
            else:
                logger.debug(f"{listing.get('url', '?')} descartado por {profile.name}: {reason}")
        return hits


def in_focus(listing: dict, config: dict) -> bool:
    """Whether a flat is in his own zone ("enfoque" in config.yaml)."""
    cfg = (config or {}).get("enfoque") or {}
    if not cfg.get("enabled"):
        return False
    zones = cfg.get("zones") or [{"city": cfg.get("city", "barcelona"),
                                  "districts": cfg.get("districts") or []}]
    city, district = listing.get("city") or "", listing.get("district") or ""
    for zone in zones:
        if not _place_matches(zone.get("city", ""), city):
            continue
        districts = zone.get("districts") or []
        # A zone with no barris is the whole town
        if not districts or (district and any(_place_matches(d, district) for d in districts)):
            return True
    return False
