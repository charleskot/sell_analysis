"""Flats worth a look although they are not what he asked for.

    "Creo que filtras cosas muy duras a veces y perdemos buenas
    oportunidades de piso. Aunque no sea exactamente lo que queremos. A
    veces por precio es oportunidad."
    "Y a veces un piso más pequeño pero bien distribuido."

Tested against the real config, with the flats that were missed.
"""
from types import SimpleNamespace

import pytest
import yaml

from analysis import taste_judge
from analysis.profiles import Profile, lane_of
from alerts.telegram_bot import TelegramAlerter

CFG = yaml.safe_load(open("config.yaml"))


@pytest.fixture(scope="module")
def home():
    return Profile(next(p for p in CFG["search_profiles"] if p["name"] == "vivienda"))


def zone(scope, median, n=60):
    return {"n": n, "scope": scope, "p25": median * .9, "median": median, "p75": median * 1.1}


def flat(**kw):
    return {"price": 330000, "area_m2": 99, "rooms": 3, "floor": "2ª planta", "city": "barcelona",
            "district": "la font de la guatlla", "title": "Piso exterior con ascensor",
            "description": "Piso exterior muy luminoso, para entrar a vivir", **kw}


GUATLLA = zone("la font de la guatlla", 4100)
NAVAS = zone("navas", 3837)


def lane(home, z=GUATLLA, confirm=False, **kw):
    return lane_of(home.near_miss(flat(**kw), {}, z, confirm))


# ── Cheap for its barri ───────────────────────────────────────────────────

def test_mandoni_goes_out_as_an_opportunity_and_says_what_it_misses(home):
    why = home.near_miss(flat(), {}, GUATLLA)
    assert why.startswith("Oportunidad: 19% más barato")
    assert "30.000 € por encima" in why and "fuera de tus barrios" in why


def test_at_the_price_of_its_barri_it_does_not(home):
    assert lane(home, zone("la font de la guatlla", 3500)) is None


def test_a_first_floor_in_his_zone_if_cheap_but_never_worse(home):
    z = zone("el guinardó", 4300)
    kw = dict(district="el guinardó", price=289000, area_m2=95)
    assert lane(home, z, floor="1ª planta", **kw) == "oportunidad"
    for floor in ("bajo", "ENTRESUELO", "en"):
        assert lane(home, z, floor=floor, **kw) is None
    assert lane(home, z, floor="4ª planta", description="sin ascensor, muy luminoso", **kw) is None


def test_the_discount_has_to_pay_for_the_works(home):
    kw = dict(district="navas", floor="1ª planta", description="piso para actualizar, exterior")
    assert lane(home, NAVAS, price=240000, area_m2=80, **kw) is None              # 22% − 10%
    assert lane(home, NAVAS, price=216000, area_m2=80, **kw) == "oportunidad"     # 30% − 10%


def test_a_complete_renovation_is_fine_if_it_still_comes_out_cheaper(home):
    kw = dict(district="navas", floor="3ª planta", area_m2=80, description="necesita reforma integral")
    assert lane(home, NAVAS, price=250000, **kw) is None          # 19% under, works are 23%
    why = home.near_miss(flat(price=208000, **kw), {}, NAVAS)     # 32% under
    assert "reforma completa, unos 70.000 €" in why and "sale un 9% por debajo" in why
    assert lane(home, NAVAS, price=150000, **kw) is None          # 51%: something else is wrong


def test_the_trap_the_low_income_barris_and_the_far_towns_stay_out(home):
    assert lane(home, price=240000) is None                                       # 41% under
    assert lane(home, zone("trinitat nova", 3000), district="trinitat nova", price=200000) is None
    assert lane(home, zone("centre", 3000), city="sabadell", district="centre", price=200000) is None


def test_la_salut_is_two_barris_and_la_clota_is_not_el_clot(home):
    kw = dict(district="la salut", price=250000, area_m2=80)
    assert lane(home, zone("la salut", 4500), **kw) == "oportunidad"                 # Gràcia
    assert lane(home, zone("la salut", 4500), city="badalona", **kw) is None
    assert home._check_location("barcelona", "la clota")
    assert home._check_location("barcelona", "el clot") is None


def test_the_phone_says_when_the_photos_ask_for_works():
    judged = {"s": 5, "r": "Amplio y luminoso, acabados viejos", "estado": "reforma importante"}
    _, body = TelegramAlerter._push_text(flat(), {"lane": "oportunidad", "juez": judged,
                                                  "match_reason": "Oportunidad: 19% más barato"})
    assert "🔨 Por las fotos pide reforma: completa, unos 87.000 €" in body


def test_a_cheap_barri_is_not_measured_against_the_whole_town(home):
    assert lane(home, zone("barcelona", 5000)) is None
    assert lane(home, zone("la font de la guatlla", 4100, n=6)) is None


def test_three_misses_are_too_many(home):
    assert lane(home, rooms=1) is None      # price, barri and bedrooms


# ── A little over budget, open to an offer ────────────────────────────────

def test_espronceda_goes_out_as_negotiable(home):
    kw = dict(district="navas", price=360000, area_m2=75, rooms=2, floor="5º")
    assert lane(home, NAVAS, **kw) == "negociable"
    assert lane(home, NAVAS, confirm=True, **kw) == "negociable"
    assert lane(home, NAVAS, confirm=True, **{**kw, "description": "piso con balcón"}) is None
    assert lane(home, NAVAS, **{**kw, "price": 390000}) is None
    assert lane(home, NAVAS, **{**kw, "area_m2": 62, "price": 355000}) is None
    assert lane(home, zone("sants", 4600), **{**kw, "district": "sants"}) is None


