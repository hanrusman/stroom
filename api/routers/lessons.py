from datetime import datetime
from typing import List, Literal, Optional
from uuid import UUID

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import text as sa_text

from core.auth import require_user
from core.db import async_session_maker, get_async_session
from services import search_query
from services.llm_service import LLMService, parse_llm_json
from services.vikunja_service import VikunjaService

router = APIRouter()


def _vikunja(request: Request) -> VikunjaService:
    return VikunjaService(request.app.state.http_client)


# ---- Models ----


class LessonRead(BaseModel):
    id: str
    idx: int
    title: str
    body: str
    rating: Optional[int]
    rated_at: Optional[str]
    item_id: str
    item_title: str
    source_name: str
    media_url: Optional[str]
    expansion: Optional[str] = None
    expansion_model: Optional[str] = None
    expansion_generated_at: Optional[str] = None
    vikunja_task_id: Optional[int] = None


class LessonExport(BaseModel):
    id: str
    item_id: str
    idx: int
    title: str
    body: str
    expansion: Optional[str]
    rating: Optional[int]
    created_at: str
    item_title: str
    item_published_at: Optional[str]
    source_name: str
    media_url: Optional[str]
    topics: List[str]


class LessonExportPage(BaseModel):
    lessons: List[LessonExport]
    next_after: Optional[str]


class LessonRating(BaseModel):
    rating: Optional[int]  # 1, -1, or None


# Vrije modelnaam — geldige set is dynamisch (zie GET /admin/models).
DigestModel = str
DigestWindow = Literal["daily", "weekly"]
LessonsDigestFilter = Literal["useful", "not-useful", "all"]

# Stroom-naam → LiteLLM-alias: altijd via resolve_model (pipeline.digest_model_map).
from pipeline.digest_model_map import resolve_model  # noqa: E402
_WINDOW_HOURS: dict[str, int] = {"daily": 24, "weekly": 168}
_FILTER_RATING: dict[str, int] = {"useful": 1, "not-useful": -1, "all": 0}
_DIGEST_GENERATION_STALE_MIN = 10
_DIGEST_MAX_LESSONS = 80


_LESSON_SELECT = (
    "SELECT l.id::text, l.idx, l.title, l.body, l.rating, l.rated_at, "
    "       l.item_id::text, i.title, s.name, i.media_url, "
    "       l.expansion, l.expansion_model, l.expansion_generated_at, "
    "       l.vikunja_task_id "
    "FROM lessons l "
    "JOIN items i ON i.id = l.item_id "
    "JOIN sources s ON s.id = i.source_id"
)


def _lesson_row(r) -> LessonRead:
    # Handle both old queries (13 cols) and new queries (14 cols with vikunja_task_id)
    vikunja_task_id = r[13] if len(r) > 13 else None
    return LessonRead(
        id=r[0], idx=r[1], title=r[2], body=r[3],
        rating=r[4], rated_at=str(r[5]) if r[5] else None,
        item_id=r[6], item_title=r[7], source_name=r[8], media_url=r[9],
        expansion=r[10],
        expansion_model=r[11],
        expansion_generated_at=str(r[12]) if r[12] else None,
        vikunja_task_id=vikunja_task_id,
    )


# ---- Read endpoints ----


@router.get("/huygens/items/{item_id}/lessons", response_model=List[LessonRead])
async def list_lessons(item_id: str, session=Depends(get_async_session)):
    result = await session.exec(sa_text(
        f"{_LESSON_SELECT} WHERE l.item_id = CAST(:i AS uuid) ORDER BY l.idx ASC"
    ).bindparams(i=item_id))
    return [_lesson_row(r) for r in result.all()]


@router.get("/lessons", response_model=List[LessonRead])
async def list_all_lessons(rating: Optional[int] = Query(None, description="Filter op rating: 1, -1, of leeg voor alles"),
                           limit: int = Query(200, le=1000),
                           session=Depends(get_async_session),
                           user=Depends(require_user)):
    """Cross-item lessons-overzicht. Default: alleen +1 (nuttig)."""
    where = ""
    params: dict = {"lim": limit}
    if rating in (1, -1):
        where = "WHERE l.rating = :r"
        params["r"] = rating
    elif rating is None:
        where = "WHERE l.rating = 1"
    result = await session.exec(sa_text(
        f"{_LESSON_SELECT} {where} ORDER BY l.rated_at DESC NULLS LAST, l.idx ASC LIMIT :lim"
    ).bindparams(**params))
    return [_lesson_row(r) for r in result.all()]


