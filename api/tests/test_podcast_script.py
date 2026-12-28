import json
import re
from datetime import date

import pytest

from services import podcast_daily as pd
from services import podcast_script as ps
from services.podcast_listener import Listener

pytestmark = pytest.mark.unit


def item(number, depth="summary", fresh=True, source=None, title=None, topics=("AI",), transcript=None, day="2026-12-24"):
    return ps.Item(
        number=number, title=title or f"Titel {number}", source=source or f"Bron {number}", kind="article",
        topics=list(topics), body=" ".join(["samenvatting"] * (80 if depth != "description" else 30)),
        transcript=transcript if transcript is not None else (" ".join(["transcript"] * 900) if depth == "transcript" else ""),
        fresh=fresh, day=day, has_summary=depth != "description")


def material(count=12, depth="summary", older=0, earlier=()):
    items = [item(n, depth) for n in range(1, count + 1)]
    items += [item(count + n, fresh=False, day="2026-12-22") for n in range(1, older + 1)]
    return ps.Material(items=items, digests={"AI": "Wat er vandaag opviel bij AI."}, earlier=list(earlier))


def dialogue(words, extra=""):
    lines, left, turn = [], words, 0
    while left > 0:
        size = min(20, left)
        lines.append(f"{'Mirjam' if turn % 2 == 0 else 'Ruben'}: " + " ".join(["woord"] * size))
        left -= size
        turn += 1
    return "\n".join(lines) + (f"\nRuben: {extra}" if extra else "")


def is_outline(messages):
    return "Antwoord uitsluitend met JSON" in messages[0]["content"]


class FakeLLM:
    """Antwoordt op de redacteursvraag met `outline` en schrijft elk blok op lengte."""

    def __init__(self, outline, block=None):
        self.outline, self.block, self.calls = outline, block, []

    async def call_llm(self, model, messages, temperature=0.7, timeout=180.0, max_tokens=None, meta=None):
        self.calls.append((model, messages))
        if meta is not None:
            meta["usage"] = {"prompt_tokens": 100, "completion_tokens": 50}
        if is_outline(messages):
            return self.outline(messages) if callable(self.outline) else self.outline
        if self.block:
            return self.block(messages)
        return dialogue(int(re.findall(r"ongeveer (\d+) woorden", messages[-1]["content"])[-1]))

    def block_calls(self):
        return [m for _, m in self.calls if not is_outline(m)]


def outline_json(stories, theme=None, **extra):
    data = {"title": "Bril, visum en geheugen", "stories": [
        {"title": f"Verhaal {index}", "question": "Wat is hier de vraag?", "items": numbers, "importance": weight}
        for index, (numbers, weight) in enumerate(stories, 1)]}
    if theme:
        data["theme"] = {"question": "Wie betaalt de bouw?", "items": theme}
    data.update(extra)
    return json.dumps(data)


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    monkeypatch.delenv("PODCAST_DAILY_HOSTS", raising=False)
    monkeypatch.setenv("PODCAST_DAILY_VOICES", "Leda,Puck")


@pytest.mark.parametrize("number, words", [
    (0, "nul"), (7, "zeven"), (16, "zestien"), (21, "eenentwintig"), (22, "tweeëntwintig"),
    (33, "drieëndertig"), (80, "tachtig"), (100, "honderd"), (101, "honderdeen"), (250, "tweehonderdvijftig"),
    (1000, "duizend"), (1500, "vijftienhonderd"), (1995, "negentienhonderdvijfennegentig"),
    (2026, "tweeduizend zesentwintig"), (12500, "twaalfduizend vijfhonderd"),
    (2_000_000, "twee miljoen"), (1_300_000, "één miljoen driehonderdduizend"),
])
def test_number_words(number, words):
    assert ps.number_words(number) == words


