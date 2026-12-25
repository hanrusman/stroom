import base64
import json
import os
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import asyncpg
import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from routers import podcast_daily as routes
from services import podcast_daily as pd

pytestmark = pytest.mark.db
SCHEMA = "podcast_daily_test"
DAILY_LIMIT = httpx.Response(429, json={"error": {"message": "Quota exceeded: GenerateRequestsPerDayPerProjectPerModel"}})


@pytest.fixture
async def db(monkeypatch, tmp_path):
    url = os.environ.get("STROOM_TEST_DB_URL")
    if not url:
        pytest.skip("STROOM_TEST_DB_URL not set")
    conn = await asyncpg.connect(urlunsplit(urlsplit(url)._replace(scheme="postgresql")))
    await conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; CREATE SCHEMA {SCHEMA}; SET search_path TO {SCHEMA};")
    for migration in ("033-podcast-episodes.sql", "034-podcast-script.sql"):
        await conn.execute((Path(__file__).resolve().parents[2] / "schema/migrations" / migration).read_text())
    await conn.close()
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": SCHEMA}})
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setenv("PODCAST_DAILY_MEDIA_DIR", str(tmp_path))
    monkeypatch.setenv("PODCAST_DAILY_ENABLED", "1")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    for name in ("PODCAST_GEMINI_API_KEY", "PODCAST_DAILY_MAX_REQUESTS", "PODCAST_DAILY_MODEL", "PODCAST_DAILY_STYLES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PODCAST_DAILY_VOICES", "Leda,Puck")
    monkeypatch.setattr(pd, "RETRY_BASE_SECONDS", 0.0)
    monkeypatch.setattr(pd, "_paused_until", 0.0)
    yield maker
    await engine.dispose()


def script(turns=6, marker="woord"):
    """Beurten van 100 woorden: zes beurten zijn twee stukken (vier en twee)."""
    return "\n".join(f"{'Eva' if i % 2 == 0 else 'Daan'}: " + " ".join([marker] * 100) for i in range(turns))


def gemini(calls):
    """Antwoordt met stilte op 180 woorden per minuut, zodat de tempocontrole tevreden is."""
    def handler(request):
        calls.append(request)
        content = json.loads(request.content)["input"][0]["content"]
        seconds = round(sum(len(part["text"].split()) for part in content) / 3)
        data = base64.b64encode(b"\x01\x00" * (pd.SAMPLE_RATE * seconds)).decode()
        return httpx.Response(200, json={"steps": [{"type": "model_output", "content": [{"type": "audio", "data": data}]}],
                                         "usage": {"total_output_tokens": seconds * 25}})
    return handler


async def add(db, **kwargs):
    async with db() as session:
        return await pd.enqueue(session, kwargs.pop("text", script()), **kwargs)


async def run(db, handler):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await pd.run_next(db, client)


async def row(db, job_id):
    async with db() as session:
        return dict((await session.execute(sql("SELECT * FROM podcast_episodes WHERE id=CAST(:id AS uuid)"),
                                           {"id": job_id})).mappings().one())


async def test_episode_is_recorded_and_counted(db, tmp_path):
    job = await add(db, minutes=15, title="Proef")
    assert (job["status"], job["words"], job["chunks_total"], job["voices"]) == (
        "queued", 600, 2, {"Eva": "Leda", "Daan": "Puck"})
    calls = []
    assert await run(db, gemini(calls)) is True
    done = await row(db, job["id"])
    assert (done["status"], done["chunks_done"], done["requests"], done["message"]) == ("ready", 2, 2, None)
    assert len(calls) == 2
    assert done["audio_seconds"] == round(133 + 67 + pd.GAP_SECONDS, 1)
    assert float(done["cost_usd"]) == round(200 * 25 / 1e6 * 9, 4)
    audio = pd.audio_path(job["id"])
    assert audio.stat().st_size == done["audio_bytes"] and not pd.cache_dir(job["id"]).exists()
    async with db() as session:
        overview = await routes.overview(session)
        assert (overview["requests_today"], overview["configured"]) == (2, True)
        assert overview["episodes"][0]["audio_url"] == f"/api/podcast-daily/{job['id']}/audio"
        assert "script" not in overview["episodes"][0]
        assert (await routes.detail(UUID(job["id"]), session))["script"] == script()
        assert (await routes.audio(UUID(job["id"]), session)).path == audio
    assert await run(db, gemini(calls)) is False and len(calls) == 2


