"""Hans eigen oordeel over tips, en advies daaruit voor Okavango.

Een oordeel (`tip_marks`) is per werk: wil ik zien/lezen (`want`), al gezien
(`seen`) of niks voor mij (`skip`), met optioneel een situatie ("kickr", "bank",
"kids", "alleen") en een notitie. Het smaakprofiel is één tekst in
`app_settings`. `build_advice` legt profiel, eigen lijst en nog niet beoordeelde
tips naast elkaar, zodat een taalmodel er een aanrader uit kan kiezen.

Zie docs/tips-mining.md.
"""

import json
import re
import unicodedata

from sqlalchemy import text as sa_text

from services.tips_helpers import ALIAS, CATEGORIES, title_key

STATUSES = ("want", "seen", "skip")
PROFILE_KEY = "tips_profile"
MAX_PROFILE_CHARS = 6000
MAX_LIST = 120  # zoveel titels van de eigen lijst gaan hooguit mee in één advies

# Soorten die bij elkaar horen: wie "film" zegt bij een serie bedoelt de serie.
GROUPS = {
    "kijken": ("film", "series", "documentary", "youtube"),
    "lezen": ("book", "comic", "newsletter"),
    "luisteren": ("podcast", "music"),
    "spelen": ("game",),
}


class MarkError(ValueError):
    """Een oordeel dat niet kan worden opgeslagen; de melding gaat terug naar de vrager."""