@pytest.mark.parametrize("text, spoken", [
    ("Er is 1 ding.", "Er is één ding."),
    ("In 2026 groeide het met 45%.", "In tweeduizend zesentwintig groeide het met vijfenveertig procent."),
    ("Dat kost € 2,5 miljard.", "Dat kost twee komma vijf miljard euro."),
    ("Dat kost $20 per maand.", "Dat kost twintig dollar per maand."),
    ("Ruim 1.250.000 mensen.", "Ruim één miljoen tweehonderdvijftigduizend mensen."),
    ("Claude 4.7 en GPT-5.", "Claude vier punt zeven en GPT-vijf."),
    ("Een foutmarge van 0,05.", "Een foutmarge van nul komma nul vijf."),
    ("Rond 08.00 uur, om 14:30 en om 1:05 uur.", "Rond acht uur, om veertien uur dertig en om één uur vijf."),
    ("Kimi K2.6 en GPT-4o blijven staan.", "Kimi K2.6 en GPT-4o blijven staan."),
])
def test_numbers_to_words(text, spoken):
    assert ps.numbers_to_words(text) == spoken


def test_clean_script_keeps_only_speakable_turns():
    raw = """Hier is het script:

## Verhaal 1
**Mirjam:** Welkom — fijn dat je luistert (lacht). Vandaag 3 onderwerpen.
- ruben: Zie [het stuk](https://example.org/a) van Wired, of https://example.org/b eens.
[muziek]
Mirjam: Het model (dat pas in maart uitkwam en meteen opviel) heet K2.6.
Ruben: ...
Mirjam: Dank je wel.
"""
    script, notes = ps.clean_script(raw)
    assert script.splitlines() == [
        "Mirjam: Welkom, fijn dat je luistert. Vandaag drie onderwerpen.",
        "Ruben: Zie het stuk van Wired, of eens.",
        "Mirjam: Het model, dat pas in maart uitkwam en meteen opviel, heet K2.6.",
        "Mirjam: Dank je wel.",
    ]
    assert notes == ["3 regel(s) zonder spreker weggelaten", "cijfers blijven staan: K2.6"]
    assert pd.parse_script(script)
    # Zonder uitschrijven blijven de cijfers staan, voor de controle tegen de bron.
    assert ps.clean_script("Ruben: Dat kost veel. 100.000 euro per dag.")[0] == "Ruben: Dat kost veel. Honderdduizend euro per dag."
    digits, notes = ps.clean_script("Mirjam: Er staan 4000 kinderen op de lijst, 14,6 procent meer.", spell=False)
    assert digits == "Mirjam: Er staan 4000 kinderen op de lijst, 14,6 procent meer." and notes == []
    assert ps.clean_script("alleen een inleiding\nzonder sprekers") == ("", ["2 regel(s) zonder spreker weggelaten"])


def test_material_strips_the_transcript_appendix_and_marks_reruns():
    rows = [
        {"title": "Ouder stuk", "source": "FD", "kind": "podcast", "summary": "woord " * 80, "description": "",
         "transcript": "", "fresh": False, "day": "2026-12-22", "topics": ["Economics"]},
        {"title": "Essentials: slaap", "source": "Huberman Lab", "kind": "podcast", "summary": "woord " * 80,
         "description": "", "transcript": "", "fresh": True, "day": "2026-12-24", "topics": []},
        {"title": "Best of 2026: slaap", "source": "Science Weekly", "kind": "podcast", "summary": "woord " * 80,
         "description": "", "transcript": "t " * 900, "fresh": True, "day": "2026-12-24", "topics": []},
        {"title": "Gesprek", "source": "Latent Space", "kind": "podcast",
         "summary": "# Kop\n" + "kern " * 70 + "<details><summary>Transcript</summary>" + "ruis " * 5000 + "</details>",
         "description": "", "transcript": "t " * 900, "fresh": True, "day": "2026-12-24", "topics": ["AI"]},
        {"title": "Kort bericht", "source": "Tweakers", "kind": None, "summary": None,
         "description": "<p>" + "bericht " * 20 + "</p>", "transcript": None, "fresh": True, "day": "2026-12-24", "topics": None},
        {"title": "Leeg", "source": "Atlantic", "kind": "article", "summary": "", "description": "te kort",
         "transcript": "", "fresh": True, "day": "2026-12-24", "topics": []},
    ]
    found = ps.build_material(rows)
    assert [(i.number, i.title, i.fresh) for i in found.items] == [
        (1, "Essentials: slaap", True), (2, "Best of 2026: slaap", True), (3, "Gesprek", True), (4, "Kort bericht", True),
        (5, "Ouder stuk", False)]
    found.items = found.items[1:]
    assert "ruis" not in found.items[1].body and len(found.items[1].body.split()) == 71
    assert [i.depth for i in found.items] == ["transcript", "transcript", "description", "summary"]
    assert [i.title for i in found.fresh] == ["Gesprek", "Kort bericht"]       # zonder de herhaling
    assert found.items[2].kind == "article" and found.items[2].topics == []
    assert ps.stats(found) == {"items": 2, "with_transcript": 1, "with_summary": 0, "description_only": 1,
                               "reruns": 1, "heard": 0, "used": 0, "older": 1, "digests": 0, "earlier_topics": 0, "sources": 2,
                               "capacity_words": 1050}