async def test_own_daily_maximum_pauses_and_resumes_from_cache(db, monkeypatch):
    monkeypatch.setenv("PODCAST_DAILY_MAX_REQUESTS", "1")
    job = await add(db)
    calls = []
    assert await run(db, gemini(calls)) is False
    paused = await row(db, job["id"])
    assert (paused["status"], paused["chunks_done"], paused["requests"]) == ("queued", 1, 1)
    assert "dagmaximum van 1" in paused["message"] and len(calls) == 1
    # Tijdens de pauze wordt er niets geprobeerd.
    assert await run(db, gemini(calls)) is False and len(calls) == 1
    monkeypatch.setenv("PODCAST_DAILY_MAX_REQUESTS", "40")
    monkeypatch.setattr(pd, "_paused_until", 0.0)
    assert await run(db, gemini(calls)) is True
    done = await row(db, job["id"])
    # Het eerste stuk kwam uit de cache: in totaal twee verzoeken, niet drie.
    assert (done["status"], done["chunks_done"], done["requests"], len(calls)) == ("ready", 2, 2, 2)


async def test_google_daily_limit_keeps_the_episode_queued(db):
    job = await add(db)
    assert await run(db, lambda request: DAILY_LIMIT) is False
    waiting = await row(db, job["id"])
    assert waiting["status"] == "queued" and "daglimiet van Gemini" in waiting["message"]
    assert not pd.audio_path(job["id"]).exists()


async def test_refusal_fails_and_retry_requeues(db):
    job = await add(db)
    refused = httpx.Response(400, json={"error": {"message": "Unknown voice"}})
    assert await run(db, lambda request: refused) is True
    failed = await row(db, job["id"])
    assert failed["status"] == "failed" and "Unknown voice" in failed["message"]
    async with db() as session:
        assert (await routes.retry(UUID(job["id"]), session))["status"] == "queued"
    async with db() as session:
        with pytest.raises(HTTPException) as error:
            await routes.retry(UUID(job["id"]), session)
        assert error.value.status_code == 409
    assert await run(db, gemini([])) is True
    assert (await row(db, job["id"]))["status"] == "ready"


async def test_interrupted_recording_resumes(db):
    job = await add(db)
    async with db() as session:
        await session.execute(sql("UPDATE podcast_episodes SET status='rendering'"))
        await session.commit()
    assert await run(db, gemini([])) is True
    assert (await row(db, job["id"]))["status"] == "ready"


async def test_a_day_has_one_episode_and_can_be_replaced(db):
    day = date(2026, 12, 24)
    first = await add(db, day=day, minutes=30)
    assert await run(db, gemini([])) is True
    assert pd.audio_path(first["id"]).exists()
    second = await add(db, day=day, text=script(marker="anders"))
    assert (second["id"], second["status"], second["minutes"], second["audio_url"]) == (first["id"], "queued", 30, None)
    assert not pd.audio_path(first["id"]).exists()
    async with db() as session:
        await session.execute(sql("UPDATE podcast_episodes SET status='rendering'"))
        await session.commit()
    with pytest.raises(HTTPException) as error:
        await add(db, day=day)
    assert error.value.status_code == 409
    async with db() as session:
        with pytest.raises(HTTPException) as error:
            await routes.remove(UUID(first["id"]), session)
        assert error.value.status_code == 409


async def test_queue_is_bounded_and_rejects_bad_scripts(db):
    for index in range(pd.MAX_WAITING):
        await add(db, text=script(marker=f"w{index}"))
    with pytest.raises(HTTPException) as error:
        await add(db)
    assert error.value.status_code == 429
    with pytest.raises(HTTPException) as error:
        await add(db, text="geen sprekers")
    assert error.value.status_code == 422
    async with db() as session:
        jobs = (await routes.overview(session))["episodes"]
        await routes.remove(UUID(jobs[0]["id"]), session)
    await add(db)
