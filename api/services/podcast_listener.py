"""Wat de luisteraar zelf al hoort.

Twee lijsten met bronnen die de dagpodcast nooit navertelt: `always` (luistert hij
altijd, zodra ze uitkomen) en `often` (probeert hij zoveel mogelijk te luisteren).
Een derde, `seldom`, zijn eigen reeksen die hij zelden haalt: die krijgen voorrang.
Ze staan in app_settings onder `podcast_listener` en niet in de code: het is een
persoonlijke lijst en de repo is openbaar. Zonder instelling valt er niets af.

Een regel is een bronnaam, met erachter zo nodig het soort bron: "Naam" of
"Naam|podcast". Dat soort is nodig als dezelfde naam vaker voorkomt, bijvoorbeeld
als nieuwsfeed en als podcast.
"""
import json
import logging

from sqlalchemy import text as sql

log = logging.getLogger(__name__)

SETTING = "podcast_listener"
LEVELS = ("always", "often", "seldom")
HEARD = ("always", "often")


def _key(entry):
    name, _, kind = str(entry).partition("|")
    return " ".join(name.split()).casefold(), kind.strip().casefold()


class Listener:
    def __init__(self, value=None):
        value = value if isinstance(value, dict) else {}
        self.lists = {level: [entry for entry in value.get(level) or [] if isinstance(entry, str) and _key(entry)[0]]
                      if isinstance(value.get(level), list) else [] for level in LEVELS}
        self._levels = {}
        for level in reversed(LEVELS):          # staat een bron in meer lijsten, dan wint de eerste
            for entry in self.lists[level]:
                self._levels[_key(entry)] = level

    def level(self, name, kind=""):
        """'always', 'often', 'seldom' of '' voor een bron."""
        name = _key((name or "").replace("|", " "))[0]
        return self._levels.get((name, (kind or "").casefold())) or self._levels.get((name, "")) or ""

    def unmatched(self, sources):
        """Regels waar geen van deze (naam, soort)-paren bij hoort: een typefout, of niet in Stroom."""
        present = set()
        for name, kind in sources:
            name = _key((name or "").replace("|", " "))[0]
            present |= {(name, ""), (name, (kind or "").casefold())}
        return [entry for level in LEVELS for entry in self.lists[level] if _key(entry) not in present]


async def load(session):
    value = (await session.execute(sql("SELECT value FROM app_settings WHERE key=:key"), {"key": SETTING})).scalar()
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            log.warning("Instelling %s is geen geldige JSON; er valt niets af", SETTING)
            value = None
    return Listener(value)


async def save(session, always, often, seldom=()):
    listener = Listener({"always": always, "often": often, "seldom": list(seldom)})
    await session.execute(sql("""
        INSERT INTO app_settings(key, value, updated_at) VALUES (:key, CAST(:value AS jsonb), now())
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
    """), {"key": SETTING, "value": json.dumps(listener.lists, ensure_ascii=False)})
    await session.commit()
    return listener


async def unmatched(session, listener):
    rows = (await session.execute(sql("SELECT name, kind::text FROM sources WHERE active"))).all()
    return listener.unmatched([(name, kind) for name, kind in rows])
