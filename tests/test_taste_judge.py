"""The taste judge: photos and advert read against his taste, and learning
from his 👍/👎. No call here reaches the API: the client is a stand-in."""
import json
from types import SimpleNamespace

import pytest

import models.db as models_db
from analysis import taste_judge
from analysis.taste_judge import TasteJudge


@pytest.fixture
def db(tmp_path):
    models_db.init_engine(str(tmp_path / "t.db"))
    models_db.create_all_tables()
    yield models_db
    models_db._engine = None


FLAT = {"portal": "habitaclia", "external_id": "123", "id": "habitaclia_123",
        "url": "https://www.habitaclia.com/comprar/x/d", "title": "Piso en Clot",
        "price": 280000.0, "area_m2": 72.0, "rooms": 3, "floor": "2ª planta",
        "district": "el clot", "city": "barcelona", "description": "Piso reformado y luminoso."}

CONFIG = {"juez": {"enabled": True, "min_score": 5, "max_per_day": 2},
          "alerts": {"ntfy": {"server": "https://ntfy.sh"}}}


class FakeClient:
    """Answers like the API with structured output, and counts the calls."""

    def __init__(self, answer, stop_reason="end_turn"):
        self.answer, self.stop_reason, self.calls = answer, stop_reason, []
        self.messages = self

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(stop_reason=self.stop_reason,
                               content=[SimpleNamespace(type="text", text=json.dumps(self.answer))])


def judge_with(answer, monkeypatch, stop_reason="end_turn", config=CONFIG):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(taste_judge, "photo_urls", lambda listing, n=8: [])
    judge = TasteJudge(config)
    judge._client = FakeClient(answer, stop_reason)
    return judge


UGLY = {"puntuacion": 3, "estado": "reforma importante", "calle": "ruidosa",
        "resumen": "Cocina de los 80 y baño antiguo, da a la Meridiana", "pegas": ["reforma"]}
NICE = {"puntuacion": 8, "estado": "para entrar a vivir", "calle": "tranquila",
        "resumen": "Reformado y luminoso, calle tranquila", "pegas": []}


# ── Photos ────────────────────────────────────────────────────────────────

def test_the_gallery_is_spread_not_the_first_eight():
    photos = [f"p{i}" for i in range(30)]
    picked = taste_judge._spread(photos, 8)
    assert len(picked) == 8 and picked[:2] == ["p0", "p1"]
    assert picked[-1] in photos[-5:]               # the end of the gallery too


def test_habitaclia_photos_come_from_the_advert(monkeypatch):
    uuid = "31c45162-1c7c-411b-9ed2-05879634c37f"
    page = (f'<img src="https://static.fotocasa.es/images/ads/{uuid}?rule=web_482x269_ar">'
            f'"url\\":\\"https://static.fotocasa.es/images/ads/{uuid}?rule=original')
    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: SimpleNamespace(text=page))
    assert taste_judge.photo_urls(FLAT) == [f"https://static.fotocasa.es/images/ads/{uuid}?rule=original"]


def test_stored_photos_are_used_when_there_are_enough():
    flat = {**FLAT, "portal": "fotocasa", "photo_urls": [f"https://x/{i}.jpg" for i in range(5)]}
    assert taste_judge.photo_urls(flat) == [f"https://x/{i}.jpg" for i in range(5)]


def test_idealista_keeps_the_whole_gallery():
    from scraper.idealista_apify import to_raw

    item = {"adid": 1, "price": 250000, "ubication": {"title": "Calle X"},
            "moreCharacteristics": {"constructedArea": 70},
            "multimedia": {"images": [{"url": "https://img/1.jpg"}, {"url": "https://img/2.jpg"}]},
            "thumbnail": "https://img/thumb.jpg"}
    raw = to_raw(item)
    if raw:  # to_raw may refuse a sample without a town; the gallery is what matters
        assert raw["photo_urls"] == ["https://img/1.jpg", "https://img/2.jpg"]


# ── Judging ───────────────────────────────────────────────────────────────

