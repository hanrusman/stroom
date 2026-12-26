import base64
import json
import os
from datetime import date, timedelta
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
from services import podcast_script as ps
from tests.test_podcast_script import FakeLLM, outline_json

pytestmark = pytest.mark.db
SCHEMA = "podcast_script_test"
DAY = date.today()
TABLES = """
CREATE TABLE sources(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), name text, kind text DEFAULT 'rss', active boolean DEFAULT true, weight int DEFAULT 5);
CREATE TABLE topics(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), name text);
CREATE TABLE items(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), source_id uuid, title text, format text,
    quality_score smallint, summary text, description text, transcript text, published_at timestamptz, status text DEFAULT 'new');
CREATE TABLE reading_queue(user_id uuid, item_id uuid);
CREATE TABLE item_topics(item_id uuid, topic_id uuid);
CREATE TABLE topic_digests(topic_id uuid, window_hours int, item_count int, markdown text, generated_at timestamptz);
CREATE TABLE app_settings(key text PRIMARY KEY, value jsonb, updated_at timestamptz);
"""


@pytest.fixture
async def db(monkeypatch, tmp_path):
    url = os.environ.get("STROOM_TEST_DB_URL")
    if not url:
        pytest.skip("STROOM_TEST_DB_URL not set")
    conn = await asyncpg.connect(urlunsplit(urlsplit(url)._replace(scheme="postgresql")))
    await conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; CREATE SCHEMA {SCHEMA}; SET search_path TO {SCHEMA};")
    await conn.execute(TABLES)
    for migration in ("033-podcast-episodes.sql", "034-podcast-script.sql"):
        await conn.execute((Path(__file__).resolve().parents[2] / "schema/migrations" / migration).read_text())
    await conn.close()
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": SCHEMA}})
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setenv("PODCAST_DAILY_MEDIA_DIR", str(tmp_path))
    monkeypatch.setenv("PODCAST_DAILY_ENABLED", "1")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    for name in ("PODCAST_GEMINI_API_KEY", "PODCAST_DAILY_MAX_REQUESTS", "PODCAST_DAILY_MODEL", "PODCAST_DAILY_HOSTS",
                 "PODCAST_DAILY_HOURS", "PODCAST_DAILY_STYLES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PODCAST_DAILY_VOICES", "Leda,Puck")
    monkeypatch.setattr(pd, "_paused_until", 0.0)
    yield maker
    await engine.dispose()


async def seed(db, count=12, summary_words=80, **overrides):
    """Items van een uur geleden met een samenvatting; het eerste heeft de hoogste score."""
    async with db() as session:
        source = (await session.execute(sql("INSERT INTO sources(name) VALUES ('Wired') RETURNING id"))).scalar()
        topic = (await session.execute(sql("INSERT INTO topics(name) VALUES ('AI') RETURNING id"))).scalar()
        for index in range(count):
            values = {"source": source, "title": f"Stuk {index + 1}", "score": 10 - index % 6,
                      "summary": " ".join(["samenvatting"] * summary_words), "hours": 1 + index, **overrides}
            item = (await session.execute(sql("""
                INSERT INTO items(source_id, title, format, quality_score, summary, description, published_at)
                VALUES (:source, :title, 'article', :score, :summary, '<p>korte <b>beschrijving</b></p>',
                        now() - make_interval(hours => :hours)) RETURNING id
            """), values)).scalar()
            await session.execute(sql("INSERT INTO item_topics VALUES (:item, :topic)"), {"item": item, "topic": topic})
        await session.execute(sql("""
            INSERT INTO topic_digests VALUES (:topic, 24, 5, 'Vandaag viel [dit](https://example.org) op.', now())
        """), {"topic": topic})
        await session.commit()
    return source, topic


async def row(db, day=DAY):
    async with db() as session:
        return dict((await session.execute(sql("SELECT * FROM podcast_episodes WHERE day=:day"), {"day": day})).mappings().one())


async def request(db, **body):
    async with db() as session:
        return await routes.write(DAY, routes.ScriptRequest(**body), session)


def gemini(request):
    content = json.loads(request.content)["input"][0]["content"]
    seconds = max(1, round(sum(len(part["text"].split()) for part in content) / 3))
    data = base64.b64encode(b"\x01\x00" * (pd.SAMPLE_RATE * seconds)).decode()
    return httpx.Response(200, json={"steps": [{"type": "model_output", "content": [{"type": "audio", "data": data}]}]})