# ── Smaller, to start with ────────────────────────────────────────────────

def test_a_small_flat_in_his_zone_at_a_low_total_price(home):
    kw = dict(district="navas", area_m2=53, rooms=2, floor="3ª planta")
    assert lane(home, NAVAS, price=205000, **kw) == "pequeno"
    assert lane(home, NAVAS, price=275000, **kw) is None
    assert lane(home, NAVAS, price=180000, **{**kw, "area_m2": 45}) is None
    assert lane(home, zone("sants", 4500), price=205000, **{**kw, "district": "sants"}) is None


def test_what_meets_the_search_is_in_no_lane(home):
    assert lane(home, NAVAS, district="navas", price=290000) is None


def test_a_barri_cut_short_by_habitaclia_is_still_his(home):
    assert home._check_location("barcelona", "provençals del po") is None
    assert home._check_location("barcelona", "raval")


# ── On the phone, and within its own budget ───────────────────────────────

def test_the_phone_names_the_lane_and_the_reason(home):
    why = home.near_miss(flat(), {}, GUATLLA)
    title, body = TelegramAlerter._push_text(flat(), {"lane": lane_of(why), "match_reason": why})
    assert title.startswith("💎 Oportunidad · 330.000 €") and why in body


def test_every_lane_has_a_daily_budget_and_the_wide_ones_a_pass_mark():
    per_kind = CFG["alerts"]["telegram"]["limits"]["per_kind"]
    for name in ("oportunidad", "negociable", "pequeno"):
        assert 0 < per_kind[name] <= 6
        assert CFG["juez"]["lane_min_score"][name]


# ── The judge ─────────────────────────────────────────────────────────────

def test_a_good_price_lowers_the_mark_and_a_high_one_raises_it():
    judge = taste_judge.TasteJudge(CFG)
    assert judge.passes({"s": 4}, True, "oportunidad") and not judge.passes({"s": 4}, True)
    assert judge.passes({"s": 5}, False, "oportunidad") and not judge.passes({"s": 5}, False)
    assert not judge.passes({"s": 5}, True, "negociable")


def test_the_judge_is_told_why_he_is_shown_the_flat():
    told = taste_judge.TasteJudge._why_shown(
        {"lane": "pequeno", "match_reason": "Pequeño: 53 m² (pides 60)"})
    assert "53 m²" in told and "distribución" in told
    assert taste_judge.TasteJudge._why_shown({"match_reason": "Navas"}) == ""


def test_a_pisos_com_photo_is_found_in_the_size_that_exists(monkeypatch):
    import requests

    asked = []

    def get(url, **kw):
        asked.append(url.split("/")[3])
        ok = "/fchm-wp/" in url
        return SimpleNamespace(status_code=200 if ok else 406, content=b"img" if ok else b"",
                               headers={"content-type": "image/webp"})

    monkeypatch.setattr(requests, "get", get)
    url = "https://fotos.imghs.net/xl-wp/1/2/77f003f5-0581-4787-a80d-89b036c048c7_2026.jpg"
    assert taste_judge._image_block(url)
    assert asked[0] == "xl-wp" and asked[-1] == "fchm-wp"


def test_a_private_patio_with_no_floor_stated_is_taken_for_a_ground_floor(home):
    z = zone("el carmel", 4000)
    kw = dict(district="el carmel", price=199000, area_m2=72)
    patio = "Piso de 3 habitaciones con patio privado"
    assert lane(home, z, floor=None, description=patio, **kw) is None
    assert lane(home, z, floor=None, description=patio + ", 3ª planta", **kw) == "oportunidad"
    assert lane(home, z, floor=None, **kw) == "oportunidad"


def test_what_was_turned_down_by_the_search_is_judged_again_by_its_lane():
    judge = taste_judge.TasteJudge(CFG)
    old = {"s": 4, "ok": False}
    assert judge._outdated(old, "oportunidad") and not judge._outdated(old, None)
    assert not judge._outdated({"s": 6, "ok": True}, "oportunidad")
    assert not judge._outdated({**old, "carril": f"oportunidad:{taste_judge._LANE_RULES}"}, "oportunidad")


def test_vilapicina_and_font_den_fargues_are_favourites(home):
    from analysis.profiles import in_focus

    for barri in ("vilapicina i la torre llobeta", "la font d'en fargues"):
        spot = {"city": "barcelona", "district": barri}
        assert home._budget(spot)[0] == 350000 and in_focus(spot, CFG)


def test_outside_barcelona_only_the_barris_he_chose(home):
    z = lambda barri: zone(barri, 3000)
    kw = dict(price=180000, area_m2=80)
    for city, barri in (("hospitalet de llobregat", "la florida"), ("badalona", "llefià"),
                        ("santa coloma de gramenet", "fondo"), ("mataró", "cerdanyola"),
                        ("sant joan despí", "les planes"), ("cornellà de llobregat", "sant ildefons"),
                        ("cornellà de llobregat", "sant"), ("esplugues de llobregat", "can vidalet"),
                        ("barcelona", "raval"), ("barcelona", "el besòs i el maresme")):
        assert lane(home, z(barri), city=city, district=barri, **kw) is None, barri
        assert not home.match(flat(city=city, district=barri, **kw), {})[0], barri
    assert home.match(flat(city="cornellà de llobregat", district="centre", **kw), {})[0]
    assert home.match(flat(city="sant feliu de llobregat", district="centre", **kw), {})[0]
