import shutil
from datetime import date
from typing import Dict, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text as sql

from core.db import get_async_session
from services import podcast_daily as pd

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


@router.get("")
async def overview(session=Depends(get_async_session)):
    rows = (await session.execute(sql(
        f"SELECT {pd.COLUMNS} FROM podcast_episodes ORDER BY created_at DESC LIMIT 30"))).mappings()
    return {"configured": pd.enabled(), "model": pd.model_name(), **await pd.usage(session),
            "episodes": [pd.public_job(row) for row in rows]}


@router.post("", status_code=202)
async def render(body: RenderRequest, session=Depends(get_async_session)):
    if not pd.enabled():
        raise HTTPException(503, "De dagpodcast staat uit: zet PODCAST_DAILY_ENABLED en de Gemini-sleutel.")
    return await pd.enqueue(session, body.script, day=body.day, minutes=body.minutes,
                            title=body.title, voices=body.voices)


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
        raise HTTPException(503, "De dagpodcast staat uit: zet PODCAST_DAILY_ENABLED en de Gemini-sleutel.")
    row = (await session.execute(sql(f"""
        UPDATE podcast_episodes SET status='queued', message=NULL, queued_at=now(), finished_at=NULL
        WHERE id=:id AND status='failed' AND script IS NOT NULL RETURNING {pd.COLUMNS}
    """), {"id": job_id})).mappings().first()
    if not row:
        raise HTTPException(409, "Alleen een mislukte opname kan opnieuw.")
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