def test_budget_follows_the_length_and_the_material():
    full = ps.budget(15, 170, material(12))                     # 12 x 400 = 4.800 woorden draagkracht
    assert (full["target_words"], full["form"], full["shortened"]) == (2550, 15, False)
    half = ps.budget(30, 170, material(14))
    assert (half["target_words"], half["form"]) == (5100, 30)
    short = ps.budget(60, 170, material(12))                    # een uur vraagt 10.200, er ligt 4.800
    assert (short["wanted_words"], short["target_words"], short["shortened"], short["form"]) == (10200, 4800, True, 30)
    thin = ps.budget(60, 170, material(5))                      # 2.000 woorden: alleen het nieuwsblok
    assert (thin["target_words"], thin["form"]) == (2000, 15)
    deep = ps.budget(60, 170, material(14, "transcript"))       # 14 x 900 = 12.600
    assert (deep["target_words"], deep["form"]) == (10200, 60)
    for too_little in (material(1), ps.Material()):
        with pytest.raises(ps.ScriptError, match="weinig materiaal"):
            ps.budget(15, 170, too_little)


def test_outline_is_validated():
    found = material(10, older=2, earlier=["woensdag 23 december: De Match Act (FD Dagkoers)"])
    found.items[8] = item(9, "transcript", title="Lange aflevering")
    plan = ps.budget(60, 170, material(30, "transcript"))
    raw = "```json\n" + json.dumps({
        "title": "**Vandaag**",
        "stories": [
            {"title": "Eerste", "question": "Waarom nu?", "items": [1, 2, 99, 2], "importance": 5},
            {"title": "", "items": [2, 3], "importance": "veel"},        # 2 is al gebruikt, belang onleesbaar
            {"title": "Oud nieuws", "items": [11]},                       # een stuk van eerder is geen nieuws
            "geen verhaal",
            {"title": "Derde", "items": [4, 5, 6, 7, 8], "importance": 1},
            {"title": "Vierde, te veel", "items": [10]},
        ],
        "theme": {"question": "Wie betaalt?", "items": [1, 4, 11, 12]},
        "closing": {"title": "Slot", "items": [10]},
        "long": {"title": "Lang", "item": 9},
        "leisure": None,
        "tip": {"item": 10, "why": "Vanwege het getal van de dag."},
        "followup": {"title": "De Match Act", "what_is_new": "Trump tekent.", "items": [3]},
    }) + "\n```"
    title, outline = ps.parse_outline(raw, found, plan)
    assert title == "Vandaag"
    assert [[i.number for i in s.items] for s in outline["stories"]] == [[1, 2], [3], [4, 5, 6, 7]]
    assert [s.importance for s in outline["stories"]] == [5.0, 3.0, 1.0]
    assert outline["stories"][1].title == "Titel 3" and outline["stories"][0].question == "Waarom nu?"
    assert [i.number for i in outline["theme"].items] == [1, 4, 11, 12] and outline["theme"].title == "Wie betaalt?"
    assert outline["long"].items[0].title == "Lange aflevering" and "leisure" not in outline
    assert outline["tip"].question == "Vanwege het getal van de dag."
    assert (outline["followup"].title, outline["followup"].question) == ("De Match Act", "Trump tekent.")
    # Een kwartier kent alleen verhalen en een tip; zonder eerdere afleveringen is er geen vervolg.
    found.earlier = []
    _, short = ps.parse_outline(raw, found, ps.budget(15, 170, found))
    assert sorted(short) == ["stories", "tip"]
    # De verdieping vraagt drie stukken van minstens twee bronnen; lang vraagt een transcript.
    weak = json.dumps({"stories": [{"items": [1]}, {"items": [2]}], "theme": {"question": "x", "items": [1, 2]},
                       "long": {"item": 3}})
    _, outline = ps.parse_outline(weak, found, plan)
    assert sorted(outline) == ["stories"]
    for garbage in ("geen json", "[]", '{"stories": "x"}', '{"stories": [{"items": [99]}]}', '{"stories": [{"items": [1]}]}'):
        assert ps.parse_outline(garbage, found, plan) is None