@router.get("/internal/lessons/search", response_model=List[LessonRead])
async def search_lessons(
    q: str = Query("", max_length=200, description=(
        "Zoekvraag op title+body+expansion, met NL+EN-stemming en websearch-syntax "
        "(\"frase\", OR, -uitsluiting). Lessen met alle woorden eerst, daarna die met "
        "een deel. Leeg = alles, nieuwste beoordeling eerst.")),
    rating: int = Query(1, description="1 = positief (default), -1 = negatief, 0 = alles."),
    limit: int = Query(10, ge=1, le=50),
    session=Depends(get_async_session),
):
    """Machine-to-machine zoek over de lessons-corpus.

    Auth via internal-token middleware (zie main.py _INTERNAL_TOKEN_PATH_PREFIXES).
    Bedoeld voor Okavango's `search_stroom_lessons`-tool.
    """
    if rating not in (1, -1, 0):
        raise HTTPException(status_code=400, detail="rating must be 1, -1, or 0")

    where_parts: list[str] = []
    params: dict = {"lim": limit}
    order = "l.rated_at DESC NULLS LAST, l.idx ASC"

    if rating in (1, -1):
        where_parts.append("l.rating = :r")
        params["r"] = rating

    if q.strip():
        tsq, excl = await search_query.build(session, q)
        if tsq is None:
            return []  # alleen stopwoorden of leestekens
        terms = search_query.required_terms(tsq)
        if terms:
            # Elke positieve term mag raken; wie er meer raakt staat hoger.
            # Uitsluitingen gelden voor de hele vraag.
            params["tsq"] = " | ".join(f"({t})" for t in terms)
            where_parts.append("l.search_tsv @@ CAST(:tsq AS tsquery)")
            if excl:
                params["excl"] = excl
                where_parts.append("NOT l.search_tsv @@ CAST(:excl AS tsquery)")
            hits = []
            for n, term in enumerate(terms):
                params[f"t{n}"] = term
                hits.append(f"(l.search_tsv @@ CAST(:t{n} AS tsquery))::int")
            rank_by = f"({' + '.join(hits)}) DESC, "
        else:
            # Alleen uitsluitingen ('-excel'): de vraag zelf is het filter.
            params["tsq"] = tsq
            where_parts.append("l.search_tsv @@ CAST(:tsq AS tsquery)")
            rank_by = ""
        order = f"{rank_by}ts_rank(l.search_tsv, CAST(:tsq AS tsquery)) DESC, {order}"

    where_clause = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""

    result = await session.exec(sa_text(
        f"{_LESSON_SELECT} {where_clause} ORDER BY {order} LIMIT :lim"
    ).bindparams(**params))
    return [_lesson_row(r) for r in result.all()]


@router.get("/internal/lessons/export", response_model=LessonExportPage)
async def export_lessons(
    after: Optional[UUID] = Query(None, description="Laatst ontvangen les-id voor keyset-paginering."),
    limit: int = Query(500, ge=1, le=1000),
    session=Depends(get_async_session),
):
    """Volledige keyset-export van alle lessen voor nachtelijke sync (o.a. Hindsight).

    Auth via internal-token middleware (zie main.py _INTERNAL_TOKEN_PATH_PREFIXES).
    Bewust een volledige doorloop in plaats van 'gewijzigd sinds': een weggenomen
    beoordeling zet `rated_at` op NULL en verwijderde lessen laten geen spoor na,
    waardoor een wijzigingsdatum die zou missen.
    """
    where = "WHERE l.id > CAST(:after AS uuid)" if after is not None else ""
    params: dict = {"lim": limit + 1}
    if after is not None:
        params["after"] = str(after)

    result = await session.exec(sa_text(
        "SELECT l.id::text, l.item_id::text, l.idx, l.title, l.body, "
        "       l.expansion, l.rating, l.created_at, "
        "       i.title, i.published_at, s.name, i.media_url, "
        "       ARRAY("
        "           SELECT t.slug FROM item_topics it "
        "           JOIN topics t ON t.id = it.topic_id "
        "           WHERE it.item_id = l.item_id "
        "           ORDER BY t.slug"
        "       ) "
        "FROM lessons l "
        "JOIN items i ON i.id = l.item_id "
        "JOIN sources s ON s.id = i.source_id "
        f"{where} "
        "ORDER BY l.id ASC "
        "LIMIT :lim"
    ).bindparams(**params))
    rows = result.all()

    has_more = len(rows) > limit
    lessons = [
        LessonExport(
            id=r[0],
            item_id=r[1],
            idx=r[2],
            title=r[3],
            body=r[4],
            expansion=r[5],
            rating=r[6],
            created_at=r[7].isoformat(),
            item_title=r[8],
            item_published_at=r[9].isoformat() if r[9] else None,
            source_name=r[10],
            media_url=r[11],
            topics=list(r[12]) if r[12] else [],
        )
        for r in rows[:limit]
    ]
    next_after = lessons[-1].id if has_more else None
    return LessonExportPage(lessons=lessons, next_after=next_after)


