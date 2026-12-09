"""Unit-tests voor zelf ingestuurde tips (POST /inbox/tips): validatie van de
lijst (services/tips_manual.py) en hoe ingestuurde vermeldingen door de
aggregatie gaan (services/tips_aggregate.py)."""
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from routers.tips import ManualTipsRequest  # noqa: E402
from services.tips_aggregate import aggregate  # noqa: E402
from services.tips_helpers import title_key  # noqa: E402
from services.tips_manual import (  # noqa: E402
    MAX_TIPS, ManualTipsError, clean_manual_tips, list_external_id,
)

pytestmark = pytest.mark.unit


def _tip(title="Paper Tiger", category="film", **kw) -> dict:
    return {"title": title, "category": category, **kw}


def _m(item="lijst", title="Paper Tiger", manual=True, **kw) -> dict:
    m = {"item_id": item, "title_key": title_key(title), "category": "film", "title": title,
         "creator": None, "recommended_by": "Barack Obama", "strength": "strong", "why": None,
         "quote": None, "source": "Ingestuurde tips", "episode": "Favoriete films 2026",
         "published": "2026-12-05", "manual": manual}
    m.update(kw)
    return m


def _w(keep=True, **kw) -> dict:
    w = {"keep": keep, "title": None, "creator": None, "category": None, "confidence": "high"}
    w.update(kw)
    return w


# ---- clean_manual_tips ----

def test_clean_normaliseert_en_vult_aanrader_in():
    out = clean_manual_tips(
        [_tip("  The Odyssey ", "Film", creator=" Christopher Nolan ", why=" "),
         _tip("Dune", "book", recommended_by="Michelle Obama", strength="medium")],
        " Barack Obama ")
    assert out == [
        {"category": "film", "title": "The Odyssey", "title_key": "odyssey",
         "creator": "Christopher Nolan", "recommended_by": "Barack Obama", "strength": "strong",
         "why": None},
        {"category": "book", "title": "Dune", "title_key": "dune", "creator": None,
         "recommended_by": "Michelle Obama", "strength": "medium", "why": None},
    ]


def test_clean_alias_en_dubbelen():
    out = clean_manual_tips([_tip("Obsidian", "app"), _tip("obsidian", "software"),
                             _tip("Dune", "film"), _tip("Dune", "book")])
    # app → software; dezelfde titel in dezelfde categorie telt één keer, in een
    # andere categorie is het een ander werk.
    assert [(t["category"], t["title"]) for t in out] == [
        ("software", "Obsidian"), ("film", "Dune"), ("book", "Dune")]


@pytest.mark.parametrize("tips, fragment", [
    ([], "geen tips"),
    ([_tip("  ")], "Tip 1: titel ontbreekt"),
    ([_tip("Dune"), _tip("!!!")], "Tip 2: '!!!' is geen bruikbare titel"),
    ([_tip("Dune", "toneel")], "onbekende categorie 'toneel'"),
    ([_tip("Dune", "self_promo")], "onbekende categorie"),
    ([_tip("Dune", strength="self_promo")], "onbekende sterkte"),
    ([_tip(f"Film {n}") for n in range(MAX_TIPS + 1)], "Te veel tips"),
])
def test_clean_weigert_met_plek_in_de_lijst(tips, fragment):
    with pytest.raises(ManualTipsError) as exc:
        clean_manual_tips(tips)
    assert fragment in str(exc.value)


def test_clean_overleeft_verkeerde_types():
    with pytest.raises(ManualTipsError) as exc:
        clean_manual_tips([{"title": 123, "category": "film"}])
    assert "titel ontbreekt" in str(exc.value)
    with pytest.raises(ManualTipsError):
        clean_manual_tips([{"title": "Dune", "category": ["film"]}])
    out = clean_manual_tips([{"title": "Dune", "category": "film", "why": ["x"], "creator": 5}])
    assert out[0]["why"] is None and out[0]["creator"] is None


def test_clean_laat_korte_en_vreemde_titels_toe():
    # Bij modeluitvoer vallen deze weg als ruis; wie zelf instuurt weet wat hij bedoelt.
    out = clean_manual_tips([_tip("X"), _tip("Unknown"), _tip("M")])
    assert [t["title_key"] for t in out] == ["x", "unknown", "m"]


