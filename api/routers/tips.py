"""Router voor tips: aanbevelingen uit transcripten, plus zelf ingestuurde lijsten."""

import time
from datetime import date
from typing import Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from core.auth import require_user, require_user_or_inbox_token
from core.db import get_async_session
from services import tips_manual, tips_marks, tips_service

router = APIRouter()

_CACHE_TTL = 300.0
_CACHE_MAX = 16
_cache: Dict[str, Tuple[float, Optional[str], List[dict]]] = {}


async def _aggregated_works(session, since: Optional[str]) -> List[dict]:
    """Geaggregeerde werken per since-waarde, met cache (TTL 300 s)."""
    finished_at = tips_service.last_result.get("finished_at")
    key = since or ""
    entry = _cache.get(key)
    if entry is not None:
        stored_at, stored_finished, works = entry
        if stored_finished != finished_at:
            _cache.clear()
        elif time.time() - stored_at < _CACHE_TTL:
            return works
        else:
            del _cache[key]
    mentions = await tips_service.load_mentions(session)
    works_by_key = await tips_service.load_works(session)
    works = tips_service.aggregate(mentions, works_by_key, since=since)
    _cache[key] = (time.time(), finished_at, works)
    while len(_cache) > _CACHE_MAX:
        oldest = min(_cache, key=lambda k: _cache[k][0])
        del _cache[oldest]
    return works


@router.get("/tips")
async def list_tips(
    category: Optional[str] = Query(None),
    since: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    q: Optional[str] = Query(None, max_length=200),
    source: Optional[str] = Query(None),
    strong_only: bool = False,
    min_episodes: int = Query(1, ge=1, le=100),
    sort: Literal["score", "episodes", "recent", "title"] = "score",
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    session=Depends(get_async_session),
    user=Depends(require_user),
) -> dict:
    """Overzicht van aanbevolen werken met filters."""
    works = await _aggregated_works(session, since)
    return tips_service.query_works(
        works,
        category=category,
        q=q,
        source=source,
        strong_only=strong_only,
        min_episodes=min_episodes,
        sort=sort,
        limit=limit,
        offset=offset,
    )


@router.get("/tips/mentions")
async def list_tip_mentions(
    title_key: str = Query(..., max_length=300),
    category: Optional[str] = Query(None),
    since: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    session=Depends(get_async_session),
    user=Depends(require_user),
) -> dict:
    """Alle vermeldingen van één werk."""
    works = await _aggregated_works(session, since)
    for work in works:
        if work.get("title_key") != title_key:
            continue
        if category is not None and work.get("category") != category:
            continue
        return {
            "title": work.get("title"),
            "creator": work.get("creator"),
            "category": work.get("category"),
            "title_key": work.get("title_key"),
            "episodes": work.get("episodes"),
            "mentions": work.get("mentions"),
        }
    raise HTTPException(status_code=404, detail="Tip niet gevonden")


class ManualTip(BaseModel):
    title: str = Field(max_length=300)
    # Eén van tips_helpers.CATEGORIES (book, film, series, documentary, …).
    category: str = Field(max_length=40)
    creator: Optional[str] = Field(None, max_length=300)
    why: Optional[str] = Field(None, max_length=500)
    strength: Literal["strong", "medium", "weak"] = "strong"
    # Alleen nodig als deze tip van iemand anders komt dan de rest van de lijst.
    recommended_by: Optional[str] = Field(None, max_length=300)


class ManualTipsRequest(BaseModel):
    # De titel is de sleutel van de lijst: dezelfde titel opnieuw insturen vervangt hem.
    list_title: str = Field(min_length=3, max_length=200)
    recommended_by: Optional[str] = Field(None, max_length=300)
    url: Optional[str] = Field(None, max_length=2000)
    published: Optional[date] = None
    tips: List[ManualTip] = Field(min_length=1, max_length=tips_manual.MAX_TIPS)
    # Alleen kijken welke werken al bekend zijn; er wordt niets opgeslagen.
    dry_run: bool = False