@router.post("/lessons/{lesson_id}/rate", response_model=LessonRead)
async def rate_lesson(lesson_id: str, body: LessonRating, session=Depends(get_async_session)):
    if body.rating not in (None, 1, -1):
        raise HTTPException(status_code=400, detail="rating must be 1, -1, or null")
    if body.rating is None:
        await session.exec(sa_text(
            "UPDATE lessons SET rating = NULL, rated_at = NULL WHERE id = CAST(:i AS uuid)"
        ).bindparams(i=lesson_id))
    else:
        await session.exec(sa_text(
            "UPDATE lessons SET rating = :r, rated_at = now() WHERE id = CAST(:i AS uuid)"
        ).bindparams(r=body.rating, i=lesson_id))
    await session.commit()
    result = await session.exec(sa_text(
        f"{_LESSON_SELECT} WHERE l.id = CAST(:i AS uuid)"
    ).bindparams(i=lesson_id))
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="lesson not found")
    return _lesson_row(row)


@router.post("/lessons/{lesson_id}/send-to-vikunja", response_model=dict)
async def send_lesson_to_vikunja(
    lesson_id: str,
    request: Request,
    session=Depends(get_async_session),
    user=Depends(require_user)
):
    """Send a lesson to Vikunja inbox."""
    # Get lesson details with item info
    result = await session.exec(sa_text(
        "SELECT l.id, l.title, l.body, l.vikunja_task_id, "
        "       i.title as item_title, s.name as source_name, i.media_url, "
        "       t.name as topic_name "
        "FROM lessons l "
        "JOIN items i ON i.id = l.item_id "
        "JOIN sources s ON s.id = i.source_id "
        "LEFT JOIN item_topics it ON it.item_id = i.id "
        "LEFT JOIN topics t ON t.id = it.topic_id "
        "WHERE l.id = CAST(:lid AS uuid) "
        "LIMIT 1"
    ).bindparams(lid=lesson_id))
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Lesson not found")

    # Check if already sent
    if row.vikunja_task_id:
        return {"success": True, "task_id": row.vikunja_task_id, "already_sent": True}

    # Send to Vikunja
    task_id = await _vikunja(request).send_lesson_to_inbox(
        session=session,
        lesson_id=lesson_id,
        title=row.title,
        body=row.body,
        source_name=row.source_name or "Onbekende bron",
        item_title=row.item_title or "Onbekend item",
        media_url=row.media_url,
        topic_name=row.topic_name or "Stroom"
    )

    return {"success": True, "task_id": task_id, "already_sent": False}


# ---- Distill more lessons ----


def _llm(request: Request) -> LLMService:
    return LLMService(request.app.state.http_client)


def _next_idx(rows: list[tuple]) -> int:
    return (max((r[0] for r in rows), default=0) + 1)


