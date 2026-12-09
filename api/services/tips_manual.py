"""Zelf een lijst tips insturen (POST /inbox/tips), naast de tips uit transcripten.

Een ingestuurde lijst ("Barack Obama's favoriete films van 2026") wordt één
gearchiveerd item onder de vaste, niet-actieve bron `MANUAL_SOURCE_NAME`, met
per tip een rij in `tip_mentions` (`model = MANUAL_MODEL`). Zo doet de lijst
mee in het gewone overzicht: een film die ook in een podcast is aangeraden
krijgt er een vermelding bij in plaats van een tweede kaart.

De lijsttitel is de sleutel: dezelfde titel nog eens insturen vervangt de lijst.
Zie docs/tips-mining.md.
"""

import hashlib
from datetime import date, datetime, time, timezone

from sqlalchemy import text as sa_text

from services.tips_helpers import (
    ALIAS,
    CATEGORIES,
    MANUAL_MODEL,
    WEIGHT,
    norm,
    title_key,
)

MANUAL_SOURCE_NAME = "Ingestuurde tips"
MANUAL_SOURCE_URL = "stroom://tips-handmatig"
MAX_TIPS = 200


class ManualTipsError(ValueError):
    """Een ingestuurde lijst die niet klopt; de melding gaat terug naar de inzender."""


