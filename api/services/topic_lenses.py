"""Onderwerp-lenzen: een topic krijgt items op inhoud in plaats van via de bron.

Een lens is een zoekvraag (websearch-syntax: 'agents OR agentic -crypto',
"exacte frase") op een topic. Verversen = hybride zoeken over de items van de
laatste LENS_DAYS dagen, dezelfde FTS + e5-vectoren + RRF als /search, en de
beste LENS_LIMIT treffers in item_topics zetten met origin 'lens'. De vorige
lens-rijen van dat topic gaan eruit; rijen van de bron of met de hand blijven.

Anders dan /search tellen gearchiveerde items mee (gelezen hoort nog steeds
bij het onderwerp; de topicpagina laat ze zelf weg) en zoekt de vectortak
exact binnen het venster in plaats van via de HNSW-index, die na het
datumfilter te weinig kandidaten zou overhouden.
"""
import os
import re
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import text as sa_text

from services import search_index, search_query

LENS_DAYS = int(os.environ.get("TOPIC_LENS_DAYS", "90"))
LENS_LIMIT = int(os.environ.get("TOPIC_LENS_LIMIT", "200"))


class LensUnavailable(Exception):
    """De zoekvector kon niet gemaakt worden terwijl de sidecar er hoort te
    zijn. Dan niet verversen: alleen-keyword zou de semantische treffers uit
    het topic gooien tot de volgende ronde."""


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug[:60].strip("-")


async def query_vector(http_client, q: str) -> Optional[list[float]]:
    if not search_index.EMBED_SERVICE_URL or not search_query.positive_text(q):
        return None
    qvec = await search_index.embed_query(http_client, q)
    if qvec is None:
        raise LensUnavailable("zoekvector niet beschikbaar (embed-sidecar)")
    return qvec


async def match(session, q: str, qvec: Optional[list[float]],
                days: int = LENS_DAYS, limit: int = LENS_LIMIT) -> list[tuple]:
    """Treffers als (id, title, source_name, published_at, score, match),
    beste eerst. Leeg als de vraag niets zoekbaars bevat."""
    tsq, excl = await search_query.build(session, q)
    if tsq is None and qvec is None:
        return []
    params: dict = {"days": days, "lim": limit, "k": search_index.RRF_K}
    ctes, ranked = [], []
    if tsq is not None:
        params["tsq"] = tsq
        ranked.append("""
            SELECT i.id, row_number() OVER (
                       ORDER BY ts_rank(i.search_tsv, CAST(:tsq AS tsquery)) DESC,
                                i.published_at DESC NULLS LAST) AS r,
                   'keyword' AS src
            FROM items i
            WHERE i.search_tsv @@ CAST(:tsq AS tsquery)
              AND COALESCE(i.published_at, i.created_at) >= now() - make_interval(days => :days)
            ORDER BY r LIMIT :lim
        """)
    if qvec is not None:
        params["qv"] = search_index._vec_literal(qvec)
        params["maxd"] = search_index.MAX_DISTANCE
        excl_filter = ""
        if excl:
            params["excl"] = excl
            excl_filter = "AND NOT i.search_tsv @@ CAST(:excl AS tsquery)"
        # Materialized: eerst het venster, dan exact de afstand. Via de
        # HNSW-index zou de scan stoppen bij ef_search kandidaten vóór het
        # datumfilter, en dan blijft er van een venster weinig over.
        ctes.append(f"""
            recent AS MATERIALIZED (
                SELECT i.id, i.search_embedding <=> CAST(:qv AS vector) AS d
                FROM items i
                WHERE i.search_embedding IS NOT NULL
                  AND COALESCE(i.published_at, i.created_at) >= now() - make_interval(days => :days)
                  {excl_filter}
            )
        """)
        ranked.append("""
            SELECT id, row_number() OVER (ORDER BY d) AS r, 'semantic' AS src
            FROM (SELECT id, d FROM recent WHERE d <= :maxd ORDER BY d LIMIT :lim) nn
        """)
    union = " UNION ALL ".join(f"({sql})" for sql in ranked)
    ctes.append(f"ranked AS ({union})")
    rows = await session.exec(sa_text(f"""
        WITH {", ".join(ctes)},
        fused AS (
            SELECT id, sum(1.0 / (:k + r)) AS score,
                   CASE WHEN count(DISTINCT src) > 1 THEN 'both' ELSE min(src) END AS match
            FROM ranked GROUP BY id
        )
        SELECT i.id::text, i.title, s.name, i.published_at, f.score, f.match
        FROM fused f
        JOIN items i ON i.id = f.id
        JOIN sources s ON s.id = i.source_id
        ORDER BY f.score DESC, i.published_at DESC NULLS LAST, i.id
        LIMIT :lim
    """).bindparams(**params))
    return rows.all()


async def apply(session, topic_id, ids: list[str]) -> None:
    """Vervang de lens-rijen van een topic door `ids`. Een item dat al via de
    bron of met de hand in het topic staat houdt die herkomst; wat je met de
    hand weghaalde (item_topic_exclusions) komt er niet terug in."""
    await session.exec(sa_text(
        "DELETE FROM item_topics WHERE topic_id = :tid AND origin = 'lens'"
    ).bindparams(tid=topic_id))
    if ids:
        await session.exec(sa_text("""
            INSERT INTO item_topics (item_id, topic_id, origin)
            SELECT CAST(x AS uuid), :tid, 'lens' FROM unnest(CAST(:ids AS text[])) AS x
            WHERE NOT EXISTS (SELECT 1 FROM item_topic_exclusions e
                              WHERE e.item_id = CAST(x AS uuid) AND e.topic_id = :tid)
            ON CONFLICT (item_id, topic_id) DO NOTHING
        """).bindparams(tid=topic_id, ids=ids))
    await session.exec(sa_text(
        "UPDATE topics SET lens_refreshed_at = :now, lens_match_count = :n WHERE id = :tid"
    ).bindparams(now=datetime.now(timezone.utc), n=len(ids), tid=topic_id))


async def clear(session, topic_id) -> None:
    """Lens weg: de lens-rijen gaan eruit, de rest blijft."""
    await session.exec(sa_text(
        "DELETE FROM item_topics WHERE topic_id = :tid AND origin = 'lens'"
    ).bindparams(tid=topic_id))
    await session.exec(sa_text(
        "UPDATE topics SET lens_query = NULL, lens_refreshed_at = NULL, "
        "lens_match_count = NULL WHERE id = :tid"
    ).bindparams(tid=topic_id))


async def refresh(session, http_client, topic_id, q: str) -> int:
    """Ververs één lens. Commit niet: dat doet de aanroeper."""
    qvec = await query_vector(http_client, q)
    rows = await match(session, q, qvec)
    await apply(session, topic_id, [r[0] for r in rows])
    return len(rows)


async def refresh_all(session, http_client) -> dict:
    """Ververs elke lens; een mislukte lens laat de vorige treffers staan."""
    topics = (await session.exec(sa_text(
        "SELECT id, slug, lens_query FROM topics "
        "WHERE lens_query IS NOT NULL AND btrim(lens_query) <> '' ORDER BY sort_order, name"
    ))).all()
    refreshed = failed = 0
    for tid, slug, q in topics:
        try:
            await refresh(session, http_client, tid, q)
            await session.commit()
            refreshed += 1
        except Exception as exc:
            await session.rollback()
            failed += 1
            print(f"[lens] {slug} niet ververst: {exc!r}", flush=True)
    return {"refreshed": refreshed, "failed": failed}