async def test_gather_takes_everything_recent_and_remembers_earlier_episodes(db):
    source, topic = await seed(db, count=4)
    async with db() as session:
        other = (await session.execute(sql("INSERT INTO sources(name, active) VALUES ('Uit', false) RETURNING id"))).scalar()
        for title, src, hours, status, summary in (
                ("Van eergisteren", source, 40, "new", "woord " * 80), ("Te oud", source, 80, "new", "woord " * 80),
                ("Archief", source, 2, "archived", "woord " * 80), ("Inactief", other, 2, "new", "woord " * 80),
                ("Dun", source, 2, "new", "te kort"), ("Best of 2026", source, 3, "new", "woord " * 80)):
            await session.execute(sql("""
                INSERT INTO items(source_id, title, format, quality_score, summary, published_at, status)
                VALUES (:src, :title, 'article', NULL, :summary, now() - make_interval(hours => :hours), :status)
            """), {"src": src, "title": title, "hours": hours, "status": status, "summary": summary})
        await session.execute(sql("UPDATE items SET transcript=:t, quality_score=NULL WHERE title='Stuk 2'"), {"t": "transcript " * 900})
        for day, meta in ((DAY - timedelta(days=1), {"topics": [{"title": "De Match Act", "sources": ["FD Dagkoers", "Tweakers"]}]}),
                          (DAY, {"topics": [{"title": "Van vandaag zelf", "sources": []}]}),
                          (DAY - timedelta(days=20), {"topics": [{"title": "Te lang geleden", "sources": []}]})):
            await session.execute(sql("""
                INSERT INTO podcast_episodes(id, day, minutes, status, script, model, script_meta)
                VALUES (gen_random_uuid(), :day, 15, 'ready', 'Mirjam: Hallo.', 'm', CAST(:meta AS jsonb))
            """), {"day": day, "meta": json.dumps(meta)})
        await session.commit()
        found = await ps.gather(session, day=DAY)
    # Nieuwste eerst, zonder score: elk stuk met inhoud telt mee. Het stuk van eergisteren staat achteraan.
    assert [(i.title, i.fresh) for i in found.items] == [
        ("Stuk 1", True), ("Stuk 2", True), ("Best of 2026", True), ("Stuk 3", True), ("Stuk 4", True), ("Van eergisteren", False)]
    assert [i.title for i in found.fresh] == ["Stuk 1", "Stuk 2", "Stuk 3", "Stuk 4"]
    assert found.items[0].topics == ["AI"] and found.items[0].source == "Wired"
    assert [i.depth for i in found.fresh] == ["summary", "transcript", "summary", "summary"]
    assert found.digests == {"AI": "Vandaag viel dit op."}
    yesterday = DAY - timedelta(days=1)
    assert found.earlier == [f"{ps.spoken_date(yesterday)}: De Match Act (FD Dagkoers, Tweakers)"]
    assert ps.stats(found)["capacity_words"] == 3 * 400 + 900 and ps.stats(found)["older"] == 1


async def test_a_day_goes_from_plan_to_script_to_recording(db):
    await seed(db)
    async with db() as session:
        planned = await routes.plan(DAY, routes.PlanRequest(minutes=15), session)
        assert (planned["status"], planned["minutes"], planned["day"]) == ("planned", 15, DAY.isoformat())
        await session.execute(sql("INSERT INTO app_settings VALUES ('model_defaults', '{\"podcast_script\": \"cloud-muse-spark\"}', now())"))
        await session.commit()
    llm = FakeLLM(outline_json([([1, 2], 4), ([3], 3), ([4, 5], 2)], tip={"item": 6, "why": "Mooi getal."}))
    assert await ps.run_next(db, llm) is False                       # een plan alleen start nog niets
    assert (await request(db))["status"] == "scripting"
    with pytest.raises(HTTPException) as error:
        await request(db)
    assert error.value.status_code == 409
    assert await ps.run_next(db, llm) is True
    done = await row(db)
    assert (done["status"], done["script_model"], done["title"]) == ("queued", "cloud-muse-spark", "Bril, visum en geheugen")
    assert all(model == "cloud-muse-spark" for model, _ in llm.calls)
    assert done["voices"] == {"Mirjam": "Leda", "Ruben": "Puck"} and done["model"] == "gemini-3.8-flash-tts"
    turns = pd.parse_script(done["script"])
    assert done["words"] == pd.word_count(turns) and done["chunks_total"] == len(pd.chunk(turns)) >= 5
    assert 2550 * 0.8 < done["words"] <= 2550 and done["message"] is None
    meta = done["script_meta"]
    assert meta["plan"]["target_words"] == 2550 and meta["material"]["items"] == 12
    assert [b["kind"] for b in meta["blocks"]] == ["story", "story", "story", "tip"] and len(meta["topics"]) == 3
    assert done["script"].splitlines()[-1].endswith("Tot morgen.")
    async with db() as session:
        detail = await routes.detail(UUID(str(done["id"])), session)
        assert detail["script_meta"]["words"] == done["words"] and detail["script"] == done["script"]
        assert "script_meta" not in (await routes.overview(session))["episodes"][0]
    # De opnameworker pakt het script op zoals elk ander.
    async with httpx.AsyncClient(transport=httpx.MockTransport(gemini)) as client:
        assert await pd.run_next(db, client) is True
    recorded = await row(db)
    assert (recorded["status"], recorded["chunks_done"]) == ("ready", recorded["chunks_total"])
    assert pd.audio_path(recorded["id"]).is_file()
    # Het gemeten tempo van deze opname stuurt het volgende script.
    async with db() as session:
        assert round(await ps.measured_wpm(session)) in range(175, 185)
        assert await ps.default_model(session) == "cloud-muse-spark"
    # Opnieuw schrijven vervangt script en opname.
    assert (await request(db, minutes=30, model="cloud-kimi"))["status"] == "scripting"
    assert await ps.run_next(db, FakeLLM(outline_json([([1], 3), ([2], 3), ([3], 3)], theme=[1, 4, 5]))) is True
    again = await row(db)
    assert (again["status"], again["minutes"], again["script_model"], again["chunks_done"]) == ("queued", 30, "cloud-kimi", 0)
    assert again["id"] == recorded["id"] and not pd.audio_path(recorded["id"]).exists()
    # Alle stukken komen hier van één bron, dus een verdieping over bronnen heen is er niet.
    assert [b["kind"] for b in again["script_meta"]["blocks"]] == ["story", "story", "story"]


