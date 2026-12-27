import re
import shutil
from datetime import date, timedelta
from typing import Annotated, Dict, List, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlalchemy import text as sql

from core.db import get_async_session
from pipeline.digest_model_map import RetiredModelError, resolve_model
from services import podcast_daily as pd
from services import podcast_editor as editing
from services import podcast_feed as feed
from services import podcast_listener as listening
from services import podcast_page as pages
from services import podcast_plan as planner
from services import podcast_script as ps
from services.llm_service import LLMService

router = APIRouter(prefix="/podcast-daily", tags=["Dagpodcast"])


class RenderRequest(BaseModel):
    script: str = Field(min_length=1, max_length=pd.MAX_SCRIPT_CHARS)
    day: Optional[date] = None
    minutes: Optional[Literal[15, 30, 60]] = None
    title: Optional[str] = Field(None, max_length=200)
    voices: Optional[Dict[str, str]] = None

    @field_validator("script")
    @classmethod
    def valid_script(cls, value):
        pd.parse_script(value)
        return value


class PlanRequest(BaseModel):
    minutes: Optional[Literal[15, 30, 60]] = None     # None = deze dag geen aflevering
    auto_record: bool = True


class ScriptRequest(BaseModel):
    minutes: Optional[Literal[15, 30, 60]] = None
    model: Optional[str] = Field(None, min_length=1, max_length=80)
    auto_record: Optional[bool] = None


SourceLine = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ListenerRequest(BaseModel):
    """Bronnen als "Naam" of "Naam|podcast": altijd en vaak worden nooit naverteld, zelden krijgt voorrang."""
    always: List[SourceLine] = Field(default_factory=list, max_length=100)
    often: List[SourceLine] = Field(default_factory=list, max_length=100)
    seldom: List[SourceLine] = Field(default_factory=list, max_length=100)


class EditorRequest(BaseModel):
    enabled: bool = True
    profile: str = Field("", max_length=editing.MAX_PROFILE)
    news: List[SourceLine] = Field(default_factory=list, max_length=100)


DISABLED = "De dagpodcast staat uit: zet PODCAST_DAILY_ENABLED en de Gemini-sleutel."


@router.get("")
async def overview(session=Depends(get_async_session)):
    rows = (await session.execute(sql(
        f"SELECT {pd.COLUMNS} FROM podcast_episodes ORDER BY created_at DESC LIMIT 30"))).mappings()
    return {"configured": pd.enabled(), "model": pd.model_name(), **await pd.usage(session),
            "episodes": [pd.public_job(row) for row in rows]}


@router.post("", status_code=202)
async def render(body: RenderRequest, session=Depends(get_async_session)):
    if not pd.enabled():
        raise HTTPException(503, DISABLED)
    return await pd.enqueue(session, body.script, day=body.day, minutes=body.minutes,
                            title=body.title, voices=body.voices)


@router.get("/material")
async def material(session=Depends(get_async_session)):
    """Wat er nu ligt om een script van te maken, en welke lengte dat kan dragen."""
    found = await ps.gather(session)
    wpm = await ps.measured_wpm(session)
    lengths = {}
    for minutes in (15, 30, 60):
        try:
            lengths[str(minutes)] = ps.budget(minutes, wpm, found)
        except ps.ScriptError as exc:
            lengths[str(minutes)] = {"error": str(exc)}
    return {"hours": ps.window_hours(), **ps.stats(found), "lengths": lengths}


@router.get("/listener")
async def listener(session=Depends(get_async_session)):
    """Welke bronnen de luisteraar zelf al hoort, en welke regels bij geen actieve bron horen."""
    found = await listening.load(session)
    return {**found.lists, "unmatched": await listening.unmatched(session, found)}


@router.put("/listener")
async def set_listener(body: ListenerRequest, session=Depends(get_async_session)):
    saved = await listening.save(session, body.always, body.often, body.seldom)
    return {**saved.lists, "unmatched": await listening.unmatched(session, saved)}


@router.get("/editor")
async def editor(session=Depends(get_async_session)):
    """Het profiel en de nieuwsbronnen van de redacteur, en of hij aan staat."""
    found = await editing.load(session)
    return {**found.__dict__, "active": found.active}


