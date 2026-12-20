"""Habitaclia's advert page is read straight from the portal.

20 December: the public reader answered 401 to every request and thirty
Habitaclia flats, Sagrera and Navas among them, were held as unreadable,
although Habitaclia itself was serving their pages to the runner.
"""
from unittest import mock

from ingest import enrich

_PAGE = ("<html><head><meta name='description' content='Venta de piso en Passeig "
         "Universal 50, Horta. 65 m². Consulta los detalles en habitaclia.'></head>"
         "<body class='habitaclia'><nav>Comprar Alquilar Obra nueva</nav><main>"
         "<h1>Piso en venta en Passeig Universal 50</h1>"
         "<p class='m-none whitespace-pre-wrap text-body-1'>Piso 3 habitaciones en Horta, "
         "todo exterior, perfecto estado para entrar a vivir.</p>"
         + "<p>Información del precio y ubicación del barrio de Horta.</p>" * 40 +
         "<script>var x = 'ocupado';</script></main></body></html>")
_PAGE += " " * (20_000 - len(_PAGE))


def _resp(text, status=200):
    return mock.Mock(status_code=status, text=text)


def test_the_page_is_read_without_the_reader():
    calls = []

    def get(url, **kw):
        calls.append(url)
        return _resp(_PAGE)

    with mock.patch("requests.get", side_effect=get):
        text = enrich.fetch_page_text_fallback("https://www.habitaclia.com/comprar/x/d")
    assert "perfecto estado para entrar a vivir" in text
    assert not any("r.jina.ai" in u for u in calls)
    # Scripts are not the advert: their words must not condemn a flat
    assert "ocupado" not in text


def test_a_refused_page_still_falls_back_to_the_reader():
    calls = []

    def get(url, **kw):
        calls.append(url)
        if "r.jina.ai" in url:
            return _resp("Texto del anuncio " * 60)
        return _resp("Forbidden", 403)

    with mock.patch("requests.get", side_effect=get), mock.patch("time.sleep"):
        text = enrich.fetch_page_text_fallback("https://www.idealista.com/inmueble/1/")
    assert text.startswith("Texto del anuncio")
    assert any("r.jina.ai" in u for u in calls)


def test_habitaclia_description_is_the_advert_not_its_meta():
    with mock.patch("requests.get", return_value=_resp(_PAGE)):
        desc = enrich.fetch_description("https://www.habitaclia.com/comprar/x/d")
    assert desc.startswith("Piso 3 habitaciones en Horta")
    assert "Consulta los detalles" not in desc
