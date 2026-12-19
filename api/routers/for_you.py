"""Voor jou: de best gescoorde items van de laatste dagen, over alle topics heen.

Topics hangen aan bronnen, dus wie per topic kijkt moet eerst raden waar iets
staat. Deze lijst kijkt alleen naar quality_score (decision-scorer, percentiel-
geijkt: 10 = beste 5%) en per bron een maximum, zodat één productieve feed de
lijst niet vult. Items zonder score doen niet mee: die zijn (nog) niet
beoordeeld, en ze tussen de gescoorde zetten zou de volgorde betekenisloos maken.
"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from core.auth import require_user
from core.db import get_async_session

router = APIRouter(prefix="/for-you", tags=["for-you"])

FOR_YOU_SQL = """
    WITH ranked AS (
        SELECT i.id, i.title, i.description, i.author, i.thumbnail_url, i.media_url,
               i.source_id, s.name AS source_name, s.image_url AS source_image_url,
               i.published_at, i.format, i.status, i.processing_status,
               i.quality_score, i.scheduled_for, i.summary, i.transcript,
               ROW_NUMBER() OVER (
                   PARTITION BY i.source_id
                   ORDER BY i.quality_score DESC, i.published_at DESC NULLS LAST, i.id
               ) AS rn
        FROM items i
        JOIN sources s ON s.id = i.source_id
        WHERE s.active = true
          AND i.format IS NOT NULL
          AND i.status <> 'archived'::item_status
          AND i.quality_score IS NOT NULL
          AND COALESCE(i.published_at, i.created_at) >= now() - make_interval(days => :days)
    )
    SELECT id::text AS id, title, description, author, thumbnail_url, media_url,
           source_id::text AS source_id, source_name, source_image_url,
           published_at::text AS published_at, format::text AS format,
           status::text AS status, processing_status::text AS processing_status,
           quality_score, scheduled_for::text AS scheduled_for,
           (COALESCE(summary, '') <> '') AS has_summary,
           (COALESCE(transcript, '') <> '') AS has_transcript
    FROM ranked
    WHERE rn <= :per_source
    ORDER BY quality_score DESC, published_at DESC NULLS LAST, id
    LIMIT :lim
"""


@router.get("")
async def for_you(days: int = Query(7, ge=1, le=90),
                  per_source: int = Query(3, ge=1, le=20),
                  limit: int = Query(30, ge=1, le=100),
                  session=Depends(get_async_session), user=Depends(require_user)):
    rows = await session.execute(text(FOR_YOU_SQL),
                                 {"days": days, "per_source": per_source, "lim": limit})
    return [dict(r) for r in rows.mappings()]
