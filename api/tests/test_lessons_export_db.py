"""DB-tests voor GET /internal/lessons/export (keyset-export voor Hindsight)
tegen een echte Postgres: bladeren zonder dubbele of gemiste lessen (ook bij
exact veelvoud van limit), gesorteerde topic-slugs zonder verdubbeling van
rijen, alle ratings, een lege tabel, en FastAPI-validatie van queryparameters.

Draait alleen met STROOM_TEST_DB_URL, in schema `stroom_test`; zie
test_score_guards_db.py voor lokaal draaien met pgserver.
"""
import os
import sys
import uuid
from datetime import datetime, timezone

import asyncpg
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel.ext.asyncio.session import AsyncSession

sys.path.insert(0, "/app")

from routers import lessons as lessons_router  # noqa: E402
from routers.lessons import export_lessons  # noqa: E402
from tests.test_search_db import _asyncpg_dsn  # noqa: E402

pytestmark = pytest.mark.db

TEST_DB_URL = os.environ.get("STROOM_TEST_DB_URL", "")
SCHEMA = "stroom_test"
SOURCE = "00000000-0000-0000-0000-000000000001"
ITEM = "00000000-0000-0000-0000-0000000000a1"

_DDL = f"""
CREATE SCHEMA {SCHEMA};
CREATE TABLE sources (id uuid PRIMARY KEY, name text NOT NULL);
CREATE TABLE items (
    id uuid PRIMARY KEY,
    source_id uuid NOT NULL REFERENCES sources(id),
    title text NOT NULL,
    published_at timestamptz,
    media_url text
);
CREATE TABLE topics (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug text UNIQUE NOT NULL,
    name text NOT NULL
);
CREATE TABLE item_topics (
    item_id uuid NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    topic_id uuid NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    PRIMARY KEY (item_id, topic_id)
);
CREATE TABLE lessons (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    item_id uuid NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    idx int NOT NULL,
    title text NOT NULL,
    body text NOT NULL,
    rating smallint,
    rated_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    expansion text,
    UNIQUE (item_id, idx)
);
INSERT INTO sources VALUES ('{SOURCE}', 'De Bron');
INSERT INTO items (id, source_id, title, published_at, media_url)
VALUES ('{ITEM}', '{SOURCE}', 'Standaard item', '2026-06-01T12:00:00+00:00', 'https://example.org/a');
"""


@pytest.fixture
async def engine():
    if not TEST_DB_URL:
        pytest.skip("STROOM_TEST_DB_URL niet gezet")
    conn = await asyncpg.connect(_asyncpg_dsn(TEST_DB_URL),
                                 server_settings={"search_path": f"{SCHEMA}, public"})
    try:
        await conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        await conn.execute(_DDL)
    finally:
        await conn.close()
    eng = create_async_engine(
        TEST_DB_URL, connect_args={"server_settings": {"search_path": f"{SCHEMA}, public"}})
    yield eng
    await eng.dispose()


_idx = iter(range(1, 10**6))


async def _item(engine, title, *, published_at=None, media_url=None) -> str:
    item_id = str(uuid.uuid4())
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO items (id, source_id, title, published_at, media_url) "
            "VALUES (CAST(:i AS uuid), CAST(:s AS uuid), :t, :p, :u)"
        ), {"i": item_id, "s": SOURCE, "t": title, "p": published_at, "u": media_url})
    return item_id


async def _topic(engine, slug: str, name: str | None = None) -> str:
    topic_id = str(uuid.uuid4())
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO topics (id, slug, name) VALUES (CAST(:i AS uuid), :slug, :name)"
        ), {"i": topic_id, "slug": slug, "name": name or slug})
    return topic_id


async def _link_topic(engine, item_id: str, topic_id: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO item_topics (item_id, topic_id) "
            "VALUES (CAST(:item AS uuid), CAST(:topic AS uuid))"
        ), {"item": item_id, "topic": topic_id})


async def _lesson(engine, title, body="Tekst", *, item_id=ITEM, lesson_id=None,
                  expansion=None, rating=1) -> str:
    lid = lesson_id or str(uuid.uuid4())
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO lessons (id, item_id, idx, title, body, expansion, rating, rated_at) "
            "VALUES (CAST(:i AS uuid), CAST(:item AS uuid), :idx, :t, :b, :e, CAST(:r AS smallint), "
            "CASE WHEN CAST(:r AS smallint) IS NOT NULL THEN now() END)"
        ), {"i": lid, "item": item_id, "idx": next(_idx), "t": title, "b": body,
            "e": expansion, "r": rating})
    return lid


async def _export(engine, *, after=None, limit=500):
    async with AsyncSession(engine) as s:
        return await export_lessons(after=after, limit=limit, session=s)


