"""Unit tests voor services/podcast_editor.py: voorrang, opdracht en keuze. Geen netwerk, geen database."""
import json
from datetime import date

import pytest

from services import podcast_editor as pe
from services import podcast_script as ps
from tests.test_podcast_script import dialogue

pytestmark = pytest.mark.unit
PLAN = {"form": 15, "target_words": 2550}


def item(number, source=None, priority=7.0, words=900, kind="article", topics=("AI",), news=False, **extra):
    return ps.Item(number=number, title=f"Titel {number}", source=source or f"Bron {number}", kind=kind, topics=list(topics),
                   body="samenvatting " * 80, transcript="woord " * words, priority=priority, news=news, id=f"id{number}", **extra)


def material(*items, heard=(), earlier=()):
    return ps.Material(items=list(items), heard=list(heard), earlier=list(earlier),
                       editor=pe.Settings(True, "Houdt van kaas.", []))


def answer(found, own=(), news=(), **extra):
    names = {i.number: pe.code(i) for i in found.items}
    entry = lambda numbers, **more: {"title": f"Over {numbers[0]}", "question": "Hoe zit dat?",
                                     "items": [names.get(n, "s999") for n in numbers], "fit": "sterk", **more}
    listed = {key: ({**value, "items": [names[n] for n in value["items"]]}) for key, value in extra.items()}
    return json.dumps({"title": "Kaas", "candidates": [entry(n) for n in own], "news": [entry(n) for n in news], **listed})


def stories(parsed):
    return [[i.number for i in block.items] for block in parsed[1]["stories"]]


def test_priority_weighs_score_source_and_format():
    formats = {"article": 4.5, "podcast": 8.0, "video": 7.5}
    value = lambda **kw: pe.priority(item(1, **kw), {"bron": 9.0}, formats)
    assert value(score=8) == 9.0 and value(score=8, kind="podcast") == 7.2          # audio scoort van zichzelf hoger
    assert value(source_id="bron", kind="podcast") == 8.2 and value() == 7.0        # bronsgemiddelde, anders 6
    assert value(score=6, weight=8) == 8.2 and value(score=6, level="seldom") == 8.0 and value(score=6, saved=True) == 9.0
    assert value(score=6, words=0, has_summary=False) == 5.0
    assert value(score=8, kind="video", words=300) == 6.5                           # fragment onder de vier minuten
    assert value(score=10, weight=10) == 10.0 and value(score=1, weight=1) == 1.0
    codes = [pe.code(item(n)) for n in range(1, 260)]
    assert len(set(codes)) == 259 and codes != sorted(codes)


def test_two_own_stories_and_one_fixed_place_for_the_news():
    found = material(item(1, priority=9), item(2, priority=8.8), item(3, priority=8.5, topics=["Economics"]),
                     item(4, priority=3, news=True), item(5, priority=3, news=True), item(6, priority=9.5, news=True))
    parsed = pe.parse(answer(found, own=[[1], [2], [3]], news=[[4, 5], [6]]), found, PLAN)
    # Het tweede verhaal komt uit een andere hoek, tenzij het verschil groot is. Nieuws wint op gevolgen, niet op voorrang.
    assert stories(parsed) == [[1], [3], [4, 5]]
    assert [b.importance for b in parsed[1]["stories"]] == [5.0, 4.5, 3.0]
    assert [i.number for i in parsed[1]["tip"].items] in ([2], [6])
    found.items[1].priority = 10
    found.items[2].priority = 7
    assert stories(pe.parse(answer(found, own=[[1], [2], [3]], news=[[4, 5]]), found, PLAN)) == [[2], [1], [4, 5]]


def test_missing_news_or_own_stories_are_filled_from_the_other_side():
    found = material(*[item(n, priority=9 - n) for n in range(1, 5)], *[item(n, news=True) for n in range(5, 8)])
    assert stories(pe.parse(answer(found, own=[[1], [2], [3], [4]]), found, PLAN)) == [[1], [2], [3]]
    assert stories(pe.parse(answer(found, own=[[1]], news=[[5], [6], [7]]), found, PLAN)) == [[1], [5], [6]]
    # Een kandidaat met alleen nieuwsbronnen is nieuws, waar het model hem ook zet.
    assert stories(pe.parse(answer(found, own=[[5], [1], [2], [3]]), found, PLAN)) == [[1], [2], [5]]
    assert pe.parse(answer(found, own=[[1]]), found, PLAN) is None