async def test_script_waits_for_approval_when_auto_record_is_off(db):
    await seed(db)
    assert (await request(db, minutes=15, auto_record=False))["auto_record"] is False
    assert await ps.run_next(db, FakeLLM(outline_json([([1, 2], 3), ([3], 3), ([4], 3)]))) is True
    waiting = await row(db)
    assert waiting["status"] == "scripted" and waiting["script"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(gemini)) as client:
        assert await pd.run_next(db, client) is False             # niets opnemen zonder akkoord
    async with db() as session:
        assert (await routes.record(waiting["id"], session))["status"] == "queued"
    async with db() as session:
        with pytest.raises(HTTPException) as error:
            await routes.record(waiting["id"], session)
        assert error.value.status_code == 409


async def test_thin_days_give_a_shorter_episode_or_none(db):
    await seed(db, count=5)                                        # 5 x 400 = 2.000 woorden draagkracht
    async with db() as session:
        overview = await routes.material(session)
    assert (overview["items"], overview["capacity_words"], overview["hours"]) == (5, 2000, 24)
    assert overview["lengths"]["15"]["shortened"] and overview["lengths"]["60"]["target_words"] == 2000
    assert overview["lengths"]["60"]["form"] == 15            # te weinig voor een verdieping: alleen het nieuwsblok
    await request(db, minutes=60)
    assert await ps.run_next(db, FakeLLM(outline_json([([1, 2], 3), ([3, 4], 3)], theme=[1, 2, 3]))) is True
    short = await row(db)
    assert short["status"] == "queued" and short["message"].startswith("Te weinig materiaal voor 60 minuten")
    assert [b["kind"] for b in short["script_meta"]["blocks"]] == ["story", "story"] and short["words"] < 2600


async def test_no_material_or_no_usable_text_fails_with_a_message(db):
    await request(db, minutes=15)
    assert await ps.run_next(db, FakeLLM("{}")) is True
    empty = await row(db)
    assert (empty["status"], empty["script"]) == ("failed", None) and "weinig materiaal" in empty["message"]
    await seed(db)
    await request(db)
    assert await ps.run_next(db, FakeLLM(outline_json([([1], 3), ([2], 3)]), block=lambda m: "Dat kan ik niet.")) is True
    refused = await row(db)
    assert refused["status"] == "failed" and "geen bruikbare tekst" in refused["message"]
    async with db() as session:
        overview = await routes.material(session)
        assert "error" not in overview["lengths"]["15"]


async def test_plan_can_change_and_disappear(db):
    async with db() as session:
        assert (await routes.plan(DAY, routes.PlanRequest(minutes=30), session))["minutes"] == 30
        changed = await routes.plan(DAY, routes.PlanRequest(minutes=60, auto_record=False), session)
        assert (changed["minutes"], changed["auto_record"], changed["status"]) == (60, False, "planned")
        assert (await routes.plan(DAY, routes.PlanRequest(), session)) == {"day": DAY.isoformat(), "minutes": None, "status": None}
        assert (await routes.overview(session))["episodes"] == []
        with pytest.raises(HTTPException) as error:
            await routes.write(DAY, None, session)
        assert error.value.status_code == 422
    await request(db, minutes=15)
    async with db() as session:
        with pytest.raises(HTTPException) as error:
            await routes.plan(DAY, routes.PlanRequest(), session)
        assert error.value.status_code == 409
        with pytest.raises(HTTPException) as error:
            await routes.write(DAY + timedelta(days=1), routes.ScriptRequest(minutes=15, model="cloud-qwen-coder"), session)
        assert error.value.status_code == 400