@router.post("/huygens/items/{item_id}/lessons/distill", response_model=List[LessonRead])
async def distill_more_lessons(item_id: str,
                               request: Request,
                               model: DigestModel = Query("cloud-kimi"),
                               session=Depends(get_async_session),
                               user=Depends(require_user)):
    """Genereer extra kernlessen uit transcript (of summary als geen transcript). LLM mag 0 teruggeven."""
    model_alias = resolve_model(model)
    item_row = (await session.exec(sa_text(
        "SELECT title, transcript, summary FROM items WHERE id = CAST(:i AS uuid)"
    ).bindparams(i=item_id))).first()
    if not item_row:
        raise HTTPException(status_code=404, detail="Item not found")

    title, transcript, summary = item_row
    body_text = (transcript or "").strip() or (summary or "").strip()
    if not body_text:
        raise HTTPException(status_code=400, detail="Item heeft geen transcript of samenvatting.")

    existing = (await session.exec(sa_text(
        "SELECT idx, title, body FROM lessons WHERE item_id = CAST(:i AS uuid) ORDER BY idx ASC"
    ).bindparams(i=item_id))).all()

    existing_lines = "\n".join(f"- {r[1]}: {r[2]}" for r in existing) or "(nog geen lessen)"

    system = (
        "Je destilleert kernlessen uit een bron (podcast/artikel). "
        "Je hebt al een lijst bestaande lessen gekregen. Lever ALLEEN nieuwe, niet-redundante lessen. "
        "Als alles al gezegd is, lever een lege lijst.\n\n"
        "Output: strikt JSON, vorm: {\"lessons\": [{\"title\": \"…\", \"body\": \"…\"}]}\n"
        "- title: korte kop (4-8 woorden)\n"
        "- body: 1-3 zinnen, concreet en bruikbaar\n"
        "Maximaal 5 nieuwe lessen. Liever 0 dan dubbel."
    )
    user_prompt = (
        f"Bron: '{title}'\n\nBestaande lessen:\n{existing_lines}\n\n"
        f"Tekst:\n{body_text[:18000]}"
    )

    # Geen denkstand: JSON, maar de lessen zelf zijn Nederlands proza.
    raw = await _llm(request).call_llm(
        model_alias,
        [{"role": "system", "content": system}, {"role": "user", "content": user_prompt}],
        temperature=0.4, response_format="json_object", timeout=240.0,
    )

    import json
    try:
        data = parse_llm_json(raw)
        new_lessons = data.get("lessons", []) or []
    except (json.JSONDecodeError, AttributeError):
        print(f"[distill] geen geldig JSON van {model_alias}: {raw[:300]!r}", flush=True)
        raise HTTPException(status_code=502, detail=f"LLM ({model}) gaf geen geldig JSON terug")

    next_i = _next_idx(existing)
    inserted = 0
    for entry in new_lessons:
        t = (entry.get("title") or "").strip()
        b = (entry.get("body") or "").strip()
        if not t or not b:
            continue
        await session.exec(sa_text(
            "INSERT INTO lessons (item_id, idx, title, body) "
            "VALUES (CAST(:i AS uuid), :idx, :t, :b)"
        ).bindparams(i=item_id, idx=next_i, t=t, b=b))
        next_i += 1
        inserted += 1
    if inserted:
        await session.commit()

    result = await session.exec(sa_text(
        f"{_LESSON_SELECT} WHERE l.item_id = CAST(:i AS uuid) ORDER BY l.idx ASC"
    ).bindparams(i=item_id))
    return [_lesson_row(r) for r in result.all()]


# ---- Expand single lesson ----


@router.post("/lessons/{lesson_id}/expand", response_model=LessonRead)
async def expand_lesson(lesson_id: str,
                        request: Request,
                        model: DigestModel = Query("cloud-kimi"),
                        force: bool = Query(False, description="Hergenereer ook als er al een expansion is"),
                        session=Depends(get_async_session),
                        user=Depends(require_user)):
    model_alias = resolve_model(model)
    row = (await session.exec(sa_text(
        "SELECT l.title, l.body, l.expansion, i.title, i.transcript, i.summary "
        "FROM lessons l JOIN items i ON i.id = l.item_id "
        "WHERE l.id = CAST(:i AS uuid)"
    ).bindparams(i=lesson_id))).first()
    if not row:
        raise HTTPException(status_code=404, detail="Lesson not found")

    l_title, l_body, l_expansion, i_title, transcript, summary = row
    if l_expansion and not force:
        # Cached — gewoon teruggeven
        result = await session.exec(sa_text(
            f"{_LESSON_SELECT} WHERE l.id = CAST(:i AS uuid)"
        ).bindparams(i=lesson_id))
        return _lesson_row(result.first())

    context = (transcript or "").strip() or (summary or "").strip()
    if not context:
        raise HTTPException(status_code=400, detail="Geen brontekst om uit te diepen.")

    system = (
        "Je bent een analytische gids. Diep een specifieke kernles uit met behulp van de brontekst. "
        "Schrijf 2-4 alinea's in het Nederlands. Wees concreet: voorbeelden uit de bron, mogelijke "
        "tegenwerpingen, verbindingen met bredere concepten. Geen marketingtaal. Markdown toegestaan."
    )
    user_prompt = (
        f"Bron: '{i_title}'\n\nLes — **{l_title}**: {l_body}\n\nBrontekst (fragment):\n{context[:18000]}"
    )

    # Geen denkstand: Nederlands proza, dus de host-standaard.
    expansion = await _llm(request).call_llm(
        model_alias,
        [{"role": "system", "content": system}, {"role": "user", "content": user_prompt}],
        temperature=0.5, timeout=240.0,
    )

    await session.exec(sa_text(
        "UPDATE lessons SET expansion=:e, expansion_model=:m, expansion_generated_at=now() "
        "WHERE id = CAST(:i AS uuid)"
    ).bindparams(e=expansion.strip(), m=model_alias, i=lesson_id))
    await session.commit()

    result = await session.exec(sa_text(
        f"{_LESSON_SELECT} WHERE l.id = CAST(:i AS uuid)"
    ).bindparams(i=lesson_id))
    return _lesson_row(result.first())