def test_thin_and_double_material_is_kept_out():
    thin = item(1, priority=10, words=0)
    found = material(thin, item(2, priority=8), item(3, source="Bron 2", priority=7.9), item(4, priority=6), item(5, news=True))
    parsed = pe.parse(answer(found, own=[[1], [2], [3], [4], [2]], news=[[5]]), found, PLAN)
    assert stories(parsed) == [[2], [4], [5]]                   # dun valt af, en één bron draagt niet twee verhalen
    found.items[1].level = "always"                             # hoort hij zelf al
    found.items[3].used = True                                  # zat al in een aflevering
    assert stories(pe.parse(answer(found, own=[[1], [2], [3], [4], [77]], news=[[5]]), found, PLAN)) == [[3], [1], [5]]
    for garbage in ("geen json", "[]", "{}", '{"candidates": "x", "news": [3]}', '{"candidates": [{"items": 5}]}'):
        assert pe.parse(garbage, found, PLAN) is None


def test_a_topic_he_wants_more_of_wins_from_a_slightly_higher_score():
    found = material(item(1, priority=8), item(2, priority=8.5, topics=["Economics"]), item(3, priority=7.6, topics=["Kids"]))
    data = json.loads(answer(found, own=[[1], [2], [3]]))
    assert stories((None, pe.parse(json.dumps(data), found, PLAN)[1])) == [[2], [1], [3]]
    data["candidates"][2]["fit"] = "voorrang"
    assert stories(pe.parse(json.dumps(data), found, PLAN)) == [[3], [2], [1]]
    # Alleen een korte beschrijving draagt geen eigen verhaal zolang er iets beters is.
    found.items[2].transcript, found.items[2].has_summary = "", False
    assert stories(pe.parse(json.dumps(data), found, PLAN)) == [[2], [1]]


def test_longer_forms_get_their_blocks_from_the_rest():
    talk = item(6, kind="podcast", words=5000, priority=7)
    found = material(*[item(n, priority=9 - n / 10) for n in range(1, 4)], item(4, news=True), item(5, news=True), talk,
                     item(7, topics=["Kids"], priority=6), item(8, kind="video", words=4000, priority=5),
                     earlier=["donderdag: Kaas"])
    raw = answer(found, own=[[1], [2], [3], [6], [7], [8]], news=[[4]], theme={"question": "Wie?", "items": [1, 2, 3, 7]},
                 closing={"title": "Kort", "items": [5, 1]}, followup={"title": "Kaas", "what_is_new": "Duurder.", "items": [1]})
    _, outline, report = pe.parse(raw, found, {"form": 60})
    numbers = {kind: [i.number for i in block.items] for kind, block in outline.items() if kind not in ("stories", "reserve")}
    assert numbers == {"theme": [1, 3, 7], "closing": [5], "long": [6], "tip": [8]}       # één gedeeld stuk, geen vervolg op een verhaal
    assert [p["title"] for p in report["passed_over"]] == ["Over 3", "Over 6", "Over 7", "Over 8"]


def test_prompt_shows_profile_priority_and_what_he_hears_himself():
    heard = item(9, source="Ochtendnieuws", level="always")
    found = material(item(1, priority=6), item(2, priority=8.5, kind="podcast", words=3400), item(3, news=True, priority=2), heard=[heard])
    system, user = (m["content"] for m in pe.messages(found, PLAN, date(2026, 12, 26)))
    assert "Houdt van kaas." in system and "zaterdag 26 december" in system and "THEME" not in system and "FOLLOWUP" not in system
    assert not [name for name in ("{profiel}", "{datum}", "{minuten}", "{onderdelen}", "{vorm}") if name in system]
    assert user.index(pe.code(found.items[1])) < user.index(pe.code(found.items[0])) < user.index("HOORT HIJ AL") < user.index("*A Titel 9")
    assert "8,5 | Titel 2 | Bron 2 (podcast, 20 min) | vak | 1080" in user and "(article, nieuwsbron)" in user
    found.earlier = ["donderdag: Kaas"]
    system = pe.messages(found, {"form": 30}, date(2026, 12, 26))[0]["content"]
    assert "THEME" in system and "FOLLOWUP" in system and "what_is_new" in system