@router.put("/editor")
async def set_editor(body: EditorRequest, session=Depends(get_async_session)):
    saved = await editing.save(session, editing.Settings(body.enabled, body.profile, body.news))
    return {**saved.__dict__, "active": saved.active}


@router.get("/preview")
async def preview(request: Request, minutes: Literal[15, 30, 60] = 15, session=Depends(get_async_session)):
    """Wat de redacteur nu zou kiezen, zonder iets te schrijven of op te nemen. Kost één modelaanroep."""
    found = await ps.gather(session)
    model, wpm = await ps.default_model(session), await ps.measured_wpm(session)
    await session.rollback()                    # geen verbinding vasthouden tijdens de modelaanroep
    try:
        return await ps.preview(LLMService(request.app.state.http_client), model, found, minutes, wpm)
    except ps.ScriptError as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/feed")
async def feed_address():
    """Het adres om in een podcastapp te plakken. Alleen na inloggen: wie het heeft, kan meeluisteren."""
    url = planner.feed_url()
    if not url:
        raise HTTPException(503, "De feed heeft PODCAST_DAILY_PUBLIC_URL en een sleutel voor de links nodig.")
    return {"url": url}


@router.put("/days/{day}")
async def plan(day: date, body: PlanRequest, session=Depends(get_async_session)):
    """De lengtekeuze voor een dag. Het script wordt pas geschreven als erom gevraagd wordt."""
    existing = (await session.execute(sql("SELECT id, status FROM podcast_episodes WHERE day=:day"),
                                      {"day": day})).mappings().first()
    if body.minutes is None:
        if existing and existing["status"] != "planned":
            raise HTTPException(409, "Deze dag heeft al een aflevering; verwijder die eerst.")
        await session.execute(sql("DELETE FROM podcast_episodes WHERE day=:day AND status='planned'"), {"day": day})
        await session.commit()
        return {"day": day.isoformat(), "minutes": None, "status": None}
    params = {"day": day, "minutes": body.minutes, "auto": body.auto_record}
    if existing:
        row = (await session.execute(sql(f"""
            UPDATE podcast_episodes SET minutes=:minutes, auto_record=:auto WHERE day=:day RETURNING {pd.COLUMNS}
        """), params)).mappings().one()
    else:
        row = (await session.execute(sql(f"""
            INSERT INTO podcast_episodes(id, day, minutes, status, model, auto_record)
            VALUES (gen_random_uuid(), :day, :minutes, 'planned', :model, :auto) RETURNING {pd.COLUMNS}
        """), {**params, "model": pd.model_name()})).mappings().one()
    await session.commit()
    return pd.public_job(row)


@router.post("/days/{day}/script", status_code=202)
async def write(day: date, body: Optional[ScriptRequest] = None, session=Depends(get_async_session)):
    """Vraag het script voor een dag aan; de worker schrijft het uit het materiaal van de laatste uren."""
    body = body or ScriptRequest()
    if not pd.enabled():
        raise HTTPException(503, DISABLED)
    if body.model:
        try:
            resolve_model(body.model)
        except RetiredModelError as exc:
            raise HTTPException(400, str(exc)) from None
    existing = (await session.execute(sql("SELECT id, status, minutes FROM podcast_episodes WHERE day=:day FOR UPDATE"),
                                      {"day": day})).mappings().first()
    if existing and existing["status"] in ("scripting", "rendering"):
        raise HTTPException(409, "Voor deze dag wordt al een script geschreven of een opname gemaakt.")
    minutes = body.minutes or (existing["minutes"] if existing else None)
    if not minutes:
        raise HTTPException(422, "Kies eerst een lengte: 15, 30 of 60 minuten.")
    params = {"day": day, "minutes": minutes, "model": body.model, "auto": body.auto_record}
    if existing:
        row = (await session.execute(sql(f"""
            UPDATE podcast_episodes SET status='scripting', minutes=:minutes, script_model=:model, message=NULL,
                auto_record=COALESCE(:auto, auto_record), queued_at=now(), finished_at=NULL
            WHERE day=:day RETURNING {pd.COLUMNS}
        """), params)).mappings().one()
    else:
        row = (await session.execute(sql(f"""
            INSERT INTO podcast_episodes(id, day, minutes, status, model, script_model, auto_record, queued_at)
            VALUES (gen_random_uuid(), :day, :minutes, 'scripting', :tts, :model, COALESCE(:auto, true), now())
            RETURNING {pd.COLUMNS}
        """), {**params, "tts": pd.model_name()})).mappings().one()
    await session.commit()
    return pd.public_job(row)