def _clean(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip()[:limit] or None


def flat_key(title: str | None) -> str:
    """Titel zonder leestekens, mét ondertitel: "Mad Max: Fury Road" en
    "Mad Max Fury Road" geven hetzelfde, waar `title_key` de ondertitel weglaat."""
    t = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode("ascii")
    t = re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()
    return re.sub(r"^(the|de|het|een|a|an) ", "", t)


def clean_category(value: object) -> str | None:
    category = (_clean(value, 40) or "").lower()
    category = ALIAS.get(category, category)
    if not category:
        return None
    if category not in CATEGORIES:
        raise MarkError(f"Onbekende categorie '{category}' (kies uit {', '.join(CATEGORIES)})")
    return category


def clean_situation(value: object) -> str | None:
    situation = re.sub(r"[^a-z0-9 -]+", "", (_clean(value, 30) or "").lower()).strip()
    return situation or None


def match_situation(value: object, known: set[str]) -> tuple[str | None, bool]:
    """Herken een situatie in vrije tekst: "op de Kickr" is de bestaande "kickr".

    Geeft (situatie, bekend). Onbekend en niet te herleiden: de opgeschoonde
    tekst zelf, met `bekend = False`.
    """
    situation = clean_situation(value)
    if situation is None or situation in known:
        return situation, situation is not None
    hits = [k for k in known if k in situation.split() or situation in k.split()]
    if len(hits) == 1:
        return hits[0], True
    return situation, False


def parse_categories(value: str | None) -> set[str] | None:
    """"kijken", "film,series" of leeg (= alles) → verzameling categorieën."""
    if not value or not value.strip():
        return None
    out: set[str] = set()
    for part in value.lower().split(","):
        part = part.strip()
        if not part:
            continue
        if part in GROUPS:
            out.update(GROUPS[part])
        else:
            out.add(clean_category(part))
    return out or None


def _group_of(category: str) -> tuple[str, ...]:
    for members in GROUPS.values():
        if category in members:
            return members
    return (category,)


def resolve_work(title: str, category: str | None, marks: list[dict],
                 works: list[dict]) -> dict | None:
    """Zoek het werk dat met `title` bedoeld is, eerst in de eigen lijst en dan
    in de tips. Geeft {category, title_key, title, creator} of None.

    Een titel past als de sleutel of de titel zonder leestekens gelijk is. Met
    een categorie wordt eerst daarin gezocht en dan in de verwante soorten;
    zonder categorie moet de titel in precies één categorie voorkomen.
    """
    key, flat = title_key(title), flat_key(title)

    def matches(c: dict) -> bool:
        return c["title_key"] == key or (bool(flat) and flat_key(c["title"]) == flat)

    found = [c for c in marks if matches(c)] + [c for c in works if matches(c)]
    # Precies dezelfde titel gaat voor op een titel die alleen op de sleutel lijkt
    # ("Mad Max" naast "Mad Max: Fury Road").
    found.sort(key=lambda c: flat_key(c["title"]) != flat)
    if category:
        for allowed in ((category,), _group_of(category)):
            for c in found:
                if c["category"] in allowed:
                    return _as_work(c)
        return None
    categories = {c["category"] for c in found}
    if len(categories) > 1:
        raise MarkError(
            f"'{title}' bestaat als {', '.join(sorted(categories))}: geef de categorie erbij")
    return _as_work(found[0]) if found else None


def _as_work(c: dict) -> dict:
    return {"category": c["category"], "title_key": c["title_key"], "title": c["title"],
            "creator": c.get("creator")}


async def load_marks(session) -> list[dict]:
    rows = (await session.exec(sa_text(
        "SELECT category, title_key, title, creator, status, situation, note, "
        "to_char(updated_at, 'YYYY-MM-DD') FROM tip_marks ORDER BY updated_at DESC, title"
    ))).all()
    return [{"category": r[0], "title_key": r[1], "title": r[2], "creator": r[3],
             "status": r[4], "situation": r[5], "note": r[6], "updated": r[7]} for r in rows]


async def set_mark(session, marks: list[dict], works: list[dict], *, title: str,
                   status: str, category: str | None = None, situation: str | None = None,
                   note: str | None = None) -> dict:
    """Leg een oordeel vast (of haal het weg met status `clear`). Committen doet de aanroeper.

    `marks` en `works` zijn de huidige lijst en de tips, om de titel in terug te
    vinden; `marks` wordt bijgewerkt, zodat meerdere oordelen achter elkaar kloppen.
    """
    title = _clean(title, 300) or ""
    if not title_key(title):
        raise MarkError(f"'{title}' is geen bruikbare titel")
    if status not in STATUSES + ("clear",):
        raise MarkError(f"Onbekende status '{status}' (want, seen, skip of clear)")
    category = clean_category(category)
    work = resolve_work(title, category, marks, works)
    if work is None:
        if not category:
            raise MarkError(f"'{title}' ken ik niet uit de tips: geef de categorie erbij")
        work = {"category": category, "title_key": title_key(title), "title": title,
                "creator": None}
    ident = {"c": work["category"], "k": work["title_key"]}
    # Staat het werk ook in de tips, of alleen op de eigen lijst?
    known = any((w["category"], w["title_key"]) == (ident["c"], ident["k"]) for w in works)
    old = next((m for m in marks if (m["category"], m["title_key"]) == (ident["c"], ident["k"])),
               None)
    if old:
        marks.remove(old)

    if status == "clear":
        await session.exec(sa_text(
            "DELETE FROM tip_marks WHERE category = :c AND title_key = :k").bindparams(**ident))
        return {**work, "status": None, "situation": None, "note": None, "known_tip": known}

    # Situatie en notitie blijven staan als ze nu niet worden meegegeven: "gezien"
    # zeggen over iets van de Kickr-lijst wist niet waar het bij hoorde. Dat regelt
    # de database, zodat het ook klopt als de rij intussen is veranderd.
    situation, _ = match_situation(situation, {m["situation"] for m in marks if m["situation"]})
    row = (await session.exec(sa_text(
        """
        INSERT INTO tip_marks (category, title_key, title, creator, status, situation, note)
        VALUES (:c, :k, :title, :creator, :status, :situation, :note)
        ON CONFLICT (category, title_key) DO UPDATE
            SET title = EXCLUDED.title, creator = EXCLUDED.creator, status = EXCLUDED.status,
                situation = COALESCE(EXCLUDED.situation, tip_marks.situation),
                note = COALESCE(EXCLUDED.note, tip_marks.note), updated_at = now()
        RETURNING situation, note
        """
    ).bindparams(**ident, title=work["title"], creator=work["creator"], status=status,
                 situation=situation, note=_clean(note, 300)))).first()
    mark = {**work, "status": status, "situation": row[0], "note": row[1]}
    marks.insert(0, mark)
    return {**mark, "known_tip": known}


async def get_profile(session) -> str:
    row = (await session.exec(sa_text(
        "SELECT value FROM app_settings WHERE key = :k").bindparams(k=PROFILE_KEY))).first()
    value = row[0] if row else None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return ""
    text = value.get("text") if isinstance(value, dict) else None
    return text if isinstance(text, str) else ""


async def set_profile(session, text: str) -> str:
    text = (text or "").strip()
    if len(text) > MAX_PROFILE_CHARS:
        raise MarkError(f"Profiel te lang (max {MAX_PROFILE_CHARS} tekens)")
    await session.exec(sa_text(
        """
        INSERT INTO app_settings (key, value, updated_at)
        VALUES (:k, CAST(:v AS jsonb), now())
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
        """
    ).bindparams(k=PROFILE_KEY, v=json.dumps({"text": text})))
    return text


def _short(value: str | None, limit: int) -> str | None:
    value = (value or "").strip()
    if len(value) <= limit:
        return value or None
    return value[:limit - 1].rstrip() + "…"


def build_advice(works: list[dict], marks: list[dict], profile: str, *,
                 categories: set[str] | None = None, situation: str | None = None,
                 q: str | None = None, limit: int = 30) -> dict:
    """Alles wat nodig is om één aanrader te kiezen, compact genoeg voor een taalmodel.

    - `wishlist`: wat Han zelf wil zien of lezen; met `situation` alleen wat
      daarbij hoort of nergens bij is ingedeeld.
    - `seen` en `skipped`: niet opnieuw aanraden, wel leerzaam voor de smaak.
    - `candidates`: tips zonder oordeel, vaakst aangeraden eerst; met `q` alleen
      wat daarop past (titel, maker, aanrader, bron of reden).
    """
    # Een situatie die niet te herleiden is filtert niet: liever de hele lijst
    # (met de situatie erbij) dan een lege.
    situation, known = match_situation(situation, {m["situation"] for m in marks if m["situation"]})
    if not known:
        situation = None
    by_key = {(w["category"], w["title_key"]): w for w in works}

    def wanted(category: str) -> bool:
        return categories is None or category in categories

    wishlist, seen, skipped = [], [], []
    for m in marks:
        if not wanted(m["category"]):
            continue
        if m["status"] == "want":
            if situation and m["situation"] not in (situation, None):
                continue
            w = by_key.get((m["category"], m["title_key"])) or {}
            wishlist.append({
                "title": m["title"], "creator": m["creator"] or w.get("creator"),
                "category": m["category"], "situation": m["situation"],
                "note": _short(m["note"], 200),
                "recommended_by": (w.get("who") or [])[:3], "why": _short(w.get("blurb"), 160)})
        elif m["status"] == "seen":
            seen.append({"title": m["title"], "category": m["category"],
                         "note": _short(m["note"], 200)})
        elif m["status"] == "skip":
            skipped.append(m["title"])

    marked = {(m["category"], m["title_key"]) for m in marks}
    needle = (q or "").strip().lower()
    candidates = []
    for w in works:
        if len(candidates) >= limit:
            break
        if not wanted(w["category"]) or (w["category"], w["title_key"]) in marked:
            continue
        if needle:
            parts = [w.get("title"), w.get("creator"), w.get("blurb")]
            parts += list(w.get("who") or []) + list(w.get("sources") or [])
            if not any(needle in (p or "").lower() for p in parts):
                continue
        candidates.append({
            "title": w["title"], "creator": w.get("creator"), "category": w["category"],
            "times_recommended": w.get("episodes"),
            "recommended_by": (w.get("who") or [])[:2], "why": _short(w.get("blurb"), 120)})

    return {
        "profile": profile,
        "situations": sorted({m["situation"] for m in marks if m["situation"]}),
        "wishlist": wishlist[:MAX_LIST],
        "seen": seen[:80],
        "skipped": skipped[:80],
        "candidates": candidates,
    }
