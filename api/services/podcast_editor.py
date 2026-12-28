"""De redacteur die de luisteraar kent.

De code rekent, het model oordeelt. Elk stuk krijgt een voorrang uit de score, het
gewicht van de bron en hoe de luisteraar die bron volgt. Het model bundelt stukken,
schrapt wat niet past en wijst het nieuws van de dag aan. Daarna kiest de code: twee
verhalen uit eigen bronnen en één nieuwsverhaal, met een tip uit wat overblijft.

Aan met de instelling `podcast_editor` in app_settings: {"enabled": true, "profile":
"...", "news": ["Naam|rss"]}. Het profiel is persoonlijk en staat daarom niet in de
code; de repo is openbaar. Zonder profiel, of met enabled=false, blijft de redacteur
uit podcast_script.py aan het werk. Terugschakelen kan dus zonder uitrol.
"""
import json
import logging
from dataclasses import dataclass, field
from typing import List

from sqlalchemy import text as sql

from services import podcast_script as ps
from services.llm_service import parse_llm_json
from services.podcast_listener import Listener

log = logging.getLogger(__name__)

SETTING = "podcast_editor"
MAX_PROFILE = 8000
MAX_TOKENS = 32000                  # denkmodellen tellen hun denktokens mee
OWN, CANDIDATES, NEWS = 2, 8, 3
LEADS, PER_SOURCE = 60, 5           # zoveel stukken krijgen een kern; hooguit zoveel per bron
SOLID = 800                         # woorden die een verhaal uit eigen bron moet kunnen dragen
THIN = 300                          # minder kan geen eigen verhaal zijn: alleen een korte beschrijving
NEUTRAL = 6.5
CONVERSATION_MINUTES = 20
FIT = {"voorrang": 1.5, "sterk": 0.5}   # wat de luisteraar vaker wil horen, wint van een iets hogere score
GROUPS = {"AI": "vak", "Tech": "vak", "HR-tech": "vak",
          "Vandaag": "wereld", "International News": "wereld", "Politics NL": "wereld", "Economics": "wereld",
          "Kids": "zelf en gezin", "Health": "zelf en gezin", "Sports": "zelf en gezin"}


@dataclass
class Settings:
    enabled: bool = False
    profile: str = ""
    news: List[str] = field(default_factory=list)

    @property
    def active(self):
        return self.enabled and bool(self.profile.strip())


async def load(session):
    value = (await session.execute(sql("SELECT value FROM app_settings WHERE key=:key"), {"key": SETTING})).scalar()
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            log.warning("Instelling %s is geen geldige JSON; de oude redacteur kiest", SETTING)
            value = None
    value = value if isinstance(value, dict) else {}
    news = value.get("news") if isinstance(value.get("news"), list) else []
    return Settings(value.get("enabled") is True, str(value.get("profile") or "")[:MAX_PROFILE],
                    [entry for entry in news if isinstance(entry, str)])


async def save(session, settings):
    await session.execute(sql("""
        INSERT INTO app_settings(key, value, updated_at) VALUES (:key, CAST(:value AS jsonb), now())
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
    """), {"key": SETTING, "value": json.dumps(settings.__dict__, ensure_ascii=False)})
    await session.commit()
    return settings


# --- Voorrang --------------------------------------------------------------

def priority(item, sources, formats):
    """1 tot 10. `sources` en `formats` zijn gemiddelde scores over dertig dagen.

    De scorer geeft podcasts gemiddeld veel hoger dan artikelen. De helft van dat
    verschil gaat eraf, anders wint audio altijd."""
    base = next((float(v) for v in (item.score, sources.get(item.source_id)) if v is not None), 6.0)
    base -= 0.5 * (float(formats.get(item.kind) or NEUTRAL) - NEUTRAL)
    base += 0.4 * (item.weight - 5)
    base += 1.0 * (item.level == "seldom") + 2.0 * item.saved
    base -= 2.0 * (item.depth == "description")
    base -= 1.0 * (0 < minutes(item) < 4)
    return round(max(1.0, min(10.0, base)), 1)