@router.post("/link/{day}/length/{minutes}")
async def choose_link(day: date, minutes: int, request: Request, background: BackgroundTasks,
                      sig: str = "", session=Depends(get_async_session)):
    """De knop uit de avondvraag. Geen login: de handtekening in de link is het bewijs."""
    if minutes not in planner.LENGTHS or not planner.valid(day, minutes, sig):
        raise HTTPException(403, "Deze link klopt niet.")
    today = planner.now().date()
    if not today <= day <= today + timedelta(days=2):
        raise HTTPException(410, "Deze link is verlopen.")
    if await planner.choose(session, day, minutes) is None:
        raise HTTPException(409, "Te laat: de aflevering van deze dag wordt al gemaakt.")
    client = getattr(request.app.state, "http_client", None)
    if client is not None:
        background.add_task(planner.notify, client, "Dagpodcast: lengte gekozen",
                            f"{ps.spoken_date(day).capitalize()} wordt het {planner.SPOKEN[minutes]}.", priority=2)
    return {"day": day.isoformat(), "minutes": minutes}


def audio_response(path, request: Request, filename: str):
    """De mp3, heel of het deel uit de Range-header. Podcastapps spoelen en hervatten
    met delen, en de FileResponse van deze Starlette-versie (0.38) kan dat niet."""
    size = path.stat().st_size
    headers = {"Cache-Control": "private, no-store", "Accept-Ranges": "bytes",
               "Content-Disposition": f'inline; filename="{filename}"'}
    match = re.fullmatch(r"bytes=(\d{0,15})-(\d{0,15})", request.headers.get("range", "").strip())
    start, end, status = 0, size - 1, 200
    if match and any(match.groups()):
        first, last = match.groups()
        if first:
            start, end = int(first), min(int(last) if last else size - 1, size - 1)
        else:                                   # de laatste zoveel bytes
            start = max(0, size - int(last))
        if start >= size or (not first and not int(last)):
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
        if first and last and int(last) < start:        # ongeldig bereik: negeren, zoals de standaard zegt
            start, end = 0, size - 1
        else:
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(end - start + 1)
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers, media_type="audio/mpeg")

    def chunks():
        left = end - start + 1
        with path.open("rb") as file:
            file.seek(start)
            while left > 0 and (data := file.read(min(256 * 1024, left))):
                left -= len(data)
                yield data

    return StreamingResponse(chunks(), status_code=status, headers=headers, media_type="audio/mpeg")


@router.api_route("/link/feed.xml", methods=["GET", "HEAD"])
async def feed_link(sig: str = "", session=Depends(get_async_session)):
    """De podcastfeed. Geen login: podcastapps kunnen niet inloggen, de handtekening is het bewijs."""
    if not planner.valid_feed(sig):
        raise HTTPException(403, "Deze link klopt niet.")
    rows = (await session.execute(sql("""
        SELECT id, day, title, script_meta, audio_seconds, finished_at FROM podcast_episodes
        WHERE status='ready' AND day <= :today ORDER BY day DESC
    """), {"today": planner.now().date()})).mappings().all()
    return Response(feed.build(rows, await pages.extras(session, rows)), media_type="application/rss+xml",
                    headers={"Cache-Control": "private, max-age=300", "X-Robots-Tag": "noindex"})