async def test_bladeren_geeft_elke_les_eenmaal_en_sluit_netjes_af(engine):
    # 5 lessen met vaste oplopende UUID's: eerst niet-veelvoud (limit=2 → 2, 2, 1),
    # daarna exact veelvoud (limit=2 op 4 lessen → 2, 2 met next_after=None).
    ids = [f"00000000-0000-0000-0000-00000000000{i}" for i in range(1, 6)]
    for i, lid in enumerate(ids, start=1):
        await _lesson(engine, f"Les {i}", lesson_id=lid)

    gezien: list[str] = []
    after = None
    paginas = 0
    while True:
        page = await _export(engine, after=after, limit=2)
        paginas += 1
        gezien.extend(les.id for les in page.lessons)
        if page.next_after is None:
            break
        after = uuid.UUID(page.next_after)

    assert paginas == 3
    assert gezien == ids

    # Exact veelvoud: 4 lessen met limit=2 mag na pagina 2 meteen next_after=None geven.
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM lessons WHERE id = CAST(:i AS uuid)"), {"i": ids[-1]})

    p1 = await _export(engine, limit=2)
    assert [les.id for les in p1.lessons] == ids[:2]
    assert p1.next_after == ids[1]

    p2 = await _export(engine, after=uuid.UUID(p1.next_after), limit=2)
    assert [les.id for les in p2.lessons] == ids[2:4]
    assert p2.next_after is None


async def test_topics_gesorteerd_zonder_verdubbeling_en_leeg_zonder_topics(engine):
    t_tech = await _topic(engine, "tech", "Tech")
    t_ai = await _topic(engine, "ai", "AI")
    t_nl = await _topic(engine, "nl-news", "NL News")

    item_met = await _item(engine, "Met topics", media_url="https://example.org/met")
    await _link_topic(engine, item_met, t_tech)
    await _link_topic(engine, item_met, t_ai)
    await _link_topic(engine, item_met, t_nl)

    item_zonder = await _item(engine, "Zonder topics", published_at=None, media_url=None)

    lid_met = await _lesson(engine, "Les met topics", item_id=item_met, expansion="Verdieping")
    lid_zonder = await _lesson(engine, "Les zonder topics", item_id=item_zonder)

    page = await _export(engine)
    assert page.next_after is None
    assert len(page.lessons) == 2

    by_id = {les.id: les for les in page.lessons}
    assert by_id[lid_met].topics == ["ai", "nl-news", "tech"]
    assert by_id[lid_met].expansion == "Verdieping"
    assert by_id[lid_met].item_title == "Met topics"
    assert by_id[lid_met].source_name == "De Bron"
    assert by_id[lid_met].media_url == "https://example.org/met"
    assert by_id[lid_met].item_published_at is None
    assert datetime.fromisoformat(by_id[lid_met].created_at).tzinfo is not None

    assert by_id[lid_zonder].topics == []
    assert by_id[lid_zonder].media_url is None


async def test_alle_beoordelingen_en_velden_komen_mee(engine):
    pub = datetime(2026, 5, 10, 8, 30, tzinfo=timezone.utc)
    item = await _item(engine, "Gepubliceerd", published_at=pub)
    l_pos = await _lesson(engine, "Nuttig", item_id=item, rating=1)
    l_neg = await _lesson(engine, "Niet nuttig", item_id=item, rating=-1)
    l_none = await _lesson(engine, "Onbeoordeeld", item_id=item, rating=None)

    page = await _export(engine)
    by_id = {les.id: les for les in page.lessons}
    assert set(by_id) == {l_pos, l_neg, l_none}
    assert by_id[l_pos].rating == 1
    assert by_id[l_neg].rating == -1
    assert by_id[l_none].rating is None
    assert datetime.fromisoformat(by_id[l_pos].item_published_at) == pub


async def test_lege_tabel_geeft_lege_pagina(engine):
    page = await _export(engine)
    assert page.lessons == []
    assert page.next_after is None


async def test_http_uuid_en_limit_validatie(engine):
    lid1 = await _lesson(engine, "HTTP les 1", lesson_id="00000000-0000-0000-0000-000000000001")
    lid2 = await _lesson(engine, "HTTP les 2", lesson_id="00000000-0000-0000-0000-000000000002")
    app = FastAPI()
    app.include_router(lessons_router.router)

    async def sessions():
        async with AsyncSession(engine) as s:
            yield s

    app.dependency_overrides[lessons_router.get_async_session] = sessions
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/internal/lessons/export?after=geen-uuid")).status_code == 422
        assert (await client.get("/internal/lessons/export?limit=0")).status_code == 422
        assert (await client.get("/internal/lessons/export?limit=1001")).status_code == 422

        r1 = await client.get("/internal/lessons/export?limit=1")
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["next_after"] == lid1
        assert [les["id"] for les in b1["lessons"]] == [lid1]
        assert b1["lessons"][0]["item_published_at"] is not None

        r2 = await client.get(f"/internal/lessons/export?after={b1['next_after']}&limit=1")
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["next_after"] is None
        assert [les["id"] for les in b2["lessons"]] == [lid2]