def minutes(item):
    return round(len(item.transcript.split()) / 170) if item.kind in ps.AUDIO else 0


def group(item):
    return next((GROUPS[topic] for topic in item.topics if topic in GROUPS), "nieuwsgierigheid")


def code(item):
    """Naam van een stuk in de opdracht. Husselt, zodat een model niets afleidt uit de volgorde."""
    return f"s{item.number * 37 % 900 + 100}"


def prepare(material, settings, sources, formats):
    """Reken alles uit wat de redacteur en de keuze nodig hebben."""
    news = Listener({"always": settings.news})
    material.editor = settings
    for item in material.items:
        item.priority = priority(item, sources, formats)
        item.news = bool(news.level(item.source, item.source_kind))


# --- De opdracht -----------------------------------------------------------

PROMPT = """Je bent eindredacteur van een dagelijkse Nederlandstalige podcast voor één luisteraar. Vandaag is het {datum}. De aflevering duurt {minuten} minuten. Jij leest de stukken, bundelt wat bij elkaar hoort, schrapt wat niet past en wijst het nieuws van de dag aan. Een programma telt daarna na en kiest; een ander schrijft de tekst uit en ziet alleen de stukken die jij aanwijst.

WAAR DE PODCAST VOOR DIENT
De luisteraar laat ruim honderd bronnen voor zich volgen: artikelen, podcasts en video's. Aan de meeste stukken komt hij niet toe. De podcast vertelt hem wat hij daarvan het meest gemist zou hebben, en daarnaast het belangrijkste nieuws van de dag. Wat hij al gehoord heeft, vertel je niet na.

DE LUISTERAAR
{profiel}

HOE JE DE LIJSTEN LEEST
Een lijst die ontbreekt, bestaat vandaag niet. De regels die ernaar verwijzen vervallen dan.
- Vandaag: de stukken waaruit je kiest, de hoogste voorrang eerst.
- Eerdere dagen: alleen voor theme.
- Hoort hij al: afleveringen van reeksen die hij zelf luistert, met een letter ervoor, zoals *A. Je kiest ze nooit als stuk.
- Eerder besproken: wat deze podcast de afgelopen twee weken vertelde.
- Dagsamenvattingen: alleen om te zien welke stukken over dezelfde gebeurtenis gaan. Neem er geen feiten uit over.
Een regel in Vandaag: [code] voorrang | titel | bron (soort, lengte, nieuwsbron) | groep | hoeveel woorden gesprek het stuk draagt. Daaronder het begin van een samenvatting die een model maakte.
- De code is alleen een naam en zegt niets over volgorde of belang.
- De voorrang is vooraf uitgerekend. Reken zelf niets uit.
- De samenvatting kan fouten bevatten in namen, datums en duur. Schrap nooit een stuk omdat er een oude datum in staat, en neem geen naam over die niet in de titel staat.

CANDIDATES: VERHALEN UIT ZIJN EIGEN BRONNEN
Loop Vandaag van boven naar beneden af. Een kandidaat is één vraag of één onderwerp. Stukken over dezelfde vraag horen bij elkaar, hooguit vier, liefst van verschillende bronnen. Twijfel je of stukken over hetzelfde gaan, houd ze dan apart.
Een kandidaat valt af als:
a. het belangrijkste stuk alleen meldt dat iets bestaat, uitkomt of te koop is. Ook recensies, geruchten, oproepen, introducties van een reeks, jaaroverzichten en terugblikken vallen af. Een special die een onderwerp uitlegt mag blijven;
b. de samenvatting niet over het stuk zelf gaat;
c. hij bij geen van de onderwerpen van de luisteraar past. Rek een onderwerp niet op;
d. hij valt onder wat de luisteraar laat liggen;
e. dezelfde aflevering of gebeurtenis in Hoort hij al of Eerder besproken staat. Een nieuw stuk over hetzelfde brede onderwerp mag wel, en wat eerder alleen kort genoemd is, mag nu een verhaal worden;
f. het gewoon nieuws van de dag is. Dat hoort onder news.
Lever er hooguit acht, de hoogste voorrang eerst. Per kandidaat:
- title: zakelijk, hooguit tien woorden.
- question: de eerste vraag van de presentator. Het antwoord staat in de stukken en is meer dan ja of nee.
- items: de codes, het belangrijkste stuk eerst.
- fit: "voorrang" als hij bij een onderwerp past dat de luisteraar vaker wil horen, "sterk" bij een sterk onderwerp, anders "middel".

NEWS: HET NIEUWS VAN DE DAG
Hooguit drie gebeurtenissen van de laatste dag, het zwaarste eerst. Hier telt de voorrang niet. Kies op gevolgen: een uitspraak, een besluit, een ramp of een onthulling waar mensen of bedrijven morgen iets van merken. Nieuws hoeft niet bij zijn onderwerpen te passen; wegen twee gebeurtenissen even zwaar, dan gaat die uit zijn onderwerpen voor. Zet alle stukken over de gebeurtenis bij elkaar, hooguit vier, liefst van meerdere bronnen. Productnieuws, geruchten en gewone beurs- en bedrijfscijfers horen hier niet. Staat de gebeurtenis in Hoort hij al, laat haar dan liggen, tenzij een stuk iets wezenlijks uitlegt wat daar ontbreekt. Oorlog en wereldpolitiek zijn hier alleen een verhaal als minstens één stuk uitlegt wat er speelt: een analyse, een reportage of een gesprek met iemand die het gebied kent. Zijn er alleen berichten dat het gebeurd is, dan is het hooguit iets voor brief. Een lege lijst is goed. Zelfde velden als bij candidates, zonder fit.

BRIEF: KORT GENOEMD
Hooguit één grote gebeurtenis in de wereld die geen verhaal is en die hij toch moet weten. Kies liefst een aflevering of analyse die haar uitlegt; de presentator vat de kern daarvan kort samen en noemt haar als iets om zelf te luisteren of te lezen. Staat de gebeurtenis in Hoort hij al, of is er nog niets over te zeggen dan dat ze gebeurd is en verandert dat vandaag niets, geef dan null. Null is gewoon; wacht liever op een goede uitleg dan een los bericht te brengen. Zet in items hooguit twee stukken, de uitleg eerst.

MEANING: WAT HET BETEKENT
Geef bij nieuws en brief in meaning één of twee zinnen over wat er merkbaar verandert: in de wereld, in zijn werk, of voor hem en zijn gezin, zoals prijzen, veiligheid, reizen, regels of de systemen waar hij mee werkt. Noem alleen wat echt en concreet geldt, meestal één van de drie. Bij een kandidaat vul je meaning alleen in als het zijn werk of zijn gezin direct raakt; meestal is het daar null. Vat het stuk niet samen en schrijf niet dat iets belangrijk of nog onduidelijk is. Het is jouw inschatting: baseer haar op het stuk en verzin geen cijfers of gevolgen. Is het verband gezocht, geef dan null.

BIJ EEN VERHAAL
Hoort een aflevering uit Hoort hij al duidelijk bij hetzelfde onderwerp, zet dan haar letter in "related" van die kandidaat of dat nieuws. De presentator noemt haar dan in één zin als iets om zelf te luisteren. Meestal is er geen.

{onderdelen}
ALTIJD
- Een stuk zit in hooguit één kandidaat of nieuwsverhaal.
- Verzin geen verband tussen stukken die niets met elkaar te maken hebben.
- Titels en vragen zijn gewoon Nederlands, zonder uitroep en zonder belofte.
Zet in "dropped" de codes van stukken met voorrang 7 of hoger die je nergens gebruikt, met de letter van de regel.
Antwoord uitsluitend met JSON in deze vorm. De codes zijn alleen een voorbeeld; neem ze niet over.
{vorm}"""