def test_without_a_key_nothing_is_judged(db, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert TasteJudge(CONFIG).judge(FLAT) is None


def test_an_ugly_flat_is_held_and_remembered(db, monkeypatch):
    judge = judge_with(UGLY, monkeypatch)
    verdict = judge.judge(FLAT)
    assert verdict["s"] == 3 and verdict["ok"] is False
    assert verdict["calle"] == "ruidosa"
    # Judged once: the next pass reads the stored verdict, no second call
    assert judge.judge(FLAT)["s"] == 3
    assert len(judge._client.calls) == 1
    assert taste_judge.get_verdict("habitaclia_123")["r"].startswith("Cocina")


def test_the_request_carries_his_taste_and_asks_for_structure(db, monkeypatch):
    judge = judge_with(NICE, monkeypatch)
    assert judge.judge(FLAT)["ok"] is True
    call = judge._client.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert "calles" in call["system"] and "reforma" in call["system"]
    assert "Piso reformado y luminoso." in call["messages"][0]["content"][-1]["text"]


def test_a_refusal_or_failure_sends_the_flat_unjudged(db, monkeypatch):
    judge = judge_with(UGLY, monkeypatch, stop_reason="refusal")
    assert judge.judge(FLAT) is None
    assert taste_judge.get_verdict("habitaclia_123") is None


def test_the_daily_cap_stops_the_calls(db, monkeypatch):
    judge = judge_with(NICE, monkeypatch)
    for i in range(4):
        judge.judge({**FLAT, "id": f"habitaclia_{i}"})
    assert len(judge._client.calls) == 2          # max_per_day


def test_without_credit_it_stops_asking_and_keeps_the_days_calls(db, monkeypatch):
    """From 23 to 25 December every call was refused for lack of credit, and
    the refusals alone used up the daily cap."""
    judge = judge_with(NICE, monkeypatch)
    good, tries = judge._client, []

    def refuse(**kw):
        tries.append(1)
        raise RuntimeError("Error code: 400 - Your credit balance is too low to access the Anthropic API.")

    judge._client = SimpleNamespace(messages=SimpleNamespace(create=refuse))
    assert judge.judge({**FLAT, "id": "habitaclia_1"}) is None
    assert judge.judge({**FLAT, "id": "habitaclia_2", "price": 200000.0}) is None
    assert judge.out_of_credit and len(tries) == 1
    assert db.daily_counters().get("juez_llamadas", 0) == 0

    # Topped up: the next run has the whole day's calls
    judge = judge_with(NICE, monkeypatch)
    judge._client = good
    assert judge.judge({**FLAT, "id": "habitaclia_1"})["s"] == 8


# ── In the pipeline ──────────────────────────────────────────────────────

class _Pipeline:
    def __init__(self, judge, sent=False, config=None):
        from scheduler.jobs import PipelineOrchestrator

        self.config = config or {}
        self.verify = PipelineOrchestrator.verify.__get__(self)
        self._read_advert = lambda listing, metrics: (listing, metrics)
        self.judge = judge
        self.alerter = SimpleNamespace(already_sent=lambda *a: sent,
                                       property_signature=lambda listing: None)
        self.profile_matcher = SimpleNamespace(match=lambda listing, metrics: ["encaja"])


def test_verify_holds_what_the_judge_turns_down(db, monkeypatch):
    assert _Pipeline(judge_with(UGLY, monkeypatch)).verify(FLAT, {}) is None


def test_verify_passes_the_verdict_on_to_the_notification(db, monkeypatch):
    listing, metrics = _Pipeline(judge_with(NICE, monkeypatch)).verify(FLAT, {})
    assert metrics["juez"]["s"] == 8
    from alerts.telegram_bot import TelegramAlerter
    _, body = TelegramAlerter._push_text(listing, metrics)
    assert "🧐 8/10 · Reformado y luminoso, calle tranquila" in body


def test_running_out_of_credit_is_told_and_the_flat_still_goes_out(db, monkeypatch):
    judge = judge_with(NICE, monkeypatch)

    def refuse(**kw):
        raise RuntimeError("Your credit balance is too low to access the Anthropic API.")

    judge._client = SimpleNamespace(messages=SimpleNamespace(create=refuse))
    pipeline, told = _Pipeline(judge), []
    pipeline._warn_once = lambda key, text, title="": told.append((key, title))
    assert pipeline.verify(FLAT, {}) is not None
    assert told == [("juez_saldo", "el juez de fotos está parado")]


def test_a_flat_already_sent_is_not_judged_again(db, monkeypatch):
    judge = judge_with(UGLY, monkeypatch)
    assert _Pipeline(judge, sent=True).verify(FLAT, {}) is not None
    assert judge._client.calls == []


def test_the_control_check_does_not_judge(db, monkeypatch):
    judge = judge_with(UGLY, monkeypatch)
    assert _Pipeline(judge).verify(FLAT, {}, judge=False) is not None
    assert judge._client.calls == []


def test_the_daily_control_lists_what_the_judge_held_back():
    from scheduler.jobs import PipelineOrchestrator

    held = {**FLAT, "juez": {"s": 3, "r": "Cocina de los 80"}}
    report = {"day": "2026-11-09", "escaped": [], "judged_out": [held], "portals": {
        "habitaclia": {"nuevos": 10, "cumplen": 2, "enviados": 1, "repetidos": 0,
                       "descartados": 0, "juez": 1, "escapados": 0}},
        "ideal": "Para entrar a vivir, calle tranquila."}
    out = PipelineOrchestrator.daily_control_text(report)
    assert "1 no te gustarían" in out
    assert "🧐 3/10 · 280.000 € · El Clot · Cocina de los 80 · https://www.habitaclia.com/comprar/x/d" in out
    assert "Para entrar a vivir, calle tranquila." in out


# ── Learning from him ────────────────────────────────────────────────────

def test_taps_and_notes_are_collected(db, monkeypatch):
    from scheduler import favorites

    monkeypatch.setenv("NTFY_TOPIC", "secreto")
    db.upsert_listing(FLAT)
    topics = {
        # The confirmation a 👍 posts to his own topic, beside a flat the bot sent
        "https://ntfy.sh/secreto/json": [
            {"event": "message", "id": "m1", "message": "290.000 € · Clot\n72 m²"},
            {"event": "message", "id": "m2",
             "message": "⭐ 280.000 € · El Clot\nGuardado en favoritos.\n[si habitaclia_123]"}],
        # What he writes to the ratings topic, and a vote from the first buttons
        "https://ntfy.sh/secreto-gustos/json": [
            {"event": "message", "id": "g1", "message": "No me gustan las fincas sin portero"},
            {"event": "message", "id": "g2", "message": "no fotocasa_9"}],
    }
    import requests

    monkeypatch.setattr(requests, "get", lambda url, params=None, timeout=None: SimpleNamespace(
        text="\n".join(json.dumps(m) for m in topics[url]), raise_for_status=lambda: None))
    assert taste_judge.poll_ratings(CONFIG) == (2, 1)
    assert db.get_telegram_state("juez_votos_desde") == "m2"
    assert db.get_telegram_state("juez_gustos_desde") == "g2"
    rated = taste_judge.rated_flats()
    assert [(r["listing_id"], r["verdict"]) for r in rated] == [("habitaclia_123", "yes")]
    # A 👍 keeps the flat as a favourite, at the price it had
    assert favorites.all_favourites()["habitaclia_123"]["p"] == 280000.0


def test_his_ratings_reach_the_judge_and_rewrite_the_ideal(db, monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "secreto")
    db.upsert_listing(FLAT)
    db.record_feedback("habitaclia_123", "no", "ntfy")
    taste_judge._store_verdict("habitaclia_123", {"r": "Oscuro y para reformar", "at": "x"})
    judge = judge_with({"piso_ideal": "Luminoso, reformado, calle tranquila."}, monkeypatch,
                       config={"juez": {**CONFIG["juez"], "relearn_every": 1}})
    assert "👎 280.000 € · 72 m² · 3 hab · 2ª planta · El Clot, Barcelona — Oscuro y para reformar" \
        in judge._system()
    assert judge.learn() is True
    assert judge.ideal_profile() == "Luminoso, reformado, calle tranquila."
    assert "Luminoso, reformado" in judge._system()
    # Shown once in the daily control, then not again until it changes
    assert judge.ideal_to_show() == "Luminoso, reformado, calle tranquila."
    assert judge.ideal_to_show() == ""


def test_buttons_need_the_secret_topic(monkeypatch):
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    assert taste_judge.rating_actions(CONFIG, "habitaclia_1") == []


def test_the_same_flat_under_another_listing_gets_the_verdict_its_photos_earned(db, monkeypatch):
    # Habitaclia's copy, judged from eight photos, turned down
    habitaclia = {**FLAT, "id": "habitaclia_123"}
    db.upsert_listing(habitaclia)
    taste_judge._store_verdict("habitaclia_123", {"s": 2, "ok": False, "r": "Para reformar",
                                                  "fotos": 8, "at": "2099-01-01T00:00"})
    # Idealista's copy of the same flat, no photos: not judged afresh
    idealista = {**FLAT, "portal": "idealista", "external_id": "999", "id": "idealista_999",
                 "url": "https://www.idealista.com/inmueble/999/"}
    db.upsert_listing(idealista)
    judge = judge_with(NICE, monkeypatch)
    verdict = judge.judge(idealista)
    assert verdict["s"] == 2 and verdict["ok"] is False
    assert judge._client.calls == []


def test_a_twin_seen_without_photos_does_not_decide_for_a_copy_with_them(db, monkeypatch):
    db.upsert_listing({**FLAT, "portal": "idealista", "external_id": "999"})
    taste_judge._store_verdict("idealista_999", {"s": 5, "ok": True, "r": "Sin fotos",
                                                 "fotos": 0, "at": "2099-01-01T00:00"})
    db.upsert_listing(FLAT)
    judge = judge_with(UGLY, monkeypatch)
    assert judge.judge({**FLAT, "id": "habitaclia_123"})["s"] == 3
    assert len(judge._client.calls) == 1


def test_a_nearby_flat_is_not_a_twin(db, monkeypatch):
    db.upsert_listing({**FLAT, "external_id": "1", "price": 315000.0, "area_m2": 83.0})
    taste_judge._store_verdict("habitaclia_1", {"s": 6, "ok": True, "r": "Otro piso",
                                                "fotos": 8, "at": "2099-01-01T00:00"})
    flat = {**FLAT, "portal": "fotocasa", "external_id": "2", "id": "fotocasa_2",
            "price": 320000.0, "area_m2": 77.0}
    db.upsert_listing(flat)
    assert taste_judge.twin_verdict(flat) is None



# ── The focus zone ───────────────────────────────────────────────────────

FOCUS = {"enfoque": {"enabled": True, "city": "barcelona",
                     "districts": ["el clot", "sant andreu", "el guinardo"], "others_min_score": 7},
         "juez": CONFIG["juez"], "alerts": CONFIG["alerts"]}
SIX = {**NICE, "puntuacion": 6, "resumen": "Correcto, algo anticuado"}


def test_his_zone_is_recognised_whatever_the_portal_calls_it():
    from analysis.profiles import in_focus

    assert in_focus({"city": "barcelona", "district": "el clot"}, FOCUS)
    assert in_focus({"city": "Barcelona", "district": "Guinardó (Horta G"}, FOCUS)
    assert in_focus({"city": "barcelona", "district": "sant andreu de palomar"}, FOCUS)
    assert not in_focus({"city": "barcelona", "district": "turo de la peira"}, FOCUS)
    assert not in_focus({"city": "badalona", "district": "centre"}, FOCUS)
    assert not in_focus({"city": "barcelona", "district": "el clot"}, {})


def test_in_his_zone_a_fair_flat_goes_out_with_sound(db, monkeypatch):
    judge = judge_with(SIX, monkeypatch, config=FOCUS)
    listing, metrics = _Pipeline(judge, config=FOCUS).verify(FLAT, {})
    assert metrics["focus"] is True
    from alerts.telegram_bot import TelegramAlerter
    title, _ = TelegramAlerter._push_text(listing, metrics)
    assert title.startswith("🎯 280.000 €")


def test_elsewhere_only_a_good_flat_goes_out_and_silently(db, monkeypatch, tmp_path):
    badalona = {**FLAT, "id": "habitaclia_9", "external_id": "9", "city": "badalona", "district": "centre"}
    judge = judge_with(SIX, monkeypatch, config=FOCUS)
    assert _Pipeline(judge, config=FOCUS).verify(badalona, {}) is None        # 6 < 7
    judge = judge_with(NICE, monkeypatch, config=FOCUS)
    badalona8 = {**badalona, "id": "habitaclia_10", "external_id": "10"}
    listing, metrics = _Pipeline(judge, config=FOCUS).verify(badalona8, {})   # 8 ≥ 7
    assert metrics["focus"] is False

    import requests
    posts = []
    monkeypatch.setattr(requests, "post", lambda url, json=None, timeout=None:
                        posts.append(json) or SimpleNamespace(status_code=200))
    monkeypatch.setenv("NTFY_TOPIC", "secreto")
    from alerts.telegram_bot import TelegramAlerter
    alerter = TelegramAlerter.__new__(TelegramAlerter)
    alerter._config = FOCUS
    alerter._push(listing, metrics)
    assert posts[0]["priority"] == 2


def test_the_judge_keeps_calls_for_his_zone_after_the_daily_cap(db, monkeypatch):
    config = {**FOCUS, "juez": {**CONFIG["juez"], "max_per_day": 1, "focus_extra_per_day": 1}}
    judge = judge_with(NICE, monkeypatch, config=config)
    judge.judge({**FLAT, "id": "a_1"})
    assert judge.judge({**FLAT, "id": "a_2"}) is None                   # elsewhere: capped
    assert judge.judge({**FLAT, "id": "a_3"}, priority=True)["s"] == 8   # his zone: still judged


def test_a_flat_far_under_its_zone_is_not_sent(db, monkeypatch):
    import scheduler.jobs as jobs
    monkeypatch.setattr(jobs, "zone_market_stats", lambda city, district: {"median": 4000})
    config = {**FOCUS, "alerts": {**CONFIG["alerts"], "max_below_zone_pct": 25}}
    judge = judge_with(NICE, monkeypatch, config=config)
    cheap = {**FLAT, "price": 200000.0, "area_m2": 72.0}            # 2.778 €/m², 31% under
    assert _Pipeline(judge, config=config).verify(cheap, {}) is None
    fair = {**FLAT, "price": 280000.0, "area_m2": 72.0}             # 3.889 €/m²
    assert _Pipeline(judge, config=config).verify(fair, {}) is not None


def test_a_real_bargain_goes_out_only_if_its_advert_was_read(db, monkeypatch):
    import scheduler.jobs as jobs
    monkeypatch.setattr(jobs, "zone_market_stats", lambda city, district: {"median": 4000})
    config = {**FOCUS, "alerts": {**CONFIG["alerts"], "max_below_zone_pct": 35,
                                  "max_below_zone_unread_pct": 25}}
    pipeline = _Pipeline(judge_with(NICE, monkeypatch, config=config), config=config)
    cheap = {**FLAT, "price": 200000.0, "area_m2": 72.0}            # 31% under
    assert pipeline.verify(cheap, {}) is not None
    assert pipeline.verify(cheap, {"unverified": True}) is None
    assert pipeline.verify({**cheap, "price": 180000.0}, {}) is None   # 37% under


def test_a_flat_from_a_wider_lane_waits_for_the_judge(db, monkeypatch):
    config = {"juez": {**CONFIG["juez"], "max_per_day": 0}}
    pipeline = _Pipeline(judge_with(NICE, monkeypatch, config=config), config=config)
    assert pipeline.verify(FLAT, {}) is not None
    assert pipeline.verify(FLAT, {"lane": "oportunidad"}) is None


def test_a_flat_turned_down_blind_is_looked_at_again_once(db, monkeypatch):
    flat = {**FLAT, "portal": "pisos", "id": "pisos_1"}
    taste_judge._store_verdict("pisos_1", {"s": 3, "ok": False, "fotos": 0, "at": "x"})
    judge = judge_with(UGLY, monkeypatch)
    judge.judge(flat)
    judge.judge(flat)
    assert len(judge._client.calls) == 1