def test_words_follow_importance_and_what_the_material_carries():
    found = material(12)
    plan = ps.budget(15, 170, found)
    stories = [ps.Block("story", "Zwaar", "", found.items[0:3], 5), ps.Block("story", "Middel", "", found.items[3:5], 3),
               ps.Block("story", "Licht", "", found.items[5:6], 1)]
    order = ps.allocate({"stories": stories, "tip": ps.Block("tip", "Tip", "", found.items[6:7])}, plan)
    assert [b.kind for b in order] == ["story", "story", "story", "tip"]
    pool = 2550 * 0.94
    assert [b.words for b in order[:3]] == [750, 750, round(pool / 9 * 1.25)]
    assert order[3].words == round(2550 * 0.06)
    # Een dun stuk krijgt niet meer dan het kan dragen, en een licht verhaal wordt niet opgerekt om de tijd te vullen.
    thin = [ps.Block("story", "Dun", "", [item(1, "description")], 5), ps.Block("story", "Dik", "", found.items[0:4], 1)]
    order = ps.allocate({"stories": thin}, plan)
    assert [b.words for b in order] == [195, round(2550 / 6 * 1.25)]
    # Een half uur: verdieping, slot en een vervolg dat van de verhalen afgaat.
    plan = ps.budget(30, 170, material(14))
    blocks = {"stories": [ps.Block("story", f"V{n}", "", found.items[n:n + 2], 3) for n in range(3)],
              "followup": ps.Block("followup", "Eerder", "nieuw", found.items[9:10]),
              "theme": ps.Block("theme", "Vraag", "", found.items[0:7]),
              "closing": ps.Block("closing", "Slot", "", found.items[10:11])}
    order = ps.allocate(blocks, plan)
    assert [b.kind for b in order] == ["story", "story", "story", "followup", "theme", "closing"]
    stories_pool = 5100 * (0.38 + 0.05) - ps.FOLLOWUP_WORDS      # de tip ontbreekt
    assert order[0].words == round(stories_pool / 3) and order[3].words == 200
    assert order[4].words == round(5100 * 0.50) and order[5].words == round(5100 * 0.07)


def test_numbers_are_checked_against_the_transcript_not_the_summary():
    transcript = ("Want er zijn 4000 kinderen op dit moment op een wachtlijst. Daartegen, 86. De waardering was "
                  "$750 million, computers werden 14,6% duurder, voor 10,000 bedrijven. Het maximum is tien miljoen. "
                  + "vulling " * 200)
    ghaith = ps.Item(1, "Uitspraak over Ghaith, 6 jaar", "NOS", "podcast", [], "Er staan drieduizend kinderen op de lijst (3000).",
                     transcript=transcript)
    check = lambda text: ps.unverified_numbers(text, [ghaith])
    assert check("Ruben: 4000 kinderen, 86 stemmen tegen, 750 miljoen dollar, 14,6 procent, 10.000 bedrijven.") == []
    assert check("Ruben: Er staan 3000 kinderen op de lijst.") == ["3000"]          # staat alleen in de samenvatting
    assert check("Ruben: Het werd 15,6 procent duurder en 87 stemden tegen.") == ["15,6 procent", "87"]
    assert check("Ruben: Hij is 6 en er zijn 3 redenen. Maximaal 10 miljoen.") == []  # kleine telwoorden; tien staat voluit
    assert check("Ruben: Het gaat om 12 miljard.") == ["12 miljard"]
    # Zonder transcript is de samenvatting de bron.
    artikel = ps.Item(2, "Bericht", "Tweakers", "article", [], "De boete is 100.000 euro per dag, tot 18 januari.")
    assert ps.unverified_numbers("Ruben: 100.000 euro per dag, vanaf 18 januari, hooguit 25 dagen.", [artikel]) == ["25"]