FOLLOWUP = """FOLLOWUP: HET VERVOLG
Alleen als een stuk uit Vandaag een nieuw feit brengt over een gebeurtenis onder Eerder besproken: een besluit, een uitkomst, een nieuw cijfer. Een andere bron die hetzelfde meldt, is geen vervolg. Zet het nieuwe feit in what_is_new, in één zin. Anders null.

"""
DEEPER = """THEME: DE VERDIEPING
Eén vraag binnen zijn onderwerpen waarop minstens drie stukken van minstens twee bronnen elk een eigen deel van het antwoord geven, hooguit zeven. Kies een vraag waarop bronnen verschillend antwoorden, of waarbij de ene de cijfers heeft en de andere de uitleg. Eerdere dagen mogen meedoen. De vraag is een andere dan die van je eerste kandidaten en je nieuws. Hooguit één stuk zit ook in een kandidaat, en hooguit één komt van een nieuwsbron. Is er geen echt verband, geef dan null.

CLOSING: KORT
Eén of twee korte berichten die nergens anders zitten en die hij wel moet weten. Eerst wat zijn eigen gereedschap en systemen raakt: een lek, een storing, een nieuwe versie van iets dat hij gebruikt. Daarna klein nieuws uit zijn sterke onderwerpen. Anders null.

"""


