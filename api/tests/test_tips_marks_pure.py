"""Unit-tests voor het eigen oordeel over tips en het advies voor Okavango
(services/tips_marks.py): titels terugvinden, soorten, en `build_advice`."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.tips_helpers import title_key  # noqa: E402
from services.tips_marks import (  # noqa: E402
    MarkError, build_advice, clean_situation, flat_key, match_situation, parse_categories,
    resolve_work,
)

pytestmark = pytest.mark.unit


def _w(title, category="film", **kw) -> dict:
    w = {"title": title, "category": category, "title_key": title_key(title), "creator": None,
         "episodes": 1, "score": 3, "who": ["Show A"], "blurb": "Mooi", "sources": ["Show A"]}
    w.update(kw)
    return w


def _m(title, status="want", category="film", **kw) -> dict:
    m = {"title": title, "category": category, "title_key": title_key(title), "creator": None,
         "status": status, "situation": None, "note": None}
    m.update(kw)
    return m


def test_flat_key_houdt_de_ondertitel():
    assert title_key("Mad Max: Fury Road") == "mad max"
    assert flat_key("Mad Max: Fury Road") == flat_key("mad max fury road") == "mad max fury road"
    assert flat_key("The Wire") == flat_key("The-Wire") == "wire" and flat_key(None) == ""


def test_parse_categories():
    assert parse_categories(None) is None and parse_categories("  ") is None
    assert parse_categories("kijken") == {"film", "series", "documentary", "youtube"}
    assert parse_categories("lezen, podcast") == {"book", "comic", "newsletter", "podcast"}
    assert parse_categories("app") == {"software"}
    with pytest.raises(MarkError):
        parse_categories("toneelstuk")


def test_clean_situation():
    assert clean_situation("  Kickr! ") == "kickr"
    assert clean_situation("Met de kids") == "met de kids"
    assert clean_situation("") is None and clean_situation(None) is None


def test_situatie_in_vrije_tekst():
    known = {"kickr", "bank", "kids", "alleen"}
    assert match_situation("Kickr", known) == ("kickr", True)
    assert match_situation("op de Kickr", known) == ("kickr", True)
    assert match_situation("met de kids", known) == ("kids", True)
    # Niet te herleiden: de tekst zelf, als nieuwe situatie.
    assert match_situation("in de trein", known) == ("in de trein", False)
    assert match_situation("kickr of bank", known) == ("kickr of bank", False)
    assert match_situation(None, known) == (None, False)


def test_resolve_exacte_titel_gaat_voor():
    works = [_w("Mad Max"), _w("Mad Max: Fury Road")]
    assert resolve_work("Mad Max Fury Road", "film", [], works)["title"] == "Mad Max: Fury Road"
    assert resolve_work("mad max", "film", [], works)["title"] == "Mad Max"


def test_resolve_vindt_titel_met_en_zonder_ondertitel():
    works = [_w("Mad Max: Fury Road", creator="George Miller"), _w("Dune", "book"), _w("Dune")]
    for title in ("Mad Max: Fury Road", "mad max fury road", "Mad Max"):
        assert resolve_work(title, "film", [], works) == {
            "category": "film", "title_key": "mad max", "title": "Mad Max: Fury Road",
            "creator": "George Miller"}
    assert resolve_work("Onbekende Film", "film", [], works) is None


def test_resolve_categorie_en_verwante_soort():
    works = [_w("The West Wing", "series"), _w("Dune", "book"), _w("Dune")]
    # "film" zeggen bij een serie komt bij de serie uit, niet bij een nieuw werk.
    assert resolve_work("The West Wing", "film", [], works)["category"] == "series"
    # Het boek en de film blijven twee werken.
    assert resolve_work("Dune", "book", [], works)["category"] == "book"
    assert resolve_work("Dune", "film", [], works)["category"] == "film"
    # Een film bij een titel die alleen als boek bestaat: geen match (wordt een nieuw werk).
    assert resolve_work("Project Hail Mary", "film", [], [_w("Project Hail Mary", "book")]) is None


def test_resolve_zonder_categorie():
    works = [_w("The West Wing", "series"), _w("Dune", "book"), _w("Dune")]
    assert resolve_work("west wing", None, [], works)["category"] == "series"
    with pytest.raises(MarkError) as exc:
        resolve_work("Dune", None, [], works)
    assert "book, film" in str(exc.value)
    assert resolve_work("Niets", None, [], works) is None


def test_resolve_eigen_lijst_gaat_voor():
    marks = [_m("Abeltje", "seen", title_key="abeltje")]
    assert resolve_work("abeltje", None, marks, [])["title"] == "Abeltje"


def test_advies_legt_lijst_gezien_en_kandidaten_naast_elkaar():
    works = [_w("The Matrix", episodes=14, who=["A", "B", "C", "D"], blurb="x" * 300),
             _w("Mad Max: Fury Road", who=["99% Invisible"], blurb="Achtervolging"),
             _w("Babe"), _w("Succession", "series"), _w("Dune", "book")]
    marks = [_m("Mad Max: Fury Road", situation="kickr"), _m("Babe", situation="kids"),
             _m("The Thinking Game", category="documentary"),
             _m("The Matrix", "seen", note="top"), _m("Andor", "skip", category="series"),
             _m("Dune", "want", category="book")]
    out = build_advice(works, marks, "Houdt van Sorkin.", categories=parse_categories("kijken"),
                       situation="Kickr", limit=10)
    assert out["profile"] == "Houdt van Sorkin."
    assert out["situations"] == ["kickr", "kids"]
    # Alleen wat bij de Kickr hoort of nergens is ingedeeld; het boek valt buiten "kijken".
    assert [(w["title"], w["situation"]) for w in out["wishlist"]] == [
        ("Mad Max: Fury Road", "kickr"), ("The Thinking Game", None)]
    assert out["wishlist"][0]["recommended_by"] == ["99% Invisible"]
    assert out["wishlist"][0]["why"] == "Achtervolging"
    assert out["wishlist"][1]["recommended_by"] == [] and out["wishlist"][1]["why"] is None
    assert out["seen"] == [{"title": "The Matrix", "category": "film", "note": "top"}]
    assert out["skipped"] == ["Andor"]
    # Kandidaten: alles zonder oordeel binnen de soort.
    assert [c["title"] for c in out["candidates"]] == ["Succession"]
    assert out["candidates"][0]["times_recommended"] == 1


def test_advies_situatie_soepel_en_onbekende_situatie_filtert_niet():
    marks = [_m("Mad Max: Fury Road", situation="kickr"), _m("Babe", situation="kids"),
             _m("Arrival", note="n" * 400)]
    titles = lambda **kw: [w["title"] for w in build_advice([], marks, "", **kw)["wishlist"]]  # noqa: E731
    assert titles(situation="op de Kickr") == ["Mad Max: Fury Road", "Arrival"]
    assert titles(situation="in de trein") == ["Mad Max: Fury Road", "Babe", "Arrival"]
    out = build_advice([], marks, "")
    assert len(out["wishlist"][2]["note"]) == 200


def test_advies_zonder_filters_en_met_zoekterm_en_limiet():
    works = [_w("The Matrix", who=["A", "B", "C"], blurb="b" * 300), _w("Dune", "book"),
             _w("Arrival", creator="Denis Villeneuve"), _w("Severance", "series")]
    out = build_advice(works, [_m("Babe", situation="kids")], "")
    assert [w["title"] for w in out["wishlist"]] == ["Babe"]
    assert len(out["candidates"]) == 4
    first = out["candidates"][0]
    assert first["recommended_by"] == ["A", "B"] and len(first["why"]) == 120
    assert first["why"].endswith("…")
    assert [c["title"] for c in build_advice(works, [], "", q="villeneuve")["candidates"]] == [
        "Arrival"]
    assert [c["title"] for c in build_advice(works, [], "", limit=2)["candidates"]] == [
        "The Matrix", "Dune"]
    assert build_advice(works, [], "", limit=0)["candidates"] == []