def test_passages_keep_the_sentences_with_numbers():
    transcript = ("Begin van het gesprek. " * 40 + "Zonder getal. " * 300
                  + "Er staan 4000 kinderen op de lijst. Dat is veel. " + "Zonder getal. " * 300 + "Het slot kost 86 euro.")
    text = ps.passages(transcript, 1500)
    assert len(text) <= 1600 and text.startswith("Begin van het gesprek.")
    assert "4000 kinderen" in text and "86 euro" in text and "[...]" in text
    assert ps.passages("kort", 1500) == "kort"


def test_passages_cover_the_whole_conversation():
    transcript = " ".join(f"Zin {chr(97 + n // 26 % 26)}{chr(97 + n % 26)} gaat over iets." for n in range(600))
    spoken = [f"Zin {chr(97 + n // 26 % 26)}{chr(97 + n % 26)} gaat" for n in range(600)]
    text = ps.passages(transcript, 4000)
    where = [n for n, start in enumerate(spoken) if start in text]
    assert len(text) <= 4000 * 1.05 and where[0] == 0 and where[-1] == 599
    assert max(b - a for a, b in zip(where, where[1:])) < 90            # nergens een groot gat
    # Ondertiteling zonder leestekens is één lange zin; ook daar komt het slot mee.
    flat = ps.passages("woord " * 5000 + "einde", 3000)
    assert 2000 < len(flat) <= 3200 and flat.endswith("einde") and "[...]" in flat


def test_the_writer_never_talks_about_what_he_read():
    block = ps.Block("story", "Kaas", "Hoe zit dat?", material(1).items, 3, 600)
    system = ps.block_messages(block, [block], ["Mirjam", "Ruben"])[0]["content"]
    assert "Zeg nooit hoeveel je hebt gelezen" in system and "Feiten dragen het verhaal" in system
    script, _ = ps.clean_script("Mirjam: PG vertelt over de PGO.", ["Mirjam", "Ruben"])
    assert script == "Mirjam: Peegee vertelt over de PGO."


def test_block_messages_follow_the_form():
    found = material(6, older=1)
    found.items[0] = item(1, "transcript", source="NOS", title="Uitspraak", transcript="Er zijn 4000 kinderen. " + "woord " * 900)
    stories = [ps.Block("story", "De bril", "Waarom mag hij niet verkocht worden?", found.items[0:2], 4, 700),
               ps.Block("story", "Het visum", "", found.items[2:3], 3, 500)]
    theme = ps.Block("theme", "Wie betaalt de bouw?", "Wie betaalt de bouw?", [found.items[3], found.items[6]], 3, 2000)
    tip = ps.Block("tip", "De Jortcast", "Vanwege de jubelton.", found.items[5:6], 3, 120)
    order = stories + [theme, tip]
    system, user = [m["content"] for m in ps.block_messages(stories[0], order, ["Mirjam", "Ruben"])]
    assert "FD Dagkoers" in system and "Mirjam presenteert" in system and "{a}" not in system and "{b}" not in system
    assert "Geen begroeting, geen datum" in system and "Schrijf getallen in cijfers" in system
    assert "eindigt met de regel 'Mirjam: Dank je wel.'" in system
    assert user.startswith("Verhaal 1 van 2: De bril\nDe vraag van Mirjam: Waarom mag hij niet verkocht worden?")
    assert "ongeveer 700 woorden gesproken tekst is het maximum" in user and "350 woorden is ook goed" in user
    assert "Dit is het begin van de aflevering" in user and "Het visum" in user
    assert "Bron: NOS (article)" in user and "Uit het transcript of de oorspronkelijke tekst:\nEr zijn 4000 kinderen." in user
    second = ps.block_messages(stories[1], order, ["Mirjam", "Ruben"])[1]["content"]
    assert "Verhaal 2 van 2" in second and "zonder overgangszin" in second and "begin van de aflevering" not in second
    system, user = [m["content"] for m in ps.block_messages(theme, order, ["Mirjam", "Ruben"])]
    assert "Toegevoegde Waarde" in system and "gelijkwaardige makers" in system
    assert user.startswith("De vraag: Wie betaalt de bouw?") and "één zin die het nieuwsblok afsluit" in user
    assert "Al verteld" not in user and "Praat nooit over 'de samenvatting'" in system
    assert "Bron: Bron 7 (article), van 2026-12-22" in user
    user = ps.block_messages(tip, order, ["Mirjam", "Ruben"])[1]["content"]
    assert "Eén aflevering om zelf te luisteren: De Jortcast\nWaarom: Vanwege de jubelton." in user
    assert "kort onderdeel aan het eind" in ps.block_messages(tip, order, ["Mirjam", "Ruben"])[0]["content"]
    # Gebruikt de verdieping een stuk uit een verhaal, dan wordt dat niet opnieuw verteld.
    theme.items.append(found.items[0])
    assert "Al verteld in het nieuwsblok: De bril." in ps.block_messages(theme, order, ["Mirjam", "Ruben"])[1]["content"]