async def test_a_replaced_request_discards_the_older_result(db):
    await seed(db)
    await request(db, minutes=15)

    class Requeue(FakeLLM):
        async def call_llm(self, *args, **kwargs):
            if not self.calls:                                    # tijdens het schrijven wordt de dag verwijderd
                async with db() as session:
                    await session.execute(sql("DELETE FROM podcast_episodes"))
                    await session.commit()
            return await super().call_llm(*args, **kwargs)

    assert await ps.run_next(db, Requeue(outline_json([([1, 2], 3), ([3], 3), ([4], 3)]))) is True
    async with db() as session:
        assert (await session.execute(sql("SELECT count(*) FROM podcast_episodes"))).scalar() == 0


async def test_the_listener_list_is_stored_and_filters_the_material(db):
    await seed(db, count=3)
    async with db() as session:
        assert await routes.listener(session) == {"always": [], "often": [], "seldom": [], "unmatched": []}
        heard = (await session.execute(sql("INSERT INTO sources(name, kind) VALUES ('Ochtendnieuws', 'podcast') RETURNING id"))).scalar()
        await session.execute(sql("""INSERT INTO items(source_id, title, format, summary, published_at)
            VALUES (:s, 'Van vanochtend', 'podcast', :t, now())"""), {"s": heard, "t": "woord " * 80})
        await session.commit()
        saved = await routes.set_listener(routes.ListenerRequest(always=[" Ochtendnieuws|podcast "], often=["Bestaat niet"]), session)
        assert saved == {"always": ["Ochtendnieuws|podcast"], "often": ["Bestaat niet"], "seldom": [], "unmatched": ["Bestaat niet"]}
        assert await routes.listener(session) == saved
        found = await ps.gather(session)
    assert [i.title for i in found.fresh] == ["Stuk 1", "Stuk 2", "Stuk 3"] and ps.stats(found)["heard"] == 1
    assert found.unmatched == ["Bestaat niet"]


async def test_a_query_error_fails_the_day_instead_of_retrying_forever(db):
    await seed(db)
    await request(db, minutes=15)
    async with db() as session:
        await session.execute(sql("DROP TABLE topic_digests"))
        await session.commit()
    assert await ps.run_next(db, FakeLLM("{}")) is True
    failed = await row(db)
    assert failed["status"] == "failed" and "serverlogs" in failed["message"]


async def test_the_editor_setting_switches_the_editor_and_feeds_it_scores(db):
    from services import podcast_editor as pe

    source, _ = await seed(db, count=6)
    async with db() as session:
        assert (await routes.editor(session))["active"] is False
        assert (await ps.gather(session)).editor is None
        saved = await routes.set_editor(routes.EditorRequest(profile="Houdt van kaas.", news=["Wired|rss"]), session)
        assert saved["active"] is True
        await session.execute(sql("INSERT INTO reading_queue SELECT gen_random_uuid(), id FROM items WHERE title='Stuk 3'"))
        used = (await session.execute(sql("SELECT id::text FROM items WHERE title='Stuk 1'"))).scalar()
        meta = {"topics": [], "blocks": [{"kind": "story", "item_ids": [used], "sources": []},
                                         {"kind": "story", "sources": ["Wired: Stuk 2"]}, {"kind": "tip", "sources": ["Wired: Stuk 4"]}]}
        await session.execute(sql("""INSERT INTO podcast_episodes(id, day, minutes, status, script, model, script_meta)
            VALUES (gen_random_uuid(), :day, 15, 'ready', 'Mirjam: Hallo.', 'm', CAST(:meta AS jsonb))"""),
                              {"day": DAY - timedelta(days=1), "meta": json.dumps(meta)})
        await session.commit()
        found = await ps.gather(session, day=DAY)
        averages = await ps.averages(session)
    assert averages == ({str(source): 7.5}, {"article": 7.5})
    assert [i.title for i in found.fresh] == ["Stuk 3", "Stuk 4", "Stuk 5", "Stuk 6"] and ps.stats(found)["used"] == 2
    # Score 8, min een half punt omdat artikelen hier gemiddeld 7,5 krijgen, plus 2 omdat hij bewaard is.
    assert [i.priority for i in found.fresh] == [9.5, 6.5, 5.5, 4.5] and all(i.news for i in found.fresh)
    async with db() as session:
        await routes.set_editor(routes.EditorRequest(enabled=False, profile="Houdt van kaas."), session)
        assert (await ps.gather(session)).editor is None and (await pe.load(session)).profile == "Houdt van kaas."
