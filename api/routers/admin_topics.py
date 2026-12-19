from typing import List, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import text as sa_text

from core.auth import require_user
from core.db import get_async_session
from services import topic_lenses

router = APIRouter()


class AdminTopic(BaseModel):
    slug: str
    name: str
    sort_order: int
    item_count: int
    source_count: int
    lens_query: Optional[str] = None
    lens_match_count: Optional[int] = None
    lens_refreshed_at: Optional[str] = None


class TopicCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    lens_query: Optional[str] = Field(None, max_length=500)


class TopicUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=80)
    # Leeg of alleen spaties = lens weg. Weglaten = lens ongemoeid.
    lens_query: Optional[str] = Field(None, max_length=500)


class LensHit(BaseModel):
    id: str
    title: str
    source_name: str
    published_at: Optional[str]
    match: str


class LensPreview(BaseModel):
    count: int
    limit: int  # count == limit: de lens kapt af, maak hem strenger
    hits: List[LensHit]


class TopicOrderUpdate(BaseModel):
    slugs: List[str]


class TopicDeleteBody(BaseModel):
    reassign_to: str


class TimeSeriesStats(BaseModel):
    hours_24: int
    days_7: int


class AdminStats(BaseModel):
    total_items: int
    total_sources: int
    status_breakdown: Dict[str, int]
    type_breakdown: Dict[str, int]
    type_breakdown_24h: Dict[str, int]
    queue: Dict[str, int]
    recent_items: TimeSeriesStats


_ADMIN_TOPICS_SQL = """
    SELECT t.slug, t.name, t.sort_order,
           COUNT(DISTINCT it.item_id) AS item_count,
           COUNT(DISTINCT st.source_id) AS source_count,
           t.lens_query, t.lens_match_count, t.lens_refreshed_at
    FROM topics t
    LEFT JOIN item_topics it ON it.topic_id = t.id
    LEFT JOIN source_topics st ON st.topic_id = t.id
    {where}
    GROUP BY t.id
    ORDER BY t.sort_order, t.name
"""


def _admin_topic(r) -> AdminTopic:
    return AdminTopic(slug=r[0], name=r[1], sort_order=r[2], item_count=r[3], source_count=r[4],
                      lens_query=r[5], lens_match_count=r[6],
                      lens_refreshed_at=r[7].isoformat() if r[7] else None)


async def _get_admin_topic(session, slug: str) -> AdminTopic:
    row = (await session.execute(sa_text(_ADMIN_TOPICS_SQL.format(where="WHERE t.slug = :s")),
                                 {"s": slug})).first()
    if not row:
        raise HTTPException(status_code=404, detail="Topic not found")
    return _admin_topic(row)


def _lens_error(exc: topic_lenses.LensUnavailable) -> HTTPException:
    return HTTPException(status_code=503, detail=f"Lens niet ververst: {exc}")


@router.get("/admin/topics", response_model=List[AdminTopic])
async def list_admin_topics(session=Depends(get_async_session), user=Depends(require_user)):
    rows = (await session.execute(sa_text(_ADMIN_TOPICS_SQL.format(where="")))).all()
    return [_admin_topic(r) for r in rows]


@router.get("/admin/topics/lens-preview", response_model=LensPreview)
async def lens_preview(request: Request, q: str = Query(..., min_length=2, max_length=500),
                       session=Depends(get_async_session), user=Depends(require_user)):
    """Wat een lens zou vinden, zonder iets te schrijven: om een vraag bij te
    schaven voordat je hem opslaat."""
    try:
        qvec = await topic_lenses.query_vector(request.app.state.http_client, q)
    except topic_lenses.LensUnavailable as exc:
        raise _lens_error(exc)
    rows = await topic_lenses.match(session, q, qvec)
    return LensPreview(count=len(rows), limit=topic_lenses.LENS_LIMIT, hits=[
        LensHit(id=r[0], title=r[1], source_name=r[2],
                published_at=r[3].isoformat() if r[3] else None, match=r[5])
        for r in rows[:15]
    ])