def _line(item, lead):
    kind = [item.kind] + ([f"{minutes(item)} min"] if minutes(item) else []) + (["nieuwsbron"] if item.news else [])
    text = (f"[{code(item)}] {str(item.priority).replace('.', ',')} | {item.title} | {item.source} ({', '.join(kind)}) | "
            f"{group(item)} | {item.carries}")
    return text + (f"\n    {item.body[:ps.LEAD_CHARS]}" if lead else "")


def letters(material):
    return {chr(65 + index): item for index, item in enumerate(material.heard[:26])}


def messages(material, plan, day):
    form = plan["form"]
    today, seen = [], {}
    for index, item in enumerate(sorted(material.fresh, key=lambda i: -i.priority)):
        seen[item.source] = seen.get(item.source, 0) + 1
        # Nieuws staat laag in de lijst maar moet wel te beoordelen zijn.
        today.append(_line(item, (index < LEADS or item.news) and seen[item.source] <= PER_SOURCE * (2 if item.news else 1)))
    shape = ['"candidates": [{"title": "...", "question": "...", "items": ["q1", "q2"], "related": [], "fit": "sterk", "meaning": null}]',
             '"news": [{"title": "...", "question": "...", "items": ["q3"], "related": [], "meaning": "..."}]',
             '"brief": {"title": "...", "question": "wat is er gebeurd", "items": ["q0"], "meaning": "..."}',
             '"dropped": [{"item": "q4", "rule": "a"}]', '"title": "titel van de aflevering, hooguit acht woorden"']
    parts = ""
    if material.earlier:
        parts += FOLLOWUP
        shape.append('"followup": {"title": "...", "what_is_new": "...", "items": ["q5"]}')
    if form >= 30:
        parts += DEEPER
        shape += ['"theme": {"question": "...", "items": ["q6", "q7", "q8"]}', '"closing": {"title": "...", "items": ["q9"]}']
    system = PROMPT
    for name, value in {"{datum}": ps.spoken_date(day), "{minuten}": str(plan["form"]), "{onderdelen}": parts,
                        "{vorm}": "{" + ", ".join(shape) + "}", "{profiel}": material.editor.profile.strip()}.items():
        system = system.replace(name, value)
    user = "VANDAAG\n\n" + "\n".join(today)
    older = [item for item in material.items if not item.fresh and item.usable]
    if older and form >= 30:
        user += "\n\nEERDERE DAGEN\n\n" + "\n".join(
            f"[{code(item)}] {item.day} | {item.title} | {item.source}\n    {item.body[:200]}"
            for item in sorted(older, key=lambda i: -i.priority))
    if material.heard:
        user += "\n\nHOORT HIJ AL\n\n" + "\n".join(
            f"*{letter} {item.title} | {item.source} | {item.day}\n    {item.body[:1200]}" for letter, item in letters(material).items())
    if material.earlier:
        user += "\n\nEERDER BESPROKEN\n" + "\n".join(f"- {line}" for line in material.earlier[:60])
    if material.digests:
        user += "\n\nDAGSAMENVATTINGEN\n\n" + "\n\n".join(f"{name}:\n{text[:1000]}" for name, text in material.digests.items())
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


# --- Kiezen ----------------------------------------------------------------