@router.api_route("/link/omslag.jpg", methods=["GET", "HEAD"])
async def cover():
    """Het logo bij de feed. Podcastapps halen het zonder login op."""
    return FileResponse(feed.COVER, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@router.api_route("/link/{day}/audio.mp3", methods=["GET", "HEAD"])
async def listen_link(day: date, request: Request, sig: str = "", session=Depends(get_async_session)):
    """De link uit de melding 'staat klaar' en uit de feed: de audio van die dag, zonder login."""
    if not planner.valid(day, "audio", sig):
        raise HTTPException(403, "Deze link klopt niet.")
    if day > planner.now().date():
        raise HTTPException(404, "Audio is nog niet beschikbaar.")
    job_id = (await session.execute(sql("SELECT id FROM podcast_episodes WHERE day=:day AND status='ready'"),
                                    {"day": day})).scalar()
    path = pd.audio_path(job_id) if job_id else None
    if not path or not path.is_file():
        raise HTTPException(404, "Audio is nog niet beschikbaar.")
    return audio_response(path, request, f"stroom-dagpodcast-{day.isoformat()}.mp3")


@router.get("/{job_id}")
async def detail(job_id: UUID, session=Depends(get_async_session)):
    row = (await session.execute(sql("SELECT * FROM podcast_episodes WHERE id=:id"), {"id": job_id})).mappings().first()
    if not row:
        raise HTTPException(404, "Aflevering niet gevonden.")
    return pd.public_job(row, with_script=True)


@router.get("/{job_id}/audio")
async def audio(job_id: UUID, session=Depends(get_async_session)):
    status = (await session.execute(sql("SELECT status FROM podcast_episodes WHERE id=:id"), {"id": job_id})).scalar()
    path = pd.audio_path(job_id)
    if status != "ready" or not path.is_file():
        raise HTTPException(404, "Audio is nog niet beschikbaar.")
    return FileResponse(path, media_type="audio/mpeg", filename=f"stroom-dagpodcast-{job_id}.mp3",
                        content_disposition_type="inline", headers={"Cache-Control": "private, no-store"})


@router.post("/{job_id}/retry", status_code=202)
async def retry(job_id: UUID, session=Depends(get_async_session)):
    """Een mislukte opname opnieuw in de rij; stukken die al af waren, komen uit de cache."""
    if not pd.enabled():
        raise HTTPException(503, DISABLED)
    row = (await session.execute(sql(f"""
        UPDATE podcast_episodes SET status='queued', message=NULL, queued_at=now(), finished_at=NULL
        WHERE id=:id AND status='failed' AND script IS NOT NULL RETURNING {pd.COLUMNS}
    """), {"id": job_id})).mappings().first()
    if not row:
        raise HTTPException(409, "Alleen een mislukte opname kan opnieuw.")
    await session.commit()
    return pd.public_job(row)


@router.post("/{job_id}/record", status_code=202)
async def record(job_id: UUID, session=Depends(get_async_session)):
    """Een geschreven script dat op akkoord wachtte, naar de opname."""
    if not pd.enabled():
        raise HTTPException(503, DISABLED)
    row = (await session.execute(sql(f"""
        UPDATE podcast_episodes SET status='queued', message=NULL, queued_at=now()
        WHERE id=:id AND status='scripted' RETURNING {pd.COLUMNS}
    """), {"id": job_id})).mappings().first()
    if not row:
        raise HTTPException(409, "Alleen een geschreven script dat op akkoord wacht, kan naar de opname.")
    await session.commit()
    return pd.public_job(row)


@router.delete("/{job_id}", status_code=204)
async def remove(job_id: UUID, session=Depends(get_async_session)):
    # Geen slot nodig: de worker claimt alleen voorwaardelijk, en een aflevering
    # die wordt opgenomen, wordt hier nooit verwijderd.
    deleted = (await session.execute(sql(
        "DELETE FROM podcast_episodes WHERE id=:id AND status<>'rendering' RETURNING id"
    ), {"id": job_id})).first()
    if not deleted:
        exists = (await session.execute(sql("SELECT 1 FROM podcast_episodes WHERE id=:id"), {"id": job_id})).first()
        if exists:
            raise HTTPException(409, "Deze aflevering wordt nu opgenomen.")
        raise HTTPException(404, "Aflevering niet gevonden.")
    await session.commit()
    pd.audio_path(job_id).unlink(missing_ok=True)
    shutil.rmtree(pd.cache_dir(job_id), ignore_errors=True)