@router.post("/admin/topics", response_model=AdminTopic)
async def create_topic(body: TopicCreate, request: Request,
                       session=Depends(get_async_session), user=Depends(require_user)):
    name = body.name.strip()
    slug = topic_lenses.slugify(name)
    if not slug:
        raise HTTPException(status_code=400, detail="Naam moet letters of cijfers bevatten")
    if (await session.execute(sa_text("SELECT 1 FROM topics WHERE slug = :s"), {"s": slug})).first():
        raise HTTPException(status_code=409, detail=f"Er is al een topic '{slug}'")
    lens = (body.lens_query or "").strip() or None
    tid = (await session.execute(sa_text("""
        INSERT INTO topics (slug, name, sort_order, lens_query)
        VALUES (:s, :n, (SELECT COALESCE(MAX(sort_order), 0) + 10 FROM topics), :q)
        RETURNING id
    """), {"s": slug, "n": name, "q": lens})).scalar_one()
    if lens:
        try:
            await topic_lenses.refresh(session, request.app.state.http_client, tid, lens)
        except topic_lenses.LensUnavailable as exc:
            await session.rollback()
            raise _lens_error(exc)
    await session.commit()
    return await _get_admin_topic(session, slug)


@router.patch("/admin/topics/{slug}", response_model=AdminTopic)
async def update_topic(slug: str, body: TopicUpdate, request: Request,
                       session=Depends(get_async_session), user=Depends(require_user)):
    """Naam en/of lens wijzigen. De slug blijft gelijk, zodat links en
    bronkoppelingen blijven werken. Een gewijzigde lens wordt meteen ververst."""
    row = (await session.execute(sa_text("SELECT id, lens_query FROM topics WHERE slug = :s"),
                                 {"s": slug})).first()
    if not row:
        raise HTTPException(status_code=404, detail="Topic not found")
    tid, old_lens = row
    if body.name is not None:
        if not body.name.strip():
            raise HTTPException(status_code=400, detail="Naam mag niet leeg zijn")
        await session.execute(sa_text("UPDATE topics SET name = :n WHERE id = :t"),
                              {"n": body.name.strip(), "t": tid})
    if body.lens_query is not None:
        lens = body.lens_query.strip()
        if not lens:
            await topic_lenses.clear(session, tid)
        elif lens != old_lens:
            await session.execute(sa_text("UPDATE topics SET lens_query = :q WHERE id = :t"),
                                  {"q": lens, "t": tid})
            try:
                await topic_lenses.refresh(session, request.app.state.http_client, tid, lens)
            except topic_lenses.LensUnavailable as exc:
                await session.rollback()
                raise _lens_error(exc)
    await session.commit()
    return await _get_admin_topic(session, slug)


@router.post("/admin/topics/{slug}/lens/refresh", response_model=AdminTopic)
async def refresh_topic_lens(slug: str, request: Request,
                             session=Depends(get_async_session), user=Depends(require_user)):
    row = (await session.execute(sa_text("SELECT id, lens_query FROM topics WHERE slug = :s"),
                                 {"s": slug})).first()
    if not row:
        raise HTTPException(status_code=404, detail="Topic not found")
    if not row[1]:
        raise HTTPException(status_code=400, detail="Dit topic heeft geen lens")
    try:
        await topic_lenses.refresh(session, request.app.state.http_client, row[0], row[1])
    except topic_lenses.LensUnavailable as exc:
        await session.rollback()
        raise _lens_error(exc)
    await session.commit()
    return await _get_admin_topic(session, slug)


@router.put("/admin/topics/order")
async def update_topic_order(body: TopicOrderUpdate,
                             session=Depends(get_async_session), user=Depends(require_user)):
    for idx, slug in enumerate(body.slugs):
        await session.execute(sa_text(
            "UPDATE topics SET sort_order = :p WHERE slug = :s"
        ), {"p": (idx + 1) * 10, "s": slug})
    await session.commit()
    return {"ok": True, "count": len(body.slugs)}