@dataclass
class Candidate:
    block: ps.Block
    news: bool
    rank: float

    @property
    def lead(self):
        return self.block.items[0]

    @property
    def sources(self):
        return {item.source for item in self.block.items}

    @property
    def carries(self):
        return ps.capacity_words(self.block.items)


def _entries(value):
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _codes(entry):
    values = entry.get("items") if isinstance(entry.get("items"), list) else [entry.get("item")]
    return [str(value).strip("[]* ").lower() for value in values if value]


def importance(candidate):
    """Belang 1 tot 5, uit de voorrang van het belangrijkste stuk; bepaalt de lengte."""
    value = candidate.lead.priority + min(1.0, 0.5 * (len(candidate.sources) - 1))
    level = min(5.0, max(1.0, value - 4))
    if candidate.news:
        # Het gewicht van nieuws zit in hoeveel bronnen het brengen, niet in hun score.
        level = min(4.0, 2.0 + 0.5 * len(candidate.sources))
    return round(level, 1)


def choose(own, news):
    """Twee verhalen uit eigen bronnen plus één nieuwsverhaal; ontbreekt het een, dan meer van het ander."""
    picked = []

    def allowed(candidate, least):
        used = {item.number for other in picked for item in other.block.items}
        return (candidate not in picked and candidate.lead.source not in {other.lead.source for other in picked}
                and not any(item.number in used for item in candidate.block.items)
                and candidate.carries >= least)

    def take(pool, limit, least):
        while len(picked) < limit:
            # Een tweede verhaal uit dezelfde hoek moet een punt hoger staan.
            taken = {group(other.lead) for other in picked}
            options = [c for c in pool if allowed(c, least)]
            if not options:
                return
            picked.append(max(options, key=lambda c: c.rank - (group(c.lead) in taken)))

    take(own, OWN, SOLID)
    take(own, OWN, THIN)
    # Nieuws in de volgorde van de redacteur, maar liever met twee bronnen of een stuk met tekst.
    options = [c for c in news if allowed(c, 0)]
    options.sort(key=lambda c: not (len(c.sources) >= 2 or c.carries >= SOLID))
    picked += options[:1]
    take(own, ps.STORIES, SOLID)
    for candidate in options[1:]:
        if len(picked) < ps.STORIES and allowed(candidate, 0):
            picked.append(candidate)
    take(own, ps.STORIES, THIN)
    take(own, 2, 0)                     # liever een mager verhaal dan geen aflevering
    return picked