async def test_a_quarter_is_three_stories_by_importance_and_a_tip():
    found = material(12)
    llm = FakeLLM(outline_json([([1, 2], 5), ([3], 3), ([4, 5], 2)], tip={"item": 6, "why": "Mooi getal."}))
    result = await ps.write_script(llm, "test-model", found, 15, wpm=170, day=date(2026, 12, 28))
    meta = result["meta"]
    assert result["title"] == "Bril, visum en geheugen" and meta["outline_source"] == "model"
    assert all(model == "test-model" for model, _ in llm.calls) and meta["usage"]["calls"] == 5
    assert [b["kind"] for b in meta["blocks"]] == ["story", "story", "story", "tip"]
    targets = [b["target_words"] for b in meta["blocks"]]
    # Geen verhaal boven de 750 woorden, en verhaal 2 draagt niet meer dan 400 x 1,3. Dan wordt de aflevering korter.
    assert targets == [750, 520, 599, 153]
    lines = result["script"].splitlines()
    assert lines[0] == "Ruben: Dit is Stroom, maandag achtentwintig december."
    assert lines[-1] == "Mirjam: Alles wat we noemden staat in Stroom, met de bron erbij. Tot morgen."
    assert {line.split(":")[0] for line in lines} == {"Mirjam", "Ruben"}
    assert meta["words"] == pd.word_count(pd.parse_script(result["script"])) and meta["notes"] == []
    assert meta["topics"] == [{"title": "Verhaal 1", "sources": ["Bron 1", "Bron 2"]}, {"title": "Verhaal 2", "sources": ["Bron 3"]},
                              {"title": "Verhaal 3", "sources": ["Bron 4", "Bron 5"]}]
    # De redacteur ziet alle stukken en de digests; geen stuk valt af op een score.
    listing = llm.calls[0][1][1]["content"]
    assert all(f"[{n}] Titel {n}" in listing for n in range(1, 13)) and "Thema AI" in listing
    assert "Verdieping" not in llm.calls[0][1][0]["content"]


async def test_half_an_hour_adds_one_question_across_sources():
    found = material(14, older=2, earlier=["woensdag 23 december: De Match Act (FD Dagkoers)"])
    llm = FakeLLM(outline_json([([1], 4), ([2], 3), ([3], 3)], theme=[1, 4, 5, 15],
                               closing={"title": "De paus", "items": [6]}, tip={"item": 7, "why": "x"},
                               followup={"title": "De Match Act", "what_is_new": "Trump tekent.", "items": [8]}))
    result = await ps.write_script(llm, "m", found, 30, wpm=170)
    kinds = [b["kind"] for b in result["meta"]["blocks"]]
    assert kinds == ["story", "story", "story", "followup", "theme", "closing", "tip"]
    theme = result["meta"]["blocks"][4]
    assert theme["question"] == "Wie betaalt de bouw?" and len(theme["sources"]) == 4 and theme["target_words"] == 2080
    editor = llm.calls[0][1]
    assert "Verdieping" in editor[0]["content"] and "Vervolg" in editor[0]["content"]
    assert "Stukken van eerdere dagen" in editor[1]["content"] and "De Match Act (FD Dagkoers)" in editor[1]["content"]
    assert any("Nieuw bij een eerder onderwerp: De Match Act" in m[-1]["content"] for m in llm.block_calls())
    assert abs(result["meta"]["words"] - 5100) < 1400