def test_lijstsleutel_los_van_hoofdletters_en_leestekens():
    a = list_external_id("Barack Obama's favoriete films van 2026")
    assert a == list_external_id("  barack obama's favoriete films van 2026! ")
    assert a != list_external_id("Barack Obama's favoriete films van 2025")
    assert a.startswith("tips:") and len(a) == 37
    assert list_external_id("???") != list_external_id("!!!")


def test_verzoek_weigert_lege_lijst_en_korte_titel():
    with pytest.raises(ValidationError):
        ManualTipsRequest(list_title="Favorieten", tips=[])
    with pytest.raises(ValidationError):
        ManualTipsRequest(list_title="ab", tips=[_tip()])
    with pytest.raises(ValidationError):
        ManualTipsRequest(list_title="Favorieten", tips=[_tip(strength="heel sterk")])
    ok = ManualTipsRequest(list_title="Favorieten", tips=[_tip()], published="2026-12-05")
    assert ok.dry_run is False and ok.tips[0].strength == "strong"


# ---- aggregatie van ingestuurde vermeldingen ----

def test_ingestuurd_telt_zonder_verificatie():
    key = ("film", title_key("Paper Tiger"))
    for works in ({}, {key: _w(keep=False)}):
        out = aggregate([_m()], works)
        assert [(w["title"], w["episodes"], w["who"]) for w in out] == [
            ("Paper Tiger", 1, ["Barack Obama"])]


def test_afgekeurd_werk_toont_alleen_de_ingestuurde_vermelding():
    key = ("film", title_key("Tony"))
    mentions = [_m(title="Tony"),
                _m(item="afl1", title="Tony", manual=False, source="Show A"),
                _m(item="afl2", title="Tony", manual=False, source="Show B")]
    out = aggregate(mentions, {key: _w(keep=False)})
    assert out[0]["episodes"] == 1 and out[0]["sources"] == ["Ingestuurde tips"]
    # Goedgekeurd: alles telt, en de ingestuurde vermelding staat er gewoon bij.
    out = aggregate(mentions, {key: _w()})
    assert out[0]["episodes"] == 3
    assert set(out[0]["who"]) == {"Barack Obama", "Barack Obama (Show A)", "Barack Obama (Show B)"}


def test_ruisfilters_raken_ingestuurde_tips_niet():
    # Reclametekst in het waarom, maker = aanrader: bij een podcast valt dit weg.
    promo = dict(creator="Barack Obama", why="Gesponsord door niemand, gewoon goed")
    works = {("book", title_key("A Promised Land")): _w()}
    auto = _m(item="afl1", title="A Promised Land", category="book", manual=False,
              source="Show A", **promo)
    assert aggregate([auto], works) == []
    mine = _m(title="A Promised Land", category="book", **promo)
    out = aggregate([auto, mine], works)
    assert out[0]["episodes"] == 1 and out[0]["mentions"][0]["item_id"] == "lijst"


def test_hele_lijst_met_dezelfde_tekst_blijft_staan():
    # Achttien tips uit één lijst met hetzelfde waarom zijn geen sponsor-read.
    mentions = [_m(title=f"Film {n}", why="Staat op de jaarlijst van 2026.",
                   quote="Barack Obama's favorite movies of 2026") for n in range(18)]
    assert len(aggregate(mentions, {})) == 18


def test_terugkerende_ad_regel_geldt_niet_voor_ingestuurd():
    key = ("podcast", title_key("Acquired"))
    auto = [_m(item=f"afl{n}", title="Acquired", category="podcast", manual=False,
               source="Show A") for n in range(4)]
    assert aggregate(auto, {key: _w()}) == []
    mine = [_m(item=f"lijst{n}", title="Acquired", category="podcast") for n in range(4)]
    assert aggregate(mine, {key: _w()})[0]["episodes"] == 4
    # Samen: de ad-vermeldingen vallen nog steeds weg, alleen de ingestuurde blijft.
    out = aggregate(auto + mine[:1], {key: _w()})
    assert out[0]["episodes"] == 1 and out[0]["sources"] == ["Ingestuurde tips"]
    # Uit twee shows is het geen vaste ad; dan telt alles.
    auto[0]["source"] = "Show B"
    assert aggregate(auto + mine[:1], {key: _w()})[0]["episodes"] == 5


def test_label_zonder_aanrader_is_de_bron():
    out = aggregate([_m(recommended_by=None)], {})
    assert out[0]["who"] == ["Ingestuurde tips"]