async def test_the_whole_chain_with_a_reference_to_his_own_series():
    heard = item(9, source="Ochtendnieuws", level="often")
    found = material(*[item(n) for n in range(1, 4)], item(4, news=True), heard=[heard])
    data = json.loads(answer(found, own=[[1], [2], [3]], news=[[4]]))
    data["candidates"][0]["related"] = ["*A", "Z"]
    seen = []

    class LLM:
        async def call_llm(self, model, messages, temperature=0.7, timeout=0, max_tokens=None, meta=None):
            seen.append((messages, max_tokens))
            if messages[0]["content"] == ps.TITLE:
                return '"Kaas en brood."'
            return json.dumps(data) if "eindredacteur" in messages[0]["content"] else dialogue(700)

    result = await ps.write_script(LLM(), "m", found, 15, day=date(2026, 12, 26))
    meta = result["meta"]
    assert (meta["editor"], meta["outline_source"], result["title"]) == ("nieuw", "model", "Kaas en brood") and seen[0][1] == pe.MAX_TOKENS
    assert meta["blocks"][0]["related"] == ["Ochtendnieuws: Titel 9"] and meta["blocks"][0]["item_ids"] == ["id1"]
    asked = [m[1]["content"] for m, _ in seen[1:-1]]
    assert sum("Ochtendnieuws" in text for text in asked) == 1
    data = {"candidates": []}
    preview = await ps.preview(LLM(), "m", found, 15)
    assert preview["outline_source"] == "terugval" and len(preview["blocks"]) == 3 and preview["usage"]["calls"] == 2


async def test_short_stories_make_room_for_another_subject():
    """28 dec 2026: drie verhalen van samen 1400 woorden, een kwartier van negen minuten en een titel over iets dat afviel."""
    found = material(item(1, priority=9), item(2, priority=8.8), item(3, priority=8.5), item(4, priority=8.2, source="Bron 1"),
                     item(5, priority=8), item(6, words=0, has_summary=False), item(7, news=True))
    reply = answer(found, own=[[1], [2], [3], [4], [5], [6]], news=[[7]])

    class LLM:
        length = 400

        async def call_llm(self, model, messages, temperature=0.7, timeout=0, max_tokens=None, meta=None):
            if messages[0]["content"] == ps.TITLE:
                raise RuntimeError("weg")
            return reply if "eindredacteur" in messages[0]["content"] else dialogue(self.length)

    async def told(length):
        LLM.length = length
        meta = (result := await ps.write_script(LLM(), "m", found, 15, day=date(2026, 12, 28)))["meta"]
        return result["title"], [b["item_ids"][0] for b in meta["blocks"]], [p["title"] for p in meta["report"]["passed_over"]]

    # Stuk 3 is de tip. Stuk 5 gaat voor stuk 4, want van Bron 1 was er al een verhaal; stuk 6 draagt geen verhaal.
    title, blocks, passed = await told(400)
    assert blocks == ["id1", "id2", "id7", "id5", "id4", "id3"] and title == "Over 1"
    assert "Over 5" not in passed and "Over 6" in passed
    assert len((await told(720))[1]) == 4               # lang genoeg: niets erbij


async def test_a_big_event_without_a_story_is_mentioned_with_what_it_means():
    """Han, 28 dec 2026: een korte vermelding met de kern van één goede uitleg volstaat voor wereldnieuws."""
    found = material(*[item(n, priority=9 - n / 10) for n in range(1, 4)], item(4, kind="podcast", priority=5))
    data = json.loads(answer(found, own=[[1], [2], [3]], brief={"title": "Aanval", "items": [4, 1], "meaning": "Olie wordt duurder."}))
    data["candidates"][0]["meaning"] = None
    _, outline, _ = pe.parse(json.dumps(data), found, PLAN)
    assert [i.number for i in outline["brief"].items] == [4] and outline["stories"][0].meaning == ""
    asked = []

    class LLM:
        async def call_llm(self, model, messages, temperature=0.7, timeout=0, max_tokens=None, meta=None):
            asked.append(messages)
            system = messages[0]["content"]
            return json.dumps(data) if "eindredacteur" in system else dialogue(150 if "korte vermelding" in system else 700)

    meta = (await ps.write_script(LLM(), "m", found, 15, day=date(2026, 12, 28)))["meta"]
    assert [b["kind"] for b in meta["blocks"]] == ["story", "story", "story", "brief"]
    assert meta["blocks"][3]["target_words"] == ps.BRIEF_WORDS and meta["blocks"][3]["meaning"] == "Olie wordt duurder."
    assert meta["topics"][3]["title"] == "Aanval (alleen kort genoemd)"         # mag later nog een verhaal worden
    assert sum("Olie wordt duurder." in m[1]["content"] for m in asked) == 1