async def test_wrong_number_gets_one_repair_from_the_transcript():
    found = material(6)
    found.items[0] = ps.Item(1, "Uitspraak", "NOS", "podcast", [], "samenvatting " * 80 + "drieduizend kinderen",
                             transcript="Er zijn 4000 kinderen op een wachtlijst. " + "woord " * 900)
    answers = {"draft": lambda words: dialogue(words - 6, "Er staan 3000 kinderen op de lijst."),
               "repair": lambda words: dialogue(words - 6, "Er staan 4000 kinderen op de lijst.")}

    def block(messages):
        words = int(re.findall(r"ongeveer (\d+) woorden", messages[1]["content"])[-1])
        repairing = "vond ik niet terug" in messages[-1]["content"]
        if repairing:
            assert "3000" in messages[-1]["content"]
        first = messages[1]["content"].startswith("Verhaal 1")
        return answers["repair" if repairing else "draft"](words) if first else dialogue(words)

    llm = FakeLLM(outline_json([([1], 3), ([2], 3)]), block=block)
    result = await ps.write_script(llm, "m", found, 15)
    assert "vierduizend kinderen" in result["script"] and "drieduizend" not in result["script"]
    assert result["meta"]["blocks"][0]["unverified"] == [] and result["meta"]["usage"]["calls"] == 1 + 2 + 1
    # Lukt het herstel niet, dan staat het getal in de meldingen.
    answers["repair"] = answers["draft"]
    result = await ps.write_script(FakeLLM(outline_json([([1], 3), ([2], 3)]), block=block), "m", found, 15)
    assert "Getallen die niet in de bron zijn teruggevonden: Verhaal 1: 3000" in result["meta"]["notes"]


async def test_too_short_block_gets_one_retry_with_the_count():
    answers = iter([dialogue(100), dialogue(800), dialogue(500)])
    llm = FakeLLM(outline_json([([1, 2, 3], 3), ([4], 1)]), block=lambda messages: next(answers))
    result = await ps.write_script(llm, "m", material(6), 15, concurrency=1)
    retry = llm.block_calls()[1]
    assert "Dit zijn 100 woorden; dat is te kort" in retry[-1]["content"] and len(llm.block_calls()) == 3
    assert [b["words"] for b in result["meta"]["blocks"]] == [800, 500] and result["meta"]["notes"] == []


async def test_bad_outline_falls_back_and_unusable_text_fails():
    found = material(6)
    found.items[3] = item(4, "transcript", source="Lange bron")
    llm = FakeLLM("ik weet het niet")
    result = await ps.write_script(llm, "m", found, 15)
    assert result["meta"]["outline_source"] == "terugval" and result["meta"]["usage"]["calls"] == 2 + 3
    assert result["meta"]["blocks"][0]["sources"] == ["Lange bron: Titel 4"]
    silent = FakeLLM(outline_json([([1], 3), ([2], 3)]), block=lambda messages: "Sorry, dat kan ik niet.")
    with pytest.raises(ps.ScriptError, match="geen bruikbare tekst"):
        await ps.write_script(silent, "m", found, 15)


def test_hosts_setting(monkeypatch):
    assert ps.hosts() == ["Mirjam", "Ruben"]
    monkeypatch.setenv("PODCAST_DAILY_HOSTS", "Noor, Bram, Derde")
    assert ps.hosts() == ["Noor", "Bram"]
    monkeypatch.setenv("PODCAST_DAILY_HOSTS", "Alleen")
    assert ps.hosts() == ["Alleen", "Mirjam"]


def rows_for(*titles, source="Bron", kind="podcast", source_kind="podcast", summary="woord " * 80, transcript=""):
    return [{"title": title, "source": source, "kind": kind, "source_kind": source_kind, "summary": summary, "description": "",
             "transcript": transcript, "fresh": True, "day": "2026-12-24", "topics": []} for title in titles]