@router.post("/inbox/tips")
async def submit_tips(
    body: ManualTipsRequest,
    session=Depends(get_async_session),
    user=Depends(require_user_or_inbox_token),
) -> dict:
    """Stuur zelf een lijst tips in (bv. iemands jaarlijst met favoriete films).

    Onder /inbox/, zodat het ook met het inbox-token kan (X-Stroom-Inbox-Token).
    Het antwoord zegt per tip of het werk al genoemd was, en als wat.
    """
    try:
        tips = tips_manual.clean_manual_tips(
            [tip.model_dump() for tip in body.tips], body.recommended_by)
        result = await tips_manual.submit_list(
            session,
            list_title=body.list_title,
            tips=tips,
            recommended_by=body.recommended_by,
            url=body.url,
            published=body.published,
            dry_run=body.dry_run,
        )
    except tips_manual.ManualTipsError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not body.dry_run:
        _cache.clear()
    return result


# ---------------------------------------------------------------------------
# Eigen oordeel en advies, machine-to-machine (Okavango, internal token).
# Alles onder /internal/ is in de middleware al door het token afgeschermd.
# ---------------------------------------------------------------------------

class MarkRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    # want = wil ik zien/lezen, seen = gezien, skip = niks voor mij, clear = oordeel weg.
    status: Literal["want", "seen", "skip", "clear"]
    category: Optional[str] = Field(None, max_length=40)
    situation: Optional[str] = Field(None, max_length=30)
    note: Optional[str] = Field(None, max_length=300)


class MarksRequest(BaseModel):
    marks: List[MarkRequest] = Field(min_length=1, max_length=300)


class ProfileRequest(BaseModel):
    text: str = Field(max_length=tips_marks.MAX_PROFILE_CHARS)


@router.get("/internal/tips/advice")
async def tips_advice(
    category: Optional[str] = Query(None, max_length=200),
    situation: Optional[str] = Query(None, max_length=30),
    q: Optional[str] = Query(None, max_length=200),
    limit: int = Query(30, ge=0, le=80),
    session=Depends(get_async_session),
) -> dict:
    """Smaakprofiel, eigen lijst en tips zonder oordeel, om een aanrader uit te kiezen.

    `category` is een soort (kijken, lezen, luisteren, spelen), één of meer
    categorieën met komma's, of leeg voor alles.
    """
    try:
        categories = tips_marks.parse_categories(category)
    except tips_marks.MarkError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    works = await _aggregated_works(session, None)
    marks = await tips_marks.load_marks(session)
    profile = await tips_marks.get_profile(session)
    return tips_marks.build_advice(works, marks, profile, categories=categories,
                                   situation=situation, q=q, limit=limit)


@router.post("/internal/tips/mark")
async def tips_mark(body: MarkRequest, session=Depends(get_async_session)) -> dict:
    """Leg één oordeel vast: wil ik zien, gezien, niks voor mij, of haal het weg."""
    return (await _save_marks(session, [body]))[0]


@router.post("/internal/tips/marks")
async def tips_marks_bulk(body: MarksRequest, session=Depends(get_async_session)) -> dict:
    """Leg een hele lijst oordelen vast; bij één fout wordt er niets opgeslagen."""
    saved = await _save_marks(session, body.marks)
    return {"saved": len(saved), "marks": saved}


async def _save_marks(session, requests: List[MarkRequest]) -> List[dict]:
    works = await _aggregated_works(session, None)
    marks = await tips_marks.load_marks(session)
    saved = []
    try:
        for n, req in enumerate(requests, start=1):
            try:
                saved.append(await tips_marks.set_mark(
                    session, marks, works, title=req.title, status=req.status,
                    category=req.category, situation=req.situation, note=req.note))
            except tips_marks.MarkError as exc:
                prefix = f"Oordeel {n}: " if len(requests) > 1 else ""
                raise HTTPException(status_code=400, detail=prefix + str(exc))
    except HTTPException:
        await session.rollback()
        raise
    await session.commit()
    return saved


@router.get("/internal/tips/profile")
async def tips_profile_get(session=Depends(get_async_session)) -> dict:
    return {"text": await tips_marks.get_profile(session)}


@router.put("/internal/tips/profile")
async def tips_profile_put(body: ProfileRequest, session=Depends(get_async_session)) -> dict:
    """Vervang het smaakprofiel (één tekst, in gewone taal)."""
    try:
        text = await tips_marks.set_profile(session, body.text)
    except tips_marks.MarkError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    await session.commit()
    return {"text": text}