@router.delete("/admin/topics/{slug}")
async def delete_topic(slug: str, body: TopicDeleteBody,
                       session=Depends(get_async_session), user=Depends(require_user)):
    if slug == body.reassign_to:
        raise HTTPException(status_code=400, detail="Cannot reassign to the same topic")

    src = (await session.execute(sa_text("SELECT id FROM topics WHERE slug = :s"), {"s": slug})).first()
    dst = (await session.execute(sa_text("SELECT id FROM topics WHERE slug = :s"), {"s": body.reassign_to})).first()
    if not src:
        raise HTTPException(status_code=404, detail="Topic not found")
    if not dst:
        raise HTTPException(status_code=400, detail="Reassign target not found")

    src_id, dst_id = src[0], dst[0]

    # Reassign source_topics; ON CONFLICT keeps existing pairs.
    await session.execute(sa_text("""
        INSERT INTO source_topics (source_id, topic_id)
        SELECT source_id, :dst FROM source_topics WHERE topic_id = :src
        ON CONFLICT DO NOTHING
    """), {"src": src_id, "dst": dst_id})

    # Lens-treffers verhuizen niet mee: die horen bij de vraag van het oude
    # topic. Heeft het doel een eigen lens, dan vindt die zijn eigen items.
    await session.execute(sa_text("""
        INSERT INTO item_topics (item_id, topic_id, origin)
        SELECT item_id, :dst, origin FROM item_topics
        WHERE topic_id = :src AND origin <> 'lens'
        ON CONFLICT DO NOTHING
    """), {"src": src_id, "dst": dst_id})

    # Delete source rows + topic itself; topic_digests cascade.
    await session.execute(sa_text("DELETE FROM source_topics WHERE topic_id = :src"), {"src": src_id})
    await session.execute(sa_text("DELETE FROM item_topics WHERE topic_id = :src"), {"src": src_id})
    await session.execute(sa_text("DELETE FROM topics WHERE id = :src"), {"src": src_id})
    await session.commit()
    return {"ok": True, "deleted": slug, "reassigned_to": body.reassign_to}


@router.get("/admin/stats", response_model=AdminStats)
async def get_admin_stats(session=Depends(get_async_session), user=Depends(require_user)):
    """Get system statistics for admin dashboard with time-based breakdowns."""

    # Totals
    total_items = (await session.execute(sa_text("SELECT COUNT(*) FROM items"))).scalar()
    total_sources = (await session.execute(sa_text("SELECT COUNT(*) FROM sources"))).scalar()

    # Status breakdown
    status_rows = await session.execute(sa_text("""
        SELECT processing_status::text, COUNT(*)
        FROM items
        GROUP BY processing_status
    """))
    status_breakdown = {row[0]: row[1] for row in status_rows}

    # Type breakdown
    type_rows = await session.execute(sa_text("""
        SELECT type::text, COUNT(*)
        FROM items
        GROUP BY type
    """))
    type_breakdown = {row[0]: row[1] for row in type_rows}

    # Type breakdown (last 24 hours)
    type_24h_rows = await session.execute(sa_text("""
        SELECT type::text, COUNT(*)
        FROM items
        WHERE created_at > NOW() - INTERVAL '24 hours'
        GROUP BY type
    """))
    type_breakdown_24h = {row[0]: row[1] for row in type_24h_rows}

    # Queue depth
    queue_rows = await session.execute(sa_text("""
        SELECT
            COUNT(*) FILTER (WHERE processing_status = 'summarize_queued'),
            COUNT(*) FILTER (WHERE processing_status = 'summarizing'),
            COUNT(*) FILTER (WHERE processing_status = 'transcribe_queued'),
            COUNT(*) FILTER (WHERE processing_status = 'transcribing')
        FROM items
    """))
    summarize_queued, summarizing, transcribe_queued, transcribing = queue_rows.first()

    # Recent items (24 hours)
    recent_24h = (await session.execute(sa_text("""
        SELECT COUNT(*)
        FROM items
        WHERE created_at > NOW() - INTERVAL '24 hours'
    """))).scalar()

    # Recent items (7 days)
    recent_7d = (await session.execute(sa_text("""
        SELECT COUNT(*)
        FROM items
        WHERE created_at > NOW() - INTERVAL '7 days'
    """))).scalar()

    return AdminStats(
        total_items=total_items,
        total_sources=total_sources,
        status_breakdown=status_breakdown,
        type_breakdown=type_breakdown,
        type_breakdown_24h=type_breakdown_24h,
        queue={
            "summarize_queued": summarize_queued,
            "summarizing": summarizing,
            "transcribe_queued": transcribe_queued,
            "transcribing": transcribing
        },
        recent_items=TimeSeriesStats(
            hours_24=recent_24h,
            days_7=recent_7d
        )
    )