def _clean(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip()[:limit] or None


def clean_manual_tips(raw_tips: list[dict], default_by: str | None = None) -> list[dict]:
    """Valideer en normaliseer ingestuurde tips; dubbele (categorie, titel) vervallen.

    Anders dan bij een modelantwoord wordt hier niets stil weggegooid: een tip
    die niet klopt geeft een `ManualTipsError` met de plek in de lijst.
    """
    if not raw_tips:
        raise ManualTipsError("De lijst bevat geen tips")
    if len(raw_tips) > MAX_TIPS:
        raise ManualTipsError(f"Te veel tips in één lijst (max {MAX_TIPS})")
    default_by = _clean(default_by, 300)
    tips: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for n, raw in enumerate(raw_tips, start=1):
        title = _clean(raw.get("title"), 300)
        if not title:
            raise ManualTipsError(f"Tip {n}: titel ontbreekt")
        # Anders dan bij modeluitvoer mag hier elke titel met een letter of cijfer,
        # ook een korte (de film "X") of een die met "Unknown" begint.
        key = title_key(title)
        if not key:
            raise ManualTipsError(f"Tip {n}: '{title}' is geen bruikbare titel")
        category = (_clean(raw.get("category"), 40) or "").lower()
        category = ALIAS.get(category, category)
        if category not in CATEGORIES:
            raise ManualTipsError(
                f"Tip {n} ('{title}'): onbekende categorie '{category}' "
                f"(kies uit {', '.join(CATEGORIES)})")
        strength = (_clean(raw.get("strength"), 40) or "strong").lower()
        if strength not in WEIGHT:
            raise ManualTipsError(
                f"Tip {n} ('{title}'): onbekende sterkte '{strength}' (strong, medium of weak)")
        if (category, key) in seen:
            continue
        seen.add((category, key))
        tips.append({
            "category": category,
            "title": title,
            "title_key": key,
            "creator": _clean(raw.get("creator"), 300),
            "recommended_by": _clean(raw.get("recommended_by"), 300) or default_by,
            "strength": strength,
            "why": _clean(raw.get("why"), 500),
        })
    return tips


def list_external_id(list_title: str) -> str:
    """Vaste sleutel van een lijst: dezelfde titel (los van hoofdletters en
    leestekens) is dezelfde lijst."""
    key = norm(list_title) or list_title.strip().lower()
    return "tips:" + hashlib.sha256(key.encode()).hexdigest()[:32]


def _published_at(published: date | None) -> datetime | None:
    """Midden op de dag (UTC), zodat de datum in Europese tijdzones dezelfde dag blijft."""
    if published is None:
        return None
    return datetime.combine(published, time(12, 0), tzinfo=timezone.utc)


def _description(tips: list[dict]) -> str:
    parts = [f"{t['title']} ({t['creator']})" if t["creator"] else t["title"] for t in tips]
    return "; ".join(parts)[:4000]


def _body(tips: list[dict], recommended_by: str | None, url: str | None) -> str:
    """De lijst als leesbare tekst, voor wie het item vanuit het overzicht opent."""
    lines = []
    if recommended_by:
        lines.append(f"Aanbevolen door {recommended_by}.")
    if url:
        lines.append(f"Bron: {url}")
    if lines:
        lines.append("")
    for t in tips:
        line = f"- **{t['title']}** ({t['category']})"
        if t["creator"]:
            line += f", {t['creator']}"
        if t["why"]:
            line += f": {t['why']}"
        lines.append(line)
    return "\n".join(lines)


async def known_works(session, tips: list[dict], own_item_id: str | None) -> dict[str, list[dict]]:
    """Per title_key: waar het werk al genoemd is, buiten de eigen lijst.

    Per categorie het aantal afleveringen en het oordeel van de verificatie
    (`keep`: true, false of null als die nog niet is geweest). Het boek en de
    film met dezelfde titel staan er dus allebei in.
    """
    rows = (await session.exec(sa_text(
        """
        SELECT m.title_key, m.category, count(DISTINCT m.item_id), w.keep
        FROM tip_mentions m
        LEFT JOIN tip_works w ON w.category = m.category AND w.title_key = m.title_key
        WHERE m.title_key = ANY(:keys)
          AND (CAST(:own AS uuid) IS NULL OR m.item_id <> CAST(:own AS uuid))
        GROUP BY m.title_key, m.category, w.keep
        ORDER BY m.title_key, count(DISTINCT m.item_id) DESC, m.category
        """
    ).bindparams(keys=sorted({t["title_key"] for t in tips}), own=own_item_id))).all()
    known: dict[str, list[dict]] = {}
    for key, category, episodes, keep in rows:
        known.setdefault(key, []).append(
            {"category": category, "episodes": episodes, "keep": keep})
    return known


def _status(tip: dict, known: list[dict]) -> str:
    """`known`: al genoemd in dezelfde categorie; `other_category`: alleen als
    iets anders (het boek naast de film); `new`: nog nergens."""
    if any(k["category"] == tip["category"] for k in known):
        return "known"
    return "other_category" if known else "new"


async def _source_id(session) -> str:
    """Id van de vaste bron; maakt hem de eerste keer aan (niet actief, dus nooit gepold).

    De bron is te herkennen aan `MANUAL_SOURCE_URL`, niet aan zijn naam: een
    gewone bron die toevallig zo heet (of de bron hernoemen) verandert niets.
    """
    await session.exec(sa_text("SELECT pg_advisory_xact_lock(hashtext('stroom-tips-handmatig'))"))
    row = (await session.exec(sa_text(
        "SELECT id::text FROM sources WHERE url = :u ORDER BY created_at LIMIT 1"
    ).bindparams(u=MANUAL_SOURCE_URL))).first()
    if row:
        return row[0]
    row = (await session.exec(sa_text(
        "INSERT INTO sources (kind, name, url, active) "
        "VALUES ('rss', :n, :u, false) RETURNING id::text"
    ).bindparams(n=MANUAL_SOURCE_NAME, u=MANUAL_SOURCE_URL))).first()
    return row[0]


async def _find_list(session, external_id: str) -> str | None:
    row = (await session.exec(sa_text(
        """
        SELECT i.id::text FROM items i
        JOIN sources s ON s.id = i.source_id
        WHERE s.url = :u AND i.external_id = :e
        ORDER BY s.created_at, i.created_at LIMIT 1
        """
    ).bindparams(u=MANUAL_SOURCE_URL, e=external_id))).first()
    return row[0] if row else None


async def submit_list(session, *, list_title: str, tips: list[dict],
                      recommended_by: str | None = None, url: str | None = None,
                      published: date | None = None, dry_run: bool = False) -> dict:
    """Sla een ingestuurde lijst op (of kijk met `dry_run` alleen wat al bekend is).

    `tips` komt uit `clean_manual_tips`. Geeft per tip terug of het werk al
    genoemd was. Committen doet deze functie zelf.
    """
    list_title = list_title.strip()
    if len(list_title) < 3:
        raise ManualTipsError("Lijsttitel is verplicht (minimaal 3 tekens)")
    url = _clean(url, 2000)
    recommended_by = _clean(recommended_by, 300)
    if url and not url.startswith(("http://", "https://")):
        raise ManualTipsError("Ongeldige URL (moet http:// of https:// zijn)")
    external_id = list_external_id(list_title)

    item_id = await _find_list(session, external_id)
    replaced = item_id is not None
    known = await known_works(session, tips, item_id)

    if not dry_run:
        source_id = await _source_id(session)
        # Geen topic, bron niet actief, status archived: het item verschijnt
        # nergens in de stroom en geen enkele wachtrij pakt het op.
        row = (await session.exec(sa_text(
            """
            INSERT INTO items (source_id, external_id, type, format, title, description,
                               transcript, author, media_url, published_at,
                               processing_status, status)
            VALUES (CAST(:sid AS uuid), :eid, 'rss', 'article', :title, :descr, :body,
                    :author, :url, COALESCE(CAST(:pub AS timestamptz), now()),
                    'ready', 'archived')
            ON CONFLICT (source_id, external_id) DO UPDATE
                SET title = EXCLUDED.title,
                    description = EXCLUDED.description,
                    transcript = EXCLUDED.transcript,
                    author = EXCLUDED.author,
                    media_url = EXCLUDED.media_url,
                    published_at = COALESCE(CAST(:pub AS timestamptz), items.published_at)
            RETURNING id::text
            """
        ).bindparams(sid=source_id, eid=external_id, title=list_title[:300],
                     descr=_description(tips), body=_body(tips, recommended_by, url),
                     author=recommended_by, url=url,
                     pub=_published_at(published)))).first()
        item_id = row[0]
        await session.exec(sa_text(
            "DELETE FROM tip_mentions WHERE item_id = CAST(:i AS uuid)").bindparams(i=item_id))
        for tip in tips:
            await session.exec(sa_text(
                """
                INSERT INTO tip_mentions (item_id, window_offset, category, title, title_key,
                                          creator, recommended_by, strength, why, quote, model)
                VALUES (CAST(:i AS uuid), 0, :category, :title, :title_key, :creator,
                        :recommended_by, :strength, :why, NULL, :model)
                """
            ).bindparams(i=item_id, model=MANUAL_MODEL, **tip))
            # Een nieuw werk krijgt meteen een oordeel, zodat het verificatiemodel
            # er niet meer aan komt. Een bestaand oordeel blijft zoals het is.
            await session.exec(sa_text(
                """
                INSERT INTO tip_works (category, title_key, keep, title, creator,
                                       canon_category, confidence, model)
                VALUES (:category, :title_key, true, :title, :creator, :category, 'high', :model)
                ON CONFLICT (category, title_key) DO NOTHING
                """
            ).bindparams(category=tip["category"], title_key=tip["title_key"],
                         title=tip["title"], creator=tip["creator"], model=MANUAL_MODEL))
        if replaced:
            # Een tip die uit de lijst is gehaald (bv. een tikfout) laat geen eigen
            # goedkeuring achter: anders zou een latere vermelding in een aflevering
            # ongezien als goedgekeurd gelden.
            await session.exec(sa_text(
                """
                DELETE FROM tip_works w
                WHERE w.model = :model
                  AND NOT EXISTS (SELECT 1 FROM tip_mentions m
                                  WHERE m.category = w.category AND m.title_key = w.title_key)
                """
            ).bindparams(model=MANUAL_MODEL))
        await session.commit()

    out_tips = []
    for tip in tips:
        tip_known = known.get(tip["title_key"], [])
        out_tips.append({
            "title": tip["title"],
            "category": tip["category"],
            "title_key": tip["title_key"],
            "creator": tip["creator"],
            "status": _status(tip, tip_known),
            "known": tip_known,
        })
    return {
        "item_id": item_id,
        "list_title": list_title,
        "dry_run": dry_run,
        "replaced": replaced,
        "total": len(out_tips),
        "new": sum(1 for t in out_tips if t["status"] == "new"),
        "tips": out_tips,
    }
