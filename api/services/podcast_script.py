"""Dagpodcast: het script schrijven uit wat er de afgelopen dag in Stroom binnenkwam.

De vorm is die van twee FD-podcasts. Het nieuwsblok volgt Dagkoers: drie verhalen,
elk een gesprek tussen een presentator die vraagt en een redacteur die de stukken
heeft gelezen, met een lengte naar belang. Zonder teasers; de aflevering begint en eindigt met één vaste zin.
Een half uur en een uur voegen daar het deel uit Toegevoegde Waarde aan toe: één
vraag die meerdere bronnen verbindt, door twee gelijkwaardige makers besproken.

De keten: materiaal verzamelen, een redacteursstap die alle stukken ziet en kiest,
per blok uitschrijven, getallen terugzoeken in de bron en de vormcontrole.
Het opnemen zelf staat in `podcast_daily.py`.
"""
import asyncio
import json
import logging
import os
import re
import statistics
import textwrap
from dataclasses import dataclass, field
from datetime import date
from typing import List

from sqlalchemy import text as sql

from services import podcast_daily as pd
from services import podcast_listener as listening
from services.llm_service import parse_llm_json

log = logging.getLogger(__name__)

SCRIPT_LOCK = 73102406
DEFAULT_HOSTS = "Mirjam,Ruben"
DEFAULT_WPM = 170.0                 # gemeten met een rustige toon: 167; zonder: 172 tot 180
STORIES = 3
MAX_STORIES = 5                     # zoveel worden het er als de verhalen korter uitvallen dan gepland
# Aandeel van het woordbudget per blok. 'followup' gaat van de verhalen af als hij er is.
SHARES = {
    15: {"stories": 0.94, "tip": 0.06},
    30: {"stories": 0.38, "theme": 0.50, "closing": 0.07, "tip": 0.05},
    60: {"stories": 0.22, "theme": 0.32, "long": 0.26, "leisure": 0.10, "closing": 0.06, "tip": 0.04},
}
FORM_MIN_WORDS = {30: 3000, 60: 6500}   # draagt het materiaal minder, dan de kortere vorm
MIN_EPISODE_WORDS = 600
MIN_STORY_WORDS = 300
MAX_BLOCK_WORDS = 2600
# Plafond per soort. Verhalen boven de 750 woorden vond de luisteraar meestal te lang, een navertelling
# van 2.500 ook. Bijna alles stopt eerder: het doel is een bovengrens en geen norm.
MAX_WORDS = {"story": 750, "leisure": 750, "long": 1600}
FOLLOWUP_WORDS = 200
BRIEF_WORDS = 150                   # een grote gebeurtenis die geen verhaal is: genoemd, met de kern van één uitleg
MAX_FRESH = 160
MAX_OLDER = 50
OLDER_HOURS = 48
REMEMBER_DAYS = 14                  # zo lang komt een behandeld stuk niet terug
MAX_ITEMS = {"story": 4, "brief": 2, "followup": 2, "theme": 7, "closing": 3, "long": 1, "leisure": 3, "tip": 1}
# Hoeveel woorden gesprek een stuk kan dragen, naar wat Stroom ervan heeft.
POTENTIAL = {"transcript": 900, "summary": 400, "description": 150}
MAX_POTENTIAL = 2000                # een lange aflevering draagt meer, tot dit aantal
WINDOWS = 8                         # plekken in het gesprek waar een fragment vandaan komt
LEAD_CHARS = 400                    # wat de redacteur van elk stuk leest
AUDIO = ("podcast", "video")
RERUN = re.compile(r"\b(?:best of|re-?release|from the vault|herhaling|heruitzending|rebroadcast|encore|rerun)\b|\bessentials:"
                   r"|\bhet beste van 20\d\d\b", re.I)
# Alleen bij podcasts: in een artikeltitel zijn dit gewone woorden.
PROMO = re.compile(r"^(?:luister nu\b|welcome to\b|het beste van\b|(?:trailer|teaser)\b)|\b(?:trailer|teaser)\W*$", re.I)
# De samenvatter kreeg geen tekst, alleen de cookiemelding van de site.
JUNK = re.compile(r"bevat geen (?:artikel|inhoud)[^.]{0,120}\b(?:cookie|privacy|consent)", re.I)
LLM_TIMEOUT = 900.0
LLM_MAX_TOKENS = 20000              # denkmodellen tellen hun denktokens mee
WEEKDAYS = ("maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag")
MONTHS = ("januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus", "september",
          "oktober", "november", "december")


class ScriptError(ValueError):
    """Het script kan niet af; de melding is voor de gebruiker."""