def test_summary_header_goes_before_anyone_reads_it():
    raw = ("# Dr. Verkeerd: een gesprek\n\n## Metadata\n- **Guest**: Dr. Verkeerd\n- **Date**: 2024\n\n---\n\n"
           "## Key takeaways\n1. **Controle is het knelpunt:** " + "kern " * 70 + "\n\n---\nTweede deel")
    body = ps.build_material(rows_for("Gesprek", summary=raw)).items[0].body
    assert body.startswith("Key takeaways") and "Verkeerd" not in body and "2024" not in body and "Tweede deel" in body
    # Zonder lijn eindigt de kop bij het volgende kopje; zonder kopje blijft de tekst heel.
    assert ps.strip_header("# T\n## Metadata\n- x\n## Kern\ntekst").strip() == "## Kern\ntekst"
    assert ps.strip_header("# T\n## Metadata\n- x") == "# T\n## Metadata\n- x"
    assert ps.strip_header("Kern: gewoon.\n\n---\nmeer") == "Kern: gewoon.\n\n---\nmeer" and ps.strip_header(None) == ""


def test_promos_and_empty_summaries_are_dropped():
    podcasts = rows_for("Luister nu: Nieuwe reeks", "Welcome to the show", "Nieuwe reeks: trailer", "Het beste van 2026", "Gewoon gesprek")
    articles = rows_for("Welcome to the age of agents", "Tweede trailer van de film is uit", "Het beste van twee werelden", kind="article")
    assert [i.title for i in ps.build_material(podcasts + articles).fresh] == [
        "Gewoon gesprek", "Welcome to the age of agents", "Tweede trailer van de film is uit", "Het beste van twee werelden"]
    junk = "Kern: De aangeleverde tekst bevat geen artikel over robots, maar uitsluitend de cookie- en privacymelding. " + "woord " * 80
    assert ps.build_material(rows_for("Robots", summary=junk)).items == []
    real = "De toezichthouder beboet sites om hun cookie- en privacymelding. " + "woord " * 80
    assert len(ps.build_material(rows_for("Boete", summary=real)).items) == 1


def test_what_the_listener_hears_himself_is_never_chosen():
    listener = Listener({"always": ["Nieuws  Vandaag|podcast"], "often": ["het gesprek", 7, ""]})
    rows = (rows_for("Aflevering", source="Nieuws Vandaag ") + rows_for("Bericht", source="Nieuws Vandaag", source_kind="rss")
            + rows_for("Interview", source="Het Gesprek") + rows_for("A", "B", source="Vrij"))
    older = {**rows_for("Oud interview", source="Het Gesprek")[0], "fresh": False}
    found = ps.build_material(rows + [older], listener)
    assert [i.title for i in found.fresh] == ["Bericht", "A", "B"] and ps.stats(found)["heard"] == 2
    assert "Oud interview" not in [i.title for i in found.items]
    text = ps.outline_messages(found, ps.budget(15, 170, material()))[1]["content"]
    assert "Interview" not in text and "Aflevering" not in text
    # Ook als het model toch zo'n nummer noemt.
    numbers = {i.title: i.number for i in found.items}
    raw = outline_json([([numbers["Aflevering"]], 5), ([numbers["Bericht"]], 3), ([numbers["A"]], 3)])
    _, outline = ps.parse_outline(raw, found, {"form": 15})
    assert [s.items[0].title for s in outline["stories"]] == ["Bericht", "A"]
    assert listener.unmatched([("Nieuws Vandaag", "rss")]) == ["Nieuws  Vandaag|podcast", "het gesprek"]
    assert Listener("onzin").level("Nieuws Vandaag") == "" and Listener({"always": "tekst"}).lists["always"] == []


def test_a_long_conversation_carries_more_and_shows_more_transcript():
    long = item(1, transcript="woord " * 9000)
    long.kind = "podcast"
    short = item(2, transcript="woord " * 1000)
    short.kind = "podcast"
    assert (long.carries, short.carries, item(3, "transcript").carries) == (2000, 900, 900)
    long.transcript = "Er zijn 40 dingen. " * 5000
    block = ps.Block("story", "Lang", "", [long], words=1500)
    small = ps.Block("story", "Kort", "", [long], words=200)
    size = lambda b: len(ps.block_messages(b, [b], ["A", "B"])[1]["content"])
    assert size(block) > 28000 and size(small) < 23000
