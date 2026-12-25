import shutil
from datetime import date, timedelta
from typing import Dict, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text as sql

from core.db import get_async_session
from pipeline.digest_model_map import RetiredModelError, resolve_model
from services import podcast_daily as pd
from services import podcast_plan as planner
from services import podcast_script as ps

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


@router.get("/link/{day}/audio.mp3")
async def listen_link(day: date, sig: str = "", session=Depends(get_async_session)):
    """De link uit de melding 'staat klaar': de audio van die dag, zonder login."""
    if not planner.valid(day, "audio", sig):
        raise HTTPException(403, "Deze link klopt niet.")
    today = planner.now().date()
    if not today - timedelta(days=planner.LISTEN_DAYS) <= day <= today:
        raise HTTPException(410, "Deze link is verlopen.")
    job_id = (await session.execute(sql("SELECT id FROM podcast_episodes WHERE day=:day AND status='ready'"),
                                    {"day": day})).scalar()
    path = pd.audio_path(job_id) if job_id else None
    if not path or not path.is_file():
        raise HTTPException(404, "Audio is nog niet beschikbaar.")
    return FileResponse(path, media_type="audio/mpeg", filename=f"stroom-dagpodcast-{day.isoformat()}.mp3",
                        content_disposition_type="inline", headers={"Cache-Control": "private, no-store"})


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