# ---- Lessons digest ----


class LessonsDigest(BaseModel):
    markdown: Optional[str]
    lesson_count: Optional[int]
    model: Optional[str]
    window_hours: int
    rating: int
    generated_at: Optional[str]
    is_generating: bool = False
    error: Optional[str] = None


def _filter_to_rating(f: str) -> int:
    return _FILTER_RATING[f]


@router.get("/lessons/digest", response_model=LessonsDigest)
async def get_lessons_digest(window: DigestWindow = Query("weekly"),
                             filter: LessonsDigestFilter = Query("useful"),
                             session=Depends(get_async_session)):
    w = _WINDOW_HOURS[window]
    r = _filter_to_rating(filter)
    row = (await session.exec(sa_text(
        "SELECT markdown, lesson_count, model, window_hours, rating, generated_at, is_generating, error "
        "FROM lessons_digests WHERE window_hours = :w AND rating = :r"
    ).bindparams(w=w, r=r))).first()
    if not row:
        raise HTTPException(status_code=404, detail="No digest yet")
    return LessonsDigest(
        markdown=row[0], lesson_count=row[1], model=row[2],
        window_hours=row[3], rating=row[4],
        generated_at=str(row[5]) if row[5] else None,
        is_generating=row[6], error=row[7],
    )


async def _run_lessons_digest_generation(window_hours: int, rating: int, model_alias: str):
    """Background-task: bouw digest uit lessen in venster (op basis van rated_at)."""
    try:
        async with async_session_maker() as bg:
            # Zet generation_started_at NU pas — dit is het moment dat de generatie écht begint
            await bg.exec(sa_text(
                "UPDATE lessons_digests SET generation_started_at=now() "
                "WHERE window_hours=:w AND rating=:r"
            ).bindparams(w=window_hours, r=rating))
            await bg.commit()

            where_rating = "AND l.rating = :r" if rating in (1, -1) else ""
            params: dict = {"w_int": f"{window_hours} hours", "lim": _DIGEST_MAX_LESSONS}
            if rating in (1, -1):
                params["r"] = rating
            rows = (await bg.exec(sa_text(
                f"""
                SELECT l.title, l.body, l.rating, l.rated_at,
                       i.id::text, i.title, s.name, i.media_url
                FROM lessons l
                JOIN items i ON i.id = l.item_id
                JOIN sources s ON s.id = i.source_id
                WHERE l.rated_at >= now() - INTERVAL '{window_hours} hours'
                  {where_rating}
                ORDER BY l.rated_at DESC
                LIMIT :lim
                """
            ).bindparams(**{k: v for k, v in params.items() if k != "w_int"}))).all()

            if not rows:
                await bg.exec(sa_text(
                    "UPDATE lessons_digests SET is_generating=false, error=:e "
                    "WHERE window_hours=:w AND rating=:r"
                ).bindparams(e=f"Geen lessen in laatste {window_hours}u", w=window_hours, r=rating))
                await bg.commit()
                return

            blocks: list[str] = []
            for l_title, l_body, l_rating, l_rated, i_id, i_title, s_name, m_url in rows:
                marker = "👍" if l_rating == 1 else "👎" if l_rating == -1 else "·"
                src_link = f"[{s_name} — {i_title}]({m_url})" if m_url else f"{s_name} — {i_title}"
                blocks.append(f"- {marker} **{l_title}** — {l_body}\n  _bron: {src_link}_")

            corpus = "\n".join(blocks)
            window_label = "week" if window_hours >= 168 else "dag"
            rating_label = (
                "kernlessen die je als nuttig hebt aangemerkt" if rating == 1
                else "lessen die je als níet-nuttig hebt aangemerkt" if rating == -1
                else "alle gerate lessen"
            )

            system = (
                f"Je schrijft een persoonlijke {window_label}-digest van {rating_label}. "
                "Groepeer in 3-6 thema-clusters. Per cluster:\n"
                "- een H3-kop (`### Thema`)\n"
                "- 2-4 zinnen die de gemeenschappelijke draad uitleggen\n"
                "- verwijs naar bronnen met de markdown-links die in de input staan; verzin geen URLs.\n\n"
                "Sluit af met een `## Actiepunten` lijst (max 5 bullets) met concrete dingen om mee te doen.\n"
                "Wees scherp, geen marketingtaal."
            )
            user_prompt = f"Lessen van laatste {window_hours}u:\n\n{corpus}"

            from services.llm_service import LLMService as _LS
            client = httpx.AsyncClient(timeout=300.0)
            try:
                llm = _LS(client)
                # Geen denkstand: Nederlands proza, dus de host-standaard.
                markdown = await llm.call_llm(
                    model_alias,
                    [{"role": "system", "content": system}, {"role": "user", "content": user_prompt}],
                    temperature=0.4, timeout=300.0,
                )
            finally:
                await client.aclose()

            await bg.exec(sa_text(
                "UPDATE lessons_digests SET markdown=:m, lesson_count=:n, model=:ml, "
                "generated_at=now(), is_generating=false, error=NULL "
                "WHERE window_hours=:w AND rating=:r"
            ).bindparams(m=markdown.strip(), n=len(rows), ml=model_alias, w=window_hours, r=rating))
            await bg.commit()
            print(f"[lessons-digest bg] w={window_hours} r={rating} klaar — {len(rows)} lessen", flush=True)
    except Exception as exc:
        try:
            async with async_session_maker() as bg:
                await bg.exec(sa_text(
                    "UPDATE lessons_digests SET is_generating=false, error=:e "
                    "WHERE window_hours=:w AND rating=:r"
                ).bindparams(e=str(exc)[:500], w=window_hours, r=rating))
                await bg.commit()
        except Exception:
            pass
        print(f"[lessons-digest bg] faalde: {exc}", flush=True)