@dataclass
class Item:
    number: int
    title: str
    source: str
    kind: str
    topics: List[str]
    body: str                       # samenvatting, of anders de beschrijving
    transcript: str = ""
    fresh: bool = True              # binnen het venster van deze aflevering
    day: str = ""                   # dag van publicatie, voor stukken van eerder
    has_summary: bool = True
    level: str = ""                 # luisterniveau van de bron, zie podcast_listener
    # Voor de redacteur uit podcast_editor:
    id: str = ""
    source_id: str = ""
    source_kind: str = ""
    weight: int = 5
    score: float = None
    saved: bool = False
    priority: float = 0.0
    news: bool = False
    used: bool = False              # zat al in een eerdere aflevering

    @property
    def depth(self):
        if len(self.transcript.split()) >= 800:
            return "transcript"
        if self.has_summary and len(self.body.split()) >= 60:
            return "summary"
        return "description"

    @property
    def rerun(self):
        return bool(RERUN.search(self.title) or (self.kind == "podcast" and PROMO.search(self.title)))

    @property
    def usable(self):
        """Mag de redacteur dit stuk kiezen?"""
        return not self.rerun and not self.used and self.level not in listening.HEARD

    @property
    def carries(self):
        """Hoeveel woorden gesprek dit stuk draagt; een lang gesprek meer dan een kort."""
        base = POTENTIAL[self.depth]
        if self.depth == "transcript" and self.kind in AUDIO:
            return max(base, min(MAX_POTENTIAL, 400 + len(self.transcript.split()) // 5))
        return base


@dataclass
class Material:
    items: List[Item] = field(default_factory=list)
    digests: dict = field(default_factory=dict)      # themanaam -> digesttekst
    earlier: List[str] = field(default_factory=list)  # onderwerpen uit eerdere afleveringen
    unmatched: List[str] = field(default_factory=list)  # regels uit de luisterlijst zonder bron
    heard: List[Item] = field(default_factory=list)  # afleveringen die de luisteraar zelf hoort, ook van eerder
    editor: object = None           # instellingen van podcast_editor; None = de redacteur hieronder

    @property
    def fresh(self):
        return [item for item in self.items if item.fresh and item.usable]


@dataclass
class Block:
    kind: str                       # story, brief, followup, theme, closing, long, leisure, tip
    title: str
    question: str
    items: List[Item]
    importance: float = 3.0
    words: int = 0
    related: List[Item] = field(default_factory=list)  # aflevering die de luisteraar zelf hoort, om naar te verwijzen
    meaning: str = ""               # wat het verandert voor de wereld, zijn werk of thuis; inschatting van de redacteur


def hosts():
    names = [name.strip() for name in os.environ.get("PODCAST_DAILY_HOSTS", DEFAULT_HOSTS).split(",") if name.strip()]
    return (names + DEFAULT_HOSTS.split(","))[:2] if len(names) < 2 else names[:2]


def window_hours():
    try:
        return max(6, min(72, int(os.environ.get("PODCAST_DAILY_HOURS", "24"))))
    except ValueError:
        return 24


PLAIN_MAX_CHARS = 40_000


def plain(text):
    """Markdown en HTML eruit: het model krijgt leestekst, geen opmaak of links.

    De tekst komt uit feeds van anderen. Daarom eerst afkappen en patronen met
    een bovengrens: een beschrijving vol losse haken kost anders kwadratisch
    veel tijd, en dit draait in de event loop."""
    text = (text or "")[:PLAIN_MAX_CHARS]
    text = re.sub(r"<[^<>]{1,2000}>", " ", text)
    text = re.sub(r"\[([^\[\]]{1,500})\]\([^()]{1,2000}\)", r"\1", text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"^[#>\-*\s]+", "", text, flags=re.M)
    return re.sub(r"[ \t]+", " ", text.replace("**", "").replace("__", "")).strip()


# --- Getallen voluit -------------------------------------------------------

_ONES = ("nul een twee drie vier vijf zes zeven acht negen tien elf twaalf dertien veertien "
         "vijftien zestien zeventien achttien negentien").split()
_TENS = {2: "twintig", 3: "dertig", 4: "veertig", 5: "vijftig", 6: "zestig", 7: "zeventig", 8: "tachtig", 9: "negentig"}


def number_words(n):
    if n < 20:
        return _ONES[n]
    if n < 100:
        tens, one = divmod(n, 10)
        if not one:
            return _TENS[tens]
        return _ONES[one] + ("ën" if one in (2, 3) else "en") + _TENS[tens]
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        return ("" if hundreds == 1 else _ONES[hundreds]) + "honderd" + (number_words(rest) if rest else "")
    if 1100 <= n < 2000:                    # negentienhonderdvijfennegentig: goed als jaartal en als aantal
        hundreds, rest = divmod(n, 100)
        return number_words(hundreds) + "honderd" + (number_words(rest) if rest else "")
    if n < 1_000_000:
        thousands, rest = divmod(n, 1000)
        head = ("" if thousands == 1 else number_words(thousands)) + "duizend"
        return head + (" " + number_words(rest) if rest else "")
    millions, rest = divmod(n, 1_000_000)
    return ("één" if millions == 1 else number_words(millions)) + " miljoen" + (" " + number_words(rest) if rest else "")


_NUMBER = re.compile(r"(?<![\w.,])(\d{1,3}(?:\.\d{3})+|\d+)(?:([.,])(\d+))?(?!\w)")


def _spell(match):
    whole = int(match.group(1).replace(".", ""))
    if whole > 999_999_999:
        return match.group(0)
    words = "één" if whole == 1 and not match.group(3) else number_words(whole)
    if match.group(3):
        fraction = match.group(3)
        tail = " ".join(_ONES[int(d)] for d in fraction) if fraction[0] == "0" or len(fraction) > 2 else number_words(int(fraction))
        words += (" komma " if match.group(2) == "," else " punt ") + tail
    return words


# 08.00 uur en 14:30; een punt telt alleen als kloktijd met 'uur' erachter.
_CLOCK = re.compile(r"(?<![\w.,:])([01]?\d|2[0-3])(?::([0-5]\d)(?![\w:])(?:\s*uur\b)?|\.([0-5]\d)\s*uur\b)")


def _clock(match):
    hour, minute = int(match.group(1)), int(match.group(2) or match.group(3))
    return ("één" if hour == 1 else number_words(hour)) + " uur" + (f" {number_words(minute)}" if minute else "")


def numbers_to_words(text):
    """Losse getallen voluit; cijfers die aan letters vastzitten (K2, GPT-4o) blijven staan."""
    text = re.sub(r"€\s?(\d[\d.,]*\d|\d)((?:\s(?:miljoen|miljard))?)", r"\1\2 euro", text)
    text = re.sub(r"\$\s?(\d[\d.,]*\d|\d)((?:\s(?:miljoen|miljard))?)", r"\1\2 dollar", text)
    text = re.sub(r"(\d)\s?%", r"\1 procent", text)
    text = _CLOCK.sub(_clock, text)
    return _NUMBER.sub(_spell, text)


# Wat de stem anders verkeerd zegt. Hoofdlettergevoelig en alleen als los woord.
SAY = {"PG": "Peegee"}


def pronounceable(text):
    return re.sub(rf"\b(?:{'|'.join(SAY)})\b", lambda match: SAY[match.group(0)], text)


# --- Vormcontrole ----------------------------------------------------------

def clean_script(raw, names=None, spell=True):
    """Maak van modeluitvoer een script dat de stem kan voorlezen.

    Geeft (script, meldingen). Regels zonder spreker vallen weg: een kopje of
    regieaanwijzing hoort niet in de audio, en gokken bij wie een losse zin hoort
    is erger dan hem missen. Met `spell=False` blijven getallen in cijfers staan,
    zodat ze eerst tegen de bron gelegd kunnen worden.
    """
    names = names or hosts()
    canonical = {name.lower(): name for name in names}
    speaker_line = re.compile(r"^\[?(%s)\]?\s*:\s*(.+)$" % "|".join(re.escape(n) for n in names), re.I)
    turns, dropped, long_turns, digits = [], 0, 0, set()
    for line in (raw or "").splitlines():
        line = re.sub(r"^[#>\-*\s]+", "", line.strip()).replace("**", "").replace("__", "").replace("*", "")
        if not line or line.startswith("```"):
            continue
        match = speaker_line.match(line)
        if not match:
            dropped += 1
            continue
        spoken = match.group(2)
        spoken = re.sub(r"\[([^\]]+)\]\((?:[^)]+)\)", r"\1", spoken)          # markdownlink
        spoken = re.sub(r"https?://\S+", "", spoken)
        spoken = re.sub(r"[\[(](?:[^\])]*)[\])]", lambda m: "" if len(m.group(0).split()) <= 3 else ", " + m.group(0)[1:-1] + ",", spoken)
        spoken = re.sub(r"\s*[—–]\s*", ", ", spoken)
        if spell:
            spoken = pronounceable(numbers_to_words(spoken))
        spoken = re.sub(r"\s+", " ", spoken)
        spoken = re.sub(r"(^|[.!?] )([a-zé])", lambda m: m.group(1) + m.group(2).upper(), spoken)
        spoken = re.sub(r"\s+([,.!?])", r"\1", spoken)
        spoken = re.sub(r",\s*([,.!?])", r"\1", spoken).strip(" ,")
        if not re.search(r"\w", spoken):
            continue
        digits.update(token.strip(".,!?;:") for token in re.findall(r"\S*\d\S*", spoken))
        long_turns += len(spoken.split()) > 120
        turns.append((canonical[match.group(1).lower()], spoken))
    notes = []
    if dropped:
        notes.append(f"{dropped} regel(s) zonder spreker weggelaten")
    if long_turns:
        notes.append(f"{long_turns} beurt(en) langer dan 120 woorden")
    if digits and spell:
        notes.append("cijfers blijven staan: " + ", ".join(sorted(digits)[:8]))
    return "\n".join(f"{speaker}: {spoken}" for speaker, spoken in turns), notes


def script_words(script):
    return sum(len(line.partition(":")[2].split()) for line in script.splitlines())


# --- Materiaal -------------------------------------------------------------

def strip_header(summary):
    """De kop van een samenvatting eraf: de titelregel en het blok Metadata, tot en met de lijn.

    Die kop maakt een model en klopt vaak niet: verkeerde gast, verkeerd jaar. Titel,
    bron en datum komen uit de feed. Werkt op de ruwe tekst, dus voor plain()."""
    summary = (summary or "").split("<details>")[0]
    header = re.search(r"^#{1,4}\s*Metadata\b", summary[:1500], flags=re.M | re.I)
    if not header:
        return summary
    end = re.compile(r"^\s*-{3,}\s*$|^(?=#{1,4}\s)", re.M).search(summary, header.end())
    return summary[end.end():] if end else summary


def build_material(rows, listener=None, used=()):
    """Rijen uit de database (of een export daarvan) -> Material. Verse stukken eerst."""
    material, older, listener = Material(), 0, listener or listening.Listener()
    for row in sorted(rows, key=lambda r: not r["fresh"]):
        # De samenvatting eindigt soms met het hele transcript in een uitklapblok.
        summary = plain(strip_header(row["summary"]))[:8000]
        if JUNK.search(summary[:600]):
            continue
        body = summary or plain(row["description"])[:1500]
        if len(body.split()) < 12:
            continue
        fresh = bool(row["fresh"])
        item = Item(
            number=len(material.items) + 1, title=plain(row["title"])[:200], source=row["source"],
            kind=row["kind"] or "article", topics=list(row["topics"] or []), body=body,
            transcript=(row["transcript"] or "").strip(), fresh=fresh, day=str(row["day"] or ""),
            has_summary=bool(summary), level=listener.level(row["source"], row.get("source_kind")),
            id=str(row.get("id") or ""), source_id=str(row.get("source_id") or ""), source_kind=row.get("source_kind") or "",
            weight=row.get("weight") or 5, score=row.get("score"), saved=bool(row.get("saved")))
        item.used = bool(used) and (item.id in used or f"{item.source}: {item.title}" in used)
        if item.level in listening.HEARD and not item.rerun:
            material.heard.append(item)
        # Wat toch niet gekozen mag worden, neemt geen plaats in van wat wel mag.
        if fresh and item.usable and len(material.fresh) >= MAX_FRESH:
            continue
        if not fresh:
            if not item.usable or older >= MAX_OLDER:
                continue
            older += 1
        material.items.append(item)
    return material


def spoken_date(day):
    return f"{WEEKDAYS[day.weekday()]} {day.day} {MONTHS[day.month - 1]}"


async def gather(session, hours=None, day=None):
    """Alles van de laatste uren, plus wat er de twee dagen ervoor lag en wat eerder besproken is."""
    hours = hours or window_hours()
    listener = await listening.load(session)
    rows = (await session.execute(sql("""
        SELECT i.id, i.source_id, s.weight, i.quality_score AS score,
               i.status::text IN ('pinned', 'later') OR EXISTS (SELECT 1 FROM reading_queue q WHERE q.item_id = i.id) AS saved,
               i.title, s.name AS source, s.kind::text AS source_kind, i.format::text AS kind, i.summary, i.description, i.transcript,
               i.published_at >= now() - make_interval(hours => :hours) AS fresh,
               (i.published_at AT TIME ZONE 'Europe/Amsterdam')::date AS day,
               COALESCE((SELECT array_agg(t.name ORDER BY t.name) FROM item_topics it
                         JOIN topics t ON t.id = it.topic_id WHERE it.item_id = i.id), '{}') AS topics
        FROM items i JOIN sources s ON s.id = i.source_id
        WHERE i.published_at >= now() - make_interval(hours => :hours + :older)
          AND i.published_at <= now() + interval '1 hour'
          AND s.active AND i.status::text <> 'archived'
          AND (COALESCE(i.summary, '') <> '' OR COALESCE(i.description, '') <> '')
        ORDER BY fresh DESC, i.published_at DESC
        LIMIT :limit
    """), {"hours": hours, "older": OLDER_HOURS, "limit": MAX_FRESH + MAX_OLDER + 300})).mappings().all()
    earlier = (await session.execute(sql("""
        SELECT day, script_meta FROM podcast_episodes
        WHERE script_meta IS NOT NULL AND day IS NOT NULL AND day >= current_date - CAST(:days AS int)
          AND (CAST(:day AS date) IS NULL OR day < CAST(:day AS date))
        ORDER BY day DESC
    """), {"day": day, "days": REMEMBER_DAYS})).all()
    earlier = [(when, json.loads(meta) if isinstance(meta, str) else (meta or {})) for when, meta in earlier]
    # Wat al in een aflevering zat, komt niet terug. Een tip is geen navertelling en mag nog wel.
    used = {key for _, meta in earlier for block in meta.get("blocks") or [] if block.get("kind") != "tip"
            for key in (block.get("item_ids") or block.get("sources") or [])}
    material = build_material(rows, listener, used)
    if any(listener.lists.values()):
        material.unmatched = await listening.unmatched(session, listener)
    digests = (await session.execute(sql("""
        SELECT t.name, d.markdown FROM topic_digests d JOIN topics t ON t.id = d.topic_id
        WHERE d.window_hours = 24 AND d.item_count > 0 AND COALESCE(d.markdown, '') <> ''
          AND d.generated_at >= now() - make_interval(hours => :hours + 12)
    """), {"hours": hours})).all()
    material.digests = {name: plain(markdown)[:2500] for name, markdown in digests}
    for when, meta in earlier:
        for topic in meta.get("topics") or []:
            sources = ", ".join((topic.get("sources") or [])[:3])
            material.earlier.append(f"{spoken_date(when)}: {topic.get('title', '')}" + (f" ({sources})" if sources else ""))
    settings = await editing().load(session)
    if settings.active:
        sources, formats = await averages(session)
        editing().prepare(material, settings, sources, formats)
    return material


def editing():
    """podcast_editor gebruikt de bouwstenen uit deze module; vandaar pas hier geladen."""
    from services import podcast_editor

    return podcast_editor


async def averages(session):
    """Gemiddelde score per bron en per vorm over dertig dagen."""
    recent = "FROM items WHERE quality_score IS NOT NULL AND published_at >= now() - interval '30 days' GROUP BY 1"
    sources = (await session.execute(sql(f"SELECT source_id::text, avg(quality_score)::float {recent}"))).all()
    formats = (await session.execute(sql(f"SELECT format::text, avg(quality_score)::float {recent}"))).all()
    return {key: value for key, value in sources}, {key: value for key, value in formats}


def capacity_words(items):
    return sum(item.carries for item in items)


def stats(material):
    fresh = material.fresh
    depths = [item.depth for item in fresh]
    return {"items": len(fresh), "with_transcript": depths.count("transcript"),
            "with_summary": depths.count("summary"), "description_only": depths.count("description"),
            "reruns": sum(item.fresh and item.rerun for item in material.items),
            "heard": sum(item.fresh for item in material.heard), "used": sum(item.used for item in material.items),
            "older": sum(not item.fresh for item in material.items),
            "digests": len(material.digests), "earlier_topics": len(material.earlier),
            "sources": len({item.source for item in fresh}), "capacity_words": capacity_words(fresh)}


def budget(minutes, wpm, material):
    """Doel in woorden en de vorm; minder als het materiaal het niet draagt."""
    wanted = round(minutes * wpm)
    capacity = capacity_words(material.fresh)
    target = wanted if capacity >= wanted * 0.85 else capacity
    if target < MIN_EPISODE_WORDS or len(material.fresh) < 2:
        raise ScriptError("Te weinig materiaal in de laatste uren voor een aflevering.")
    form = minutes
    while form > 15 and target < FORM_MIN_WORDS[form]:
        form = 30 if form == 60 else 15
    return {"wanted_words": wanted, "target_words": target, "form": form, "shortened": target < wanted,
            "expected_minutes": round(target / wpm, 1), "wpm": round(wpm)}


async def measured_wpm(session):
    """Het tempo van de laatste opnames; daarmee klopt de lengte steeds beter."""
    rows = (await session.execute(sql("""
        SELECT words, audio_seconds FROM podcast_episodes
        WHERE status = 'ready' AND words >= 1000 AND audio_seconds > 60
        ORDER BY finished_at DESC LIMIT 5
    """))).all()
    if not rows:
        return DEFAULT_WPM
    return min(220.0, max(150.0, statistics.median(words / seconds * 60 for words, seconds in rows)))


# --- De redacteur: kiezen en indelen --------------------------------------

DEPTH_LABEL = {"transcript": "transcript beschikbaar", "summary": "samenvatting", "description": "alleen korte beschrijving"}


def outline_messages(material, plan):
    form = plan["form"]
    per_source, lines = {}, []
    for item in material.fresh:
        seen = per_source[item.source] = per_source.get(item.source, 0) + 1
        line = (f"[{item.number}] {item.title} | {item.source} ({item.kind}) | "
                f"thema: {', '.join(item.topics) or 'geen'} | {DEPTH_LABEL[item.depth]}")
        if seen <= 6:                       # van een bron die veel plaatst, alleen de titels van de rest
            line += "\n    " + item.body[:LEAD_CHARS]
        lines.append(line)
    older = [f"[{item.number}] {item.day} | {item.title} | {item.source}\n    {item.body[:160]}"
             for item in material.items if not item.fresh and item.usable]
    spec = ['"title": "titel van de aflevering, hooguit acht woorden"',
            '"stories": [{"title": "...", "question": "de vraag die de presentator stelt", "items": [1, 4], "importance": 4}]']
    parts = [
        "Je bent eindredacteur van een dagelijkse Nederlandstalige podcast voor één luisteraar. Hij volgt deze "
        "bronnen zelf, maar heeft geen tijd om alles te lezen of te luisteren. Jij ziet alles en kiest; het "
        "uitschrijven gebeurt daarna.",
        f"- Nieuws: precies {STORIES} verhalen. Kies wat vandaag het zwaarst weegt: nieuws met gevolgen, of een "
        "stuk met een inzicht dat de luisteraar nergens anders krijgt. Stukken over dezelfde gebeurtenis horen "
        f"samen in één verhaal, hooguit {MAX_ITEMS['story']}. Geef elk verhaal een belang van 1 tot 5: een "
        "zwaarder verhaal krijgt meer tijd, ze hoeven niet even lang te zijn. Alleen stukken van vandaag.",
    ]
    if form >= 30:
        parts.append(
            "- Verdieping: één vraag die stukken van verschillende bronnen met elkaar verbindt. Het verband moet "
            "echt in de stukken zitten. De verdieping brengt vooral materiaal dat nog niet in een verhaal zit: "
            "hooguit één stuk mag ook in een verhaal voorkomen. Stukken van eerdere dagen mogen erbij. Minstens 3 "
            f"stukken van minstens 2 bronnen, hooguit {MAX_ITEMS['theme']}. Is er geen echt verband, geef dan null.\n"
            "- Slot: één korter onderwerp dat nog niet aan bod kwam. Null mag.")
        spec += ['"theme": {"question": "...", "items": [2, 7, 9]}', '"closing": {"title": "...", "items": [5]}']
    if form >= 60:
        parts.append(
            "- Lang: de beste lange aflevering van vandaag met een transcript, om uitgebreid na te vertellen. "
            "Niet één die al een verhaal is.\n"
            "- Vrije tijd: een stuk over sport, gezondheid, cultuur of wetenschap dat niets met het nieuws te "
            "maken heeft. Null mag.")
        spec += ['"long": {"title": "...", "item": 12}', '"leisure": {"title": "...", "items": [14]}']
    parts.append(
        "- Tip: één aflevering die het waard is om zelf te luisteren, met de reden. Liefst een stuk met een "
        "transcript dat geen verhaal is.")
    spec.append('"tip": {"item": 8, "why": "..."}')
    if material.earlier:
        parts.append(
            "- Vervolg: alleen als een stuk van vandaag nieuwe informatie geeft over een onderwerp uit de lijst "
            "'Eerder besproken'. Anders null.")
        spec.append('"followup": {"title": "het eerdere onderwerp", "what_is_new": "...", "items": [3]}')
    parts.append(
        "Regels:\n"
        "- Een reeks stukken van dezelfde bron met dezelfde boodschap telt als één stuk. Een campagne van één "
        "afzender is op zichzelf geen nieuws.\n"
        "- Laat aankondigingen, aanbiedingen en stukken zonder inhoud liggen.\n"
        "- Spreid over de thema's waar dat kan.\n"
        "- Verzin geen verbanden tussen stukken die niets met elkaar te maken hebben.\n"
        "Antwoord uitsluitend met JSON: {" + ", ".join(spec) + "}")
    user = "Stukken van vandaag:\n\n" + "\n".join(lines)
    if material.digests:
        user += "\n\nWat per thema opviel volgens de dagsamenvattingen:\n\n" + "\n\n".join(
            f"Thema {name}:\n{text[:1200]}" for name, text in material.digests.items())
    if older and form >= 30:
        user += "\n\nStukken van eerdere dagen (alleen voor de verdieping):\n\n" + "\n".join(older)
    if material.earlier:
        user += "\n\nEerder besproken in deze podcast:\n" + "\n".join(f"- {line}" for line in material.earlier[:30])
    return [{"role": "system", "content": "\n".join(parts)}, {"role": "user", "content": user}]


def parse_outline(raw, material, plan):
    """Modeluitvoer -> (titel, blokken per soort). None als er geen bruikbaar nieuwsblok in staat."""
    try:
        data = parse_llm_json(raw)
    except Exception:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("stories"), list):
        return None
    known = {item.number: item for item in material.items if item.usable}

    def block(kind, entry, fresh_only=True):
        if not isinstance(entry, dict):
            return None
        numbers = entry.get("items") if isinstance(entry.get("items"), list) else [entry.get("item")]
        numbers = [n for n in numbers if isinstance(n, int) and not isinstance(n, bool) and n in known
                   and (known[n].fresh or not fresh_only)]
        numbers = list(dict.fromkeys(numbers))[:MAX_ITEMS[kind]]
        if not numbers:
            return None
        try:
            importance = min(5.0, max(1.0, float(entry.get("importance") or 3)))
        except (TypeError, ValueError):
            importance = 3.0
        title = plain(str(entry.get("title") or entry.get("question") or ""))[:140] or known[numbers[0]].title
        question = plain(str(entry.get("question") or entry.get("what_is_new") or entry.get("why") or ""))[:400]
        return Block(kind, title, question, [known[n] for n in numbers], importance)

    used, stories = set(), []
    for entry in data["stories"]:
        if len(stories) >= STORIES or not isinstance(entry, dict):
            continue
        entry = {**entry, "items": [n for n in entry.get("items") or [] if n not in used]}
        story = block("story", entry)
        if story:
            used.update(item.number for item in story.items)
            stories.append(story)
    if len(stories) < 2:
        return None
    outline = {"stories": stories}
    form = plan["form"]
    if form >= 30:
        theme = block("theme", data.get("theme"), fresh_only=False)
        if theme and len(theme.items) >= 3 and len({item.source for item in theme.items}) >= 2:
            outline["theme"] = theme
        outline["closing"] = block("closing", data.get("closing"))
    if form >= 60:
        long = block("long", data.get("long"))
        outline["long"] = long if long and long.items[0].depth == "transcript" else None
        outline["leisure"] = block("leisure", data.get("leisure"))
    outline["tip"] = block("tip", data.get("tip"))
    if material.earlier:
        outline["followup"] = block("followup", data.get("followup"))
    return plain(str(data.get("title") or ""))[:120], {kind: value for kind, value in outline.items() if value}


def fallback_outline(material, plan):
    """Zonder bruikbare indeling van het model: drie stukken met de meeste inhoud, van verschillende bronnen."""
    stories, sources = [], set()
    for item in sorted(material.fresh, key=lambda item: -item.carries):
        if item.source not in sources and len(stories) < STORIES:
            sources.add(item.source)
            stories.append(Block("story", item.title, "", [item]))
    return "", {"stories": stories}


def allocate(outline, plan):
    """Verdeel het woordbudget: verhalen naar belang, elk blok binnen wat zijn stukken dragen."""
    shares, target = dict(SHARES[plan["form"]]), plan["target_words"]
    # Een blok dat ontbreekt, geeft zijn aandeel aan de verhalen.
    shares["stories"] += sum(share for kind, share in shares.items() if kind != "stories" and kind not in outline)
    followup = outline.get("followup")
    if followup:
        followup.words = FOLLOWUP_WORDS
    brief = outline.get("brief")
    if brief:
        brief.words = BRIEF_WORDS

    def cap(block):
        return max(150, min(MAX_WORDS.get(block.kind, MAX_BLOCK_WORDS), round(capacity_words(block.items) * 1.3)))

    def fit(block, wanted, minimum):
        block.words = min(cap(block), max(minimum, round(wanted)))

    stories = outline["stories"]
    pool = target * shares["stories"] - (FOLLOWUP_WORDS if followup else 0) - (BRIEF_WORDS if brief else 0)
    weight = sum(story.importance for story in stories)
    ceiling = {}
    for story in stories:
        wanted = pool * story.importance / weight
        fit(story, wanted, MIN_STORY_WORDS)
        # Vrijgekomen woorden rekken een licht verhaal niet op: hooguit een kwart erbij.
        ceiling[id(story)] = min(cap(story), max(story.words, round(wanted * 1.25)))

    def most(block):
        return ceiling.get(id(block), cap(block))
    for kind in ("theme", "long", "leisure", "closing", "tip"):
        if kind in outline:
            fit(outline[kind], target * shares[kind], 60)
    # Wat een blok niet kan dragen, gaat naar blokken met ruimte: eerst de verhalen, naar belang.
    placed = stories + [outline[kind] for kind in ("brief", "followup", "theme", "long", "leisure", "closing", "tip") if kind in outline]
    left = target - sum(block.words for block in placed)
    for group in (stories, [outline[kind] for kind in ("theme", "long", "leisure") if kind in outline]):
        while left >= 50:
            room = [block for block in group if block.words < most(block)]
            if not room:
                break
            weight, share = sum(block.importance for block in room), left
            for block in room:
                extra = min(most(block) - block.words, max(1, round(share * block.importance / weight)), left)
                block.words += extra
                left -= extra
    order = stories + [outline[kind] for kind in ("brief", "followup", "theme", "long", "leisure", "closing", "tip") if kind in outline]
    return order


# --- Getallen terugzoeken in de bron --------------------------------------

_DRAFT_NUMBER = re.compile(r"(?<![\w.,])(\d{1,3}(?:\.\d{3})+|\d+)(?:,(\d+))?(?!\w)(?:\s+(procent|miljoen|miljard|biljoen|euro|dollar))?")


def _evidence(item):
    """Waar een getal moet terugkomen. Met een transcript telt de samenvatting niet mee:
    die is door een model gemaakt en zit er soms naast."""
    source = item.transcript if len(item.transcript.split()) >= 150 else item.body
    return f"{item.title} {source}".lower()


def unverified_numbers(script, items):
    """Getallen in het concept die in geen van de bronnen van dit blok terugkomen."""
    evidence = " ".join(_evidence(item) for item in items)
    compact = re.sub(r"[\s.,]", "", evidence)
    missing = []
    for match in _DRAFT_NUMBER.finditer(script):
        whole, fraction, unit = match.group(1).replace(".", ""), match.group(2), match.group(3)
        value = int(whole)
        if value < 13 and not fraction and not unit:      # telwoorden in lopende tekst
            continue
        if fraction:
            found = re.search(rf"(?<!\d){whole}[.,]{fraction}(?!\d)", evidence)
        else:
            words = number_words(value).replace(" ", "")
            found = re.search(rf"(?<![\d.,]){whole}(?![\d]|[.,]\d)", evidence) or (
                value >= 1000 and re.search(rf"(?<!\d){value:,}(?!\d)".replace(",", "[., ]"), evidence)) or (
                len(words) > 3 and words in compact)
        token = match.group(0).strip()
        if not found and token not in missing:
            missing.append(token)
    return missing


def passages(transcript, budget):
    """Fragmenten uit het hele transcript: het begin, het slot, stukken op gelijke afstand
    daartussen en zinnen met getallen. Een punt laat in het gesprek telt zo ook mee."""
    if len(transcript) <= budget:
        return transcript
    pieces, width = [], min(400, max(80, budget // 25))
    for sentence in re.split(r"(?<=[.!?])\s+", transcript):
        # Automatische ondertiteling heeft soms geen leestekens; dan is alles één zin.
        pieces += textwrap.wrap(sentence, width) if len(sentence) > width else [sentence]
    count, chosen, size = len(pieces), set(), 0

    def take(indices, share):
        nonlocal size
        limit = min(budget, size + round(budget * share))
        for index in indices:
            if index in chosen:
                continue
            if size + len(pieces[index]) + 1 > limit:
                break
            chosen.add(index)
            size += len(pieces[index]) + 1

    take(range(count), 0.25)
    take(range(count - 1, -1, -1), 0.15)
    for window in range(1, WINDOWS + 1):
        take(range(count * window // (WINDOWS + 1), count), 0.4 / WINDOWS)
    numbers = [index for index, piece in enumerate(pieces) if re.search(r"\d", piece)]
    spread = [index for offset in range(WINDOWS) for index in numbers[offset::WINDOWS]]
    take([near for index in spread for near in (index, index - 1, index + 1) if 0 <= near < count], 1.0)
    text, previous = [], -1
    for index in sorted(chosen):
        text.append(("" if previous == index - 1 else "[...] ") + pieces[index])
        previous = index
    return " ".join(text)


# --- Uitschrijven ----------------------------------------------------------

RULES = (
    "Regels:\n"
    "- Gebruik alleen feiten uit het materiaal. Verzin geen cijfers, namen, citaten of verbanden. Wat er niet "
    "staat, laat je weg, zonder dat te melden. Alleen als het voor de luisteraar uitmaakt, zeg je één keer dat "
    "iets onbekend of niet bevestigd is, bijvoorbeeld bij een beschuldiging.\n"
    "- Het transcript bestaat soms uit fragmenten, gescheiden door [...]. Zeg nooit hoeveel je hebt gelezen of "
    "gehoord, en beweer niets over wat er tussen de fragmenten gebeurt.\n"
    "- Feiten dragen het verhaal. Een mening geef je kort weer, met de naam van wie haar heeft, en je bouwt er "
    "geen verhaal op.\n"
    "- Bij een stuk met een transcript geldt het transcript. De samenvatting is door een model gemaakt en bevat "
    "soms fouten in namen en getallen. Spel namen zoals in de titel.\n"
    "- Noem de bron bij naam wanneer een stuk ter sprake komt, en opnieuw als een andere bron aan de beurt is. "
    "Heet de bron 'Inbox', noem dan de titel van het stuk.\n"
    "- Voor de luisteraar bestaan alleen de bronnen: de krant, de podcast, de aflevering. Praat nooit over 'de "
    "samenvatting', 'het transcript', 'het materiaal' of 'de stukken die ik kreeg'.\n"
    "- De voorbeeldzinnen hieronder of hierboven zijn er alleen voor de toon. Neem ze niet over.\n"
    "- Zeg het erbij als iets een eigen inschatting is.\n"
    "- Spreektaal, Nederlands uit Nederland, rustig en zakelijk. Geen marketingtaal, geen stellingen in de vorm "
    "'niet dit, maar dat', geen slotzin die samenvat of een wijsheid meegeeft.\n"
    "- Schrijf getallen in cijfers, zoals 4000, 14,6 procent en 2028. Ze worden daarna automatisch voluit gezet. "
    "Geen haakjes, geen opsommingen, geen opmaak, geen webadressen, geen regieaanwijzingen.\n"
    "- Geen begroeting, geen datum, geen aankondiging van wat er nog komt en geen afscheid.\n"
    "- Uitvoer: alleen regels in de vorm '{a}: tekst' of '{b}: tekst'. Geen kopjes en geen toelichting."
)
INTERVIEW = (
    "Je schrijft één verhaal voor het nieuwsblok van een dagelijkse podcast voor één luisteraar, in de vorm van "
    "FD Dagkoers. {a} presenteert. {b} is de redacteur die de stukken heeft gelezen of beluisterd.\n"
    "Opbouw: {a} leidt in met drie tot vijf zinnen. Wat is er gebeurd, waarom doet het ertoe, uit welke bronnen "
    "komt het. De inleiding eindigt met de eerste vraag aan {b}. Daarna vraag en antwoord. De vragen van {a} "
    "zijn kort en hebben inhoud: de vraag die de luisteraar zou stellen, een tegenwerping, of wat het in de "
    "praktijk betekent. {b} antwoordt in 40 tot 120 woorden, concreet, met de details uit de stukken. Het "
    "verhaal eindigt met de regel '{a}: Dank je wel.'\n"
    "Voorbeeld van de toon:\n"
    "{a}: De Kamer had wel een argument. Er staan meer kinderen op een wachtlijst.\n"
    "{b}: 4000, volgens de NOS. Het CDA zei: dan geef je deze jongen voorrang boven al die anderen. Dat is een "
    "verdedigbare afweging. Alleen ging de rechter daar niet over. Die keek naar één dossier waarin de staat "
    "zelf al ja had gezegd.\n"
)
CONVERSATION = (
    "Je schrijft het verdiepende deel van een dagelijkse podcast voor één luisteraar, in de vorm van de podcast "
    "Toegevoegde Waarde van het FD. {a} en {b} zijn hier gelijkwaardige makers. Ze hebben de stukken gelezen en "
    "leggen ze naast elkaar.\n"
    "Opbouw: ze gaan de bronnen één voor één langs. Wie zegt wat, met de getallen erbij, en wat dat betekent voor "
    "de vraag. Ze vragen bij elkaar door. Minstens één keer wantrouwt de één een bron en zegt waarom, en "
    "antwoordt de ander met wat er feitelijk in het stuk staat. Blijft de kern van de vraag open, dan zeggen ze dat één keer. "
    "Advies van een bron geven ze weer als advies van die bron; zelf geven ze geen advies. Het deel eindigt "
    "zonder samenvatting.\n"
    "Voorbeeld van de toon:\n"
    "{b}: Toch heb ik moeite met Dalio, en ik zal zeggen waarom. Hij heeft een boek te verkopen en hij zegt dit "
    "al jaren. Wie lang genoeg een crisis voorspelt, krijgt een keer gelijk.\n"
    "{a}: Dat mag je vinden. Maar de getallen komen uit de Amerikaanse begroting en niet uit zijn boek. De "
    "overheid geeft per jaar ongeveer 7 biljoen dollar uit en krijgt er 5 binnen.\n"
    "{b}: Goed, dat geef ik je. Het is een rekensom waarvan niemand de uitkomst wil horen.\n"
)
SHORT = (
    "Je schrijft een kort onderdeel aan het eind van een dagelijkse podcast voor één luisteraar. {a} en {b} zijn "
    "de twee makers. Houd het bij wat de bron zegt, in een paar beurten, zonder discussie.\n"
)
MENTION = (
    "Je schrijft een korte vermelding na de verhalen van een dagelijkse podcast voor één luisteraar. {a} en {b} "
    "zijn de twee makers. {a} zegt in één of twee zinnen wat er in de wereld gebeurd is. {b} vat in drie tot vijf "
    "zinnen de kern samen van de aflevering of het artikel dat het uitlegt, met de naam van de bron en van wie er "
    "spreekt, en zegt dat het daar uitgebreider te horen of te lezen is. Geen discussie.\n"
)
FORM = {"story": INTERVIEW, "followup": INTERVIEW, "leisure": INTERVIEW,
        "theme": CONVERSATION, "long": CONVERSATION, "closing": SHORT, "tip": SHORT, "brief": MENTION}
BODY_BUDGET = {"story": 3500, "brief": 3000, "followup": 2500, "leisure": 3500, "theme": 2200, "long": 5000, "closing": 2500, "tip": 1500}
TRANSCRIPT_BUDGET = {"story": 20000, "brief": 12000, "followup": 6000, "leisure": 20000, "theme": 8000, "long": 40000, "closing": 4000, "tip": 6000}


SHORTEST = 0.5                      # korter dan dit deel van het maximum is te mager


def block_messages(block, order, names):
    a, b = names
    stories = [other for other in order if other.kind == "story"]
    length = (f"Lengte: ongeveer {block.words} woorden gesproken tekst is het maximum. Stop zodra het punt gemaakt is; "
              f"{round(block.words * SHORTEST)} woorden is ook goed. Elke vraag brengt iets nieuws; geen herhaling, "
              "geen zijpaden.")
    if block.kind == "story":
        position = stories.index(block)
        brief = [f"Verhaal {position + 1} van {len(stories)}: {block.title}"]
        if block.question:
            brief.append(f"De vraag van {a}: {block.question}")
        brief.append(length)
        brief.append("Dit is het begin van de aflevering. Begin meteen met de inleiding van het verhaal."
                     if position == 0 else "Begin meteen met de inleiding van dit verhaal, zonder overgangszin.")
        others = [other.title for other in stories if other is not block]
        if others:
            brief.append("De andere verhalen vandaag, alleen noemen bij een echt verband: " + "; ".join(others) + ".")
    elif block.kind == "followup":
        brief = [f"Nieuw bij een eerder onderwerp: {block.title}", f"Wat er nieuw is: {block.question}", length,
                 f"{a} zegt in één zin dat dit eerder aan bod kwam en vraagt wat er nieuw is."]
    elif block.kind == "theme":
        told = [story.title for story in stories if any(item in block.items for item in story.items)]
        brief = [f"De vraag: {block.question or block.title}", length,
                 f"{a} begint met één zin die het nieuwsblok afsluit, stelt dan de vraag en noemt in één zin uit "
                 "welke bronnen ze putten."]
        if told:
            brief.append("Al verteld in het nieuwsblok: " + "; ".join(told) + ". Vertel dat niet opnieuw; verwijs er "
                         "hooguit in één zin naar en ga door op wat het voor deze vraag betekent.")
    elif block.kind == "long":
        brief = [f"Navertelling van één lange aflevering: {block.title}", length,
                 "Vertel na wat er gezegd is, met letterlijke uitspraken uit het transcript, wat het sterkste "
                 "punt is en waar je het mee oneens kunt zijn. Zeg aan het begin welke aflevering het is."]
    elif block.kind == "brief":
        brief = [f"Kort genoemd: {block.title}", length, "Begin meteen met wat er gebeurd is, zonder overgangszin."]
    elif block.kind == "leisure":
        brief = [f"Voor de vrije tijd: {block.title}", length, "Begin met één overgangszin naar iets heel anders."]
    elif block.kind == "closing":
        brief = [f"Kort slotonderwerp: {block.title}", length, "Begin met één overgangszin."]
    else:
        brief = [f"Eén aflevering om zelf te luisteren: {block.title}", f"Waarom: {block.question}", length,
                 f"{a} noemt de aflevering, van wie hij is en waarom hij het luisteren waard is, met één of twee "
                 f"concrete details. {b} reageert kort. Geen afscheid; dat volgt vanzelf."]
    if block.meaning:
        brief.append("Wat dit betekent, volgens onze eigen inschatting: " + block.meaning + " Laat dit in één vraag en "
                     "één kort antwoord terugkomen, of in één zin als het onderdeel kort is. Dat het een inschatting is, hoor "
                     "je aan woorden als 'waarschijnlijk' of 'dat kan'; gebruik geen vaste formule als 'onze "
                     "inschatting is'. Nuchter: geen raad, geen dreiging, en spreek de luisteraar niet aan op zijn "
                     "baan of gezin.")
    for item in block.related:
        brief.append(f"De luisteraar volgt {item.source} zelf. Laat {b} in één zin zeggen dat de aflevering "
                     f"'{item.title}' hierop aansluit, zonder te vertellen wat erin zit.")
    material = []
    # Een langer blok krijgt meer transcript te zien, ongeveer twintig tekens per gevraagd woord.
    budget_chars = max(TRANSCRIPT_BUDGET[block.kind], round(20 * block.words / len(block.items)))
    for item in block.items:
        text = f"Bron: {item.source} ({item.kind})" + ("" if item.fresh else f", van {item.day}")
        text += f"\nTitel: {item.title}\nSamenvatting, door een model gemaakt:\n{item.body[:BODY_BUDGET[block.kind]]}"
        if len(item.transcript.split()) >= 150:
            text += f"\n\nUit het transcript of de oorspronkelijke tekst:\n{passages(item.transcript, budget_chars)}"
        material.append(text)
    system = (FORM[block.kind] + RULES).replace("{a}", a).replace("{b}", b)
    user = "\n".join(brief) + "\n\nMateriaal:\n\n" + "\n\n---\n\n".join(material)
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def _ask(llm, model, messages, usage, temperature=0.7, max_tokens=LLM_MAX_TOKENS):
    from pipeline.digest_model_map import resolve_model

    meta = {}
    answer = await llm.call_llm(resolve_model(model), messages, temperature=temperature,
                                timeout=LLM_TIMEOUT, max_tokens=max_tokens, meta=meta)
    if meta.get("finish_reason") == "length":
        log.warning("Dagpodcast: antwoord van %s afgekapt op %s tokens", model, max_tokens)
    used = meta.get("usage") or {}
    usage["calls"] += 1
    usage["prompt_tokens"] += int(used.get("prompt_tokens") or 0)
    usage["completion_tokens"] += int(used.get("completion_tokens") or 0)
    return answer or ""


async def write_block(llm, model, block, order, names, usage):
    """Schrijf één blok: concept, zo nodig één herkansing op lengte, daarna de getallen nalopen.
    Geeft (script, meldingen, woorden, niet teruggevonden getallen)."""
    messages = block_messages(block, order, names)
    best = None
    for attempt in range(2):
        try:
            draft, notes = clean_script(await _ask(llm, model, messages, usage), names, spell=False)
        except Exception as exc:
            log.warning("Dagpodcast blok %s poging %s faalde (%s)", block.title, attempt + 1, type(exc).__name__)
            continue
        words = script_words(draft)
        if words and (best is None or abs(words - block.words) < abs(best[2] - block.words)):
            best = (draft, notes, words)
        if block.words * SHORTEST * 0.9 <= words <= block.words * 1.2:
            break
        if words:
            direction = "te kort" if words < block.words else "te lang"
            messages = messages + [
                {"role": "assistant", "content": draft},
                {"role": "user", "content": f"Dit zijn {words} woorden; dat is {direction}. Schrijf het opnieuw met "
                 f"ongeveer {block.words} woorden. "
                 + ("Ga dieper op het materiaal in; verzin niets erbij." if words < block.words else "Schrap bijzaken.")},
            ]
    if best is None:
        raise ScriptError(f"Het model gaf geen bruikbare tekst voor het onderdeel {block.title}.")
    draft, notes, words = best
    missing = unverified_numbers(draft, block.items)
    if missing:
        try:
            repaired, repair_notes = clean_script(await _ask(llm, model, block_messages(block, order, names) + [
                {"role": "assistant", "content": draft},
                {"role": "user", "content": "Deze getallen vond ik niet terug in het transcript of de oorspronkelijke "
                 "tekst: " + ", ".join(missing) + ". Zoek ze op in het materiaal; het transcript gaat voor op de "
                 "samenvatting. Geef het hele onderdeel opnieuw en pas alleen de zinnen met deze getallen aan: "
                 "verbeter het getal, of laat het weg als het er niet staat."},
            ], usage, temperature=0.3), names, spell=False)
            still = unverified_numbers(repaired, block.items)
            if script_words(repaired) >= words * 0.8 and len(still) < len(missing):
                draft, notes, words, missing = repaired, repair_notes, script_words(repaired), still
        except Exception as exc:
            log.warning("Dagpodcast blok %s: herstel van getallen faalde (%s)", block.title, type(exc).__name__)
    script, _ = clean_script(draft, names)
    return script, notes, script_words(script), missing


async def edit(llm, model, material, plan, usage, day=None):
    """De redacteursstap. Geeft (titel, blokken per soort, herkomst, verslag)."""
    from datetime import date

    new = editing() if material.editor else None
    parsed, source = None, "model"
    for attempt in range(2):
        try:
            if new:
                parsed = new.parse(await _ask(llm, model, new.messages(material, plan, day or date.today()), usage,
                                              temperature=0.2 + 0.2 * attempt, max_tokens=new.MAX_TOKENS), material, plan)
            else:
                parsed = parse_outline(await _ask(llm, model, outline_messages(material, plan), usage,
                                                  temperature=0.4 + 0.2 * attempt), material, plan)
        except Exception as exc:
            log.warning("Dagpodcast indeling poging %s faalde (%s)", attempt + 1, type(exc).__name__)
        if parsed:
            break
    if not parsed:
        source, parsed = "terugval", new.fallback(material) if new else fallback_outline(material, plan)
    title, outline, report = (*parsed, {})[:3]
    if len(outline["stories"]) < 2:
        raise ScriptError("Te weinig bruikbare stukken voor een nieuwsblok.")
    return title, outline, source, report


def describe(block):
    return {"kind": block.kind, "title": block.title, "question": block.question, "importance": block.importance,
            "target_words": block.words, "sources": [f"{item.source}: {item.title}" for item in block.items],
            "item_ids": [item.id for item in block.items if item.id], "priority": [item.priority for item in block.items],
            "related": [f"{item.source}: {item.title}" for item in block.related], "meaning": block.meaning}


async def preview(llm, model, material, minutes, wpm=DEFAULT_WPM):
    """Alleen de keuze en de woordverdeling."""
    usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
    plan = budget(minutes, wpm, material)
    title, outline, source, report = await edit(llm, model, material, plan, usage)
    return {"editor": "nieuw" if material.editor else "oud", "outline_source": source, "title": title, "plan": plan,
            "material": stats(material), "blocks": [describe(block) for block in allocate(outline, plan)],
            "report": report, "usage": usage}


TITLE = ("Je bedenkt de titel van één aflevering van een dagelijkse Nederlandstalige podcast. Hooguit acht woorden, "
         "zakelijk, gewoon Nederlands, zonder uitroep. Noem twee of drie van de onderwerpen hieronder en niets anders. "
         "Antwoord met alleen de titel.")


async def make_title(llm, model, stories, usage):
    """De titel, pas als vaststaat wat erin zit. Zonder bruikbaar antwoord de titel van het eerste verhaal."""
    try:
        answer = await _ask(llm, model, [{"role": "system", "content": TITLE},
                                         {"role": "user", "content": "\n".join(f"- {story.title}" for story in stories)}],
                            usage, temperature=0.4)
        title = plain(answer).strip(" \"'.")
        if 2 <= len(title.split()) <= 12 and len(title) <= 120:
            return title
    except Exception as exc:
        log.warning("Dagpodcast: titel maken faalde (%s)", type(exc).__name__)
    return stories[0].title


async def fill(write, outline, order, written, target):
    """Vallen de verhalen korter uit dan gepland, dan komt er een onderwerp bij in plaats van uitgerekte tekst."""
    reserve = list(outline.get("reserve") or [])
    while reserve:
        missing = target - sum(part[2] for part in written)
        place = sum(block.kind == "story" for block in order)
        if missing < MIN_STORY_WORDS or place >= MAX_STORIES:
            break
        block = reserve.pop(0)
        block.words = min(missing, MAX_WORDS["story"], round(capacity_words(block.items) * 1.3))
        try:
            part = await write(block, order[:place] + [block] + order[place:])
        except ScriptError as exc:
            log.warning("Dagpodcast: extra onderwerp viel af (%s)", exc)
            continue
        order.insert(place, block)
        written.insert(place, part)


def spoken_day(day):
    weekdays = "maandag dinsdag woensdag donderdag vrijdag zaterdag zondag".split()
    months = "januari februari maart april mei juni juli augustus september oktober november december".split()
    return f"{weekdays[day.weekday()]} {numbers_to_words(str(day.day))} {months[day.month - 1]}"


async def write_script(llm, model, material, minutes, wpm=DEFAULT_WPM, concurrency=2, day=None):
    """De hele keten. Geeft {"script", "title", "meta"}."""
    names = hosts()
    plan = budget(minutes, wpm, material)
    usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
    title, outline, source, report = await edit(llm, model, material, plan, usage, day)
    order = allocate(outline, plan)
    gate = asyncio.Semaphore(max(1, concurrency))

    async def one(block, among):
        async with gate:
            return await write_block(llm, model, block, among, names, usage)

    written = list(await asyncio.gather(*(one(block, order) for block in order)))
    await fill(one, outline, order, written, plan["target_words"])
    if material.editor:
        # De redacteur bedenkt zijn titel voordat de code kiest; die kan iets noemen wat is afgevallen.
        title = await make_title(llm, model, [block for block in order if block.kind == "story"], usage)
        told = {block.title for block in order if block.kind == "story"}
        report["passed_over"] = [entry for entry in report.get("passed_over", []) if entry["title"] not in told]
    # Heel kort begin en eind, buiten het model om.
    opening = f"{names[1]}: Dit is Stroom, {spoken_day(day or date.today())}."
    closing = f"{names[0]}: Alles wat we noemden staat in Stroom, met de bron erbij. Tot morgen."
    script = "\n".join([opening] + [part[0] for part in written] + [closing])
    try:
        turns = pd.parse_script(script)
    except ValueError as exc:
        raise ScriptError(f"Het script kwam niet door de vormcontrole: {exc}") from None
    words = pd.word_count(turns)
    notes = sorted({note for part in written for note in part[1]})
    unverified = [f"{block.title}: {', '.join(part[3])}" for block, part in zip(order, written) if part[3]]
    if unverified:
        notes.insert(0, "Getallen die niet in de bron zijn teruggevonden: " + "; ".join(unverified))
    if plan["shortened"]:
        notes.insert(0, f"Te weinig materiaal voor {minutes} minuten: de aflevering wordt ongeveer "
                        f"{round(words / wpm)} minuten.")
    if material.editor and source == "terugval":
        notes.append("De redacteur gaf geen bruikbaar antwoord; de code koos op voorrang.")
    if material.unmatched:
        notes.append("Uit je luisterlijst staan deze bronnen niet in Stroom: " + ", ".join(material.unmatched))
    meta = {
        "plan": plan, "material": stats(material), "outline_source": source, "usage": usage,
        "words": words, "expected_minutes": round(words / wpm, 1), "notes": notes,
        "editor": "nieuw" if material.editor else "oud", "report": report,
        "blocks": [{**describe(block), "words": part[2], "unverified": part[3]} for block, part in zip(order, written)],
        # Voor het blok 'nieuw bij een eerder onderwerp' in latere afleveringen.
        "topics": [{"title": block.title + (" (alleen kort genoemd)" if block.kind == "brief" else ""), "sources": sorted({item.source for item in block.items})}
                   for block in order if block.kind in ("story", "brief", "theme", "followup")],
    }
    return {"script": script, "title": title, "meta": meta}


# --- Wachtrij --------------------------------------------------------------

async def default_model(session):
    from routers.settings import _load

    return (await _load(session)).podcast_script


async def run_next(session_maker, llm):
    """Schrijf het oudste aangevraagde script. Eén tegelijk, ook over replica's heen.

    Een rij blijft 'scripting' tot het script er is; na een herstart begint de
    worker er dus vanzelf opnieuw aan.
    """
    from datetime import datetime, timezone

    async with session_maker() as lease:
        if not bool((await lease.execute(sql("SELECT pg_try_advisory_xact_lock(:key)"), {"key": SCRIPT_LOCK})).scalar()):
            return False
        async with session_maker() as session:
            job = (await session.execute(sql("""
                SELECT id, day, minutes, auto_record, script_model, queued_at FROM podcast_episodes
                WHERE status = 'scripting' AND minutes IS NOT NULL
                ORDER BY queued_at NULLS FIRST, created_at LIMIT 1
            """))).mappings().first()
            if not job:
                return False
            job = dict(job)
        fields = {"id": str(job["id"]), "queued": job["queued_at"], "now": datetime.now(timezone.utc)}
        written = False
        try:
            # Binnen het vangnet: een fout in een query zet de dag op 'failed', met een melding.
            async with session_maker() as session:
                model = job["script_model"] or await default_model(session)
                wpm = await measured_wpm(session)
                material = await gather(session, day=job["day"])
            result = await write_script(llm, model, material, job["minutes"], wpm,
                                        concurrency=int(os.environ.get("PODCAST_DAILY_SCRIPT_CONCURRENCY", "2") or 2),
                                        day=job["day"])
            turns = pd.parse_script(result["script"])
            names = hosts()
            voices = pd.resolve_voices([(names[0], "x"), (names[1], "x")])
            notes = result["meta"]["notes"]
            statement = sql("""
                UPDATE podcast_episodes SET script=:script, title=COALESCE(NULLIF(:title, ''), title),
                    voices=CAST(:voices AS jsonb), model=:tts, words=:words, chunks_total=:chunks, chunks_done=0,
                    requests=0, cost_usd=0, audio_seconds=NULL, audio_bytes=NULL, script_model=:model,
                    script_meta=CAST(:meta AS jsonb), message=:message, started_at=NULL, finished_at=NULL,
                    status=CASE WHEN auto_record THEN 'queued' ELSE 'scripted' END, queued_at=:now
                WHERE id=CAST(:id AS uuid) AND status='scripting' AND queued_at IS NOT DISTINCT FROM :queued
            """)
            fields.update(script=result["script"], title=result["title"], voices=json.dumps(voices, ensure_ascii=False),
                          tts=pd.model_name(), words=pd.word_count(turns), chunks=len(pd.chunk(turns)), model=model,
                          meta=json.dumps(result["meta"], ensure_ascii=False), message=notes[0] if notes else None)
            written = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not isinstance(exc, ValueError):
                log.exception("Dagpodcast-script voor %s mislukt", job["day"])
            statement = sql("""
                UPDATE podcast_episodes SET status='failed', message=:message, finished_at=:now
                WHERE id=CAST(:id AS uuid) AND status='scripting' AND queued_at IS NOT DISTINCT FROM :queued
            """)
            fields["message"] = str(exc) if isinstance(exc, ValueError) else "Het script schrijven is mislukt. Controleer de serverlogs."
        # Voorwaardelijk: is de dag intussen opnieuw aangevraagd of verwijderd, dan vervalt dit resultaat.
        async with session_maker() as session:
            stored = (await session.execute(statement, fields)).rowcount
            await session.commit()
        if stored and written:        # de oude opname hoort niet meer bij dit script
            pd.audio_path(job["id"]).unlink(missing_ok=True)
        return True


async def worker(session_maker, llm):
    while True:
        try:
            worked = await run_next(session_maker, llm)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Dagpodcast-scriptworker faalde; controleer migratie 034")
            worked = False
        await asyncio.sleep(2 if worked else 30)