def parse(raw, material, plan):
    """Modeluitvoer -> (titel, blokken per soort, verslag). None als er te weinig in staat."""
    try:
        data = parse_llm_json(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    known = {code(item): item for item in material.items if item.usable}
    heard = letters(material)

    def items_of(entry, kind, fresh_only=True):
        found = [known[name] for name in _codes(entry) if name in known and (known[name].fresh or not fresh_only)]
        return list({item.number: item for item in found}.values())[:ps.MAX_ITEMS[kind]]

    def block(kind, entry, items, question="question"):
        title = ps.plain(str(entry.get("title") or entry.get("question") or ""))[:140] or items[0].title
        made = ps.Block(kind, title, ps.plain(str(entry.get(question) or ""))[:400], items)
        if isinstance(entry.get("meaning"), str):
            made.meaning = ps.plain(entry["meaning"])[:400]
        related = entry.get("related") if isinstance(entry.get("related"), list) else []
        made.related = [heard[name] for name in (str(value).strip("[]* ").upper() for value in related) if name in heard][:1]
        return made

    own, news = [], []
    for entry in _entries(data.get("candidates"))[:CANDIDATES + 4]:
        items = items_of(entry, "story")
        if not items:
            continue
        items.sort(key=lambda item: -item.priority)
        # Alleen nieuwsbronnen: dat is nieuws, ook als het model het hier zette.
        is_news = all(item.news for item in items)
        rank = items[0].priority + FIT.get(str(entry.get("fit") or "").strip().lower(), 0)
        (news if is_news else own).append(Candidate(block("story", entry, items), is_news, rank))
    first = []
    for entry in _entries(data.get("news"))[:NEWS]:
        items = items_of(entry, "story")
        if items:
            items.sort(key=lambda item: -item.carries)      # het rijkste stuk draagt het verhaal
            first.append(Candidate(block("story", entry, items), True, items[0].priority))
    news = first + news
    picked = choose(own, news)
    if len(picked) < 2:
        return None
    for candidate in picked:
        candidate.block.importance = importance(candidate)
    outline = {"stories": [candidate.block for candidate in picked]}
    used = {item.number for candidate in picked for item in candidate.block.items}

    def spare(entry, kind):
        return [item for item in items_of(entry, kind) if item.number not in used]

    if isinstance(data.get("brief"), dict):
        items = spare(data["brief"], "brief")
        if items:
            outline["brief"] = block("brief", data["brief"], items)
            used |= {item.number for item in items}
    if material.earlier and isinstance(data.get("followup"), dict):
        items = spare(data["followup"], "followup")
        if items and data["followup"].get("what_is_new"):
            outline["followup"] = block("followup", data["followup"], items, "what_is_new")
            used |= {item.number for item in items}
    if plan["form"] >= 30:
        if isinstance(data.get("theme"), dict):
            items, shared = [], 0
            for item in items_of(data["theme"], "theme", fresh_only=False):
                shared += item.number in used
                if item.number not in used or shared <= 1:
                    items.append(item)
            if len(items) >= 3 and len({item.source for item in items}) >= 2:
                outline["theme"] = block("theme", data["theme"], items)
                used |= {item.number for item in items}
        if isinstance(data.get("closing"), dict):
            items = spare(data["closing"], "closing")[:2]
            if items:
                outline["closing"] = block("closing", data["closing"], items)
                used |= {item.number for item in items}
    # Lang, vrije tijd en tip komen uit de kandidaten die geen verhaal werden.
    rest = sorted((c for c in own + news if c not in picked), key=lambda c: -c.rank)

    def leftover(kind, test):
        for candidate in rest:
            item = candidate.lead
            if item.number not in used and test(item):
                used.add(item.number)
                outline[kind] = ps.Block(kind, item.title if kind == "tip" else candidate.block.title,
                                         candidate.block.question, [item])
                return

    def conversation(item):
        return minutes(item) >= CONVERSATION_MINUTES

    if plan["form"] >= 60:
        leftover("long", conversation)
        leftover("leisure", lambda item: group(item) in ("zelf en gezin", "nieuwsgierigheid") and item.carries >= 400)
    leftover("tip", conversation)
    if "tip" not in outline:
        leftover("tip", lambda item: item.depth == "transcript")
    # Achter de hand voor als de verhalen korter uitvallen: het hoogst geplaatst, liefst een bron die nog niet aan bod kwam.
    told = {candidate.lead.source for candidate in picked}
    reserve = []
    for candidate in sorted(rest, key=lambda c: (c.lead.source in told, -c.rank)):
        if candidate.carries >= THIN and not any(item.number in used for item in candidate.block.items):
            used |= {item.number for item in candidate.block.items}
            candidate.block.importance = importance(candidate)
            reserve.append(candidate.block)
    outline["reserve"] = reserve
    report = {
        "passed_over": [{"title": c.block.title, "priority": c.lead.priority, "news": c.news,
                         "sources": sorted(c.sources)} for c in rest][:10],
        "dropped": [{"title": known[name].title, "source": known[name].source, "rule": str(entry.get("rule") or "")[:2]}
                    for entry in _entries(data.get("dropped"))[:20] for name in _codes(entry) if name in known],
    }
    return ps.plain(str(data.get("title") or ""))[:120], outline, report


def fallback(material):
    """Zonder bruikbaar antwoord: de drie stukken met de hoogste voorrang, van verschillende bronnen."""
    stories, sources = [], set()
    for item in sorted(material.fresh, key=lambda i: (i.depth == "description", -i.priority)):
        if item.source not in sources and len(stories) < ps.STORIES:
            sources.add(item.source)
            stories.append(ps.Block("story", item.title, "", [item]))
    return "", {"stories": stories}, {}