@router.post("/lessons/digest", response_model=LessonsDigest)
async def regenerate_lessons_digest(background_tasks: BackgroundTasks,
                                    model: DigestModel = Query("cloud-kimi"),
                                    window: DigestWindow = Query("weekly"),
                                    filter: LessonsDigestFilter = Query("useful"),
                                    session=Depends(get_async_session),
                                    user=Depends(require_user)):
    w = _WINDOW_HOURS[window]
    r = _filter_to_rating(filter)
    model_alias = resolve_model(model)

    existing = (await session.exec(sa_text(
        "SELECT is_generating, generation_started_at FROM lessons_digests "
        "WHERE window_hours=:w AND rating=:r"
    ).bindparams(w=w, r=r))).first()

    if existing and existing[0]:
        started = existing[1]
        if started is None:
            raise HTTPException(status_code=409, detail="Staat in de wachtrij — even wachten.")
        if (datetime.now(started.tzinfo) - started).total_seconds() < _DIGEST_GENERATION_STALE_MIN * 60:
            raise HTTPException(status_code=409, detail="Genereren is al bezig — even wachten.")

    # generation_started_at wordt pas gezet wanneer de task daadwerkelijk begint (in de worker)
    if existing:
        await session.exec(sa_text(
            "UPDATE lessons_digests SET is_generating=true, generation_started_at=NULL, "
            "queued_at=now(), error=NULL "
            "WHERE window_hours=:w AND rating=:r"
        ).bindparams(w=w, r=r))
    else:
        await session.exec(sa_text(
            "INSERT INTO lessons_digests (window_hours, rating, is_generating, generation_started_at, queued_at) "
            "VALUES (:w, :r, true, NULL, now())"
        ).bindparams(w=w, r=r))
    await session.commit()

    background_tasks.add_task(_run_lessons_digest_generation, w, r, model_alias)

    # Geef de huidige rij terug (markdown kan nog leeg zijn).
    row = (await session.exec(sa_text(
        "SELECT markdown, lesson_count, model, window_hours, rating, generated_at, is_generating, error "
        "FROM lessons_digests WHERE window_hours=:w AND rating=:r"
    ).bindparams(w=w, r=r))).first()
    return LessonsDigest(
        markdown=row[0], lesson_count=row[1], model=row[2],
        window_hours=row[3], rating=row[4],
        generated_at=str(row[5]) if row[5] else None,
        is_generating=row[6], error=row[7],
    )
