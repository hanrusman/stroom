"""Voor jou tegen een wegwerp-Postgres; nooit de productiedatabase.
Draai met STROOM_TEST_DB_URL en pytest tests/test_for_you_db.py.
"""
import os
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel.ext.asyncio.session import AsyncSession

from routers import for_you as fy

pytestmark = pytest.mark.db

USER = {"id": str(uuid4())}


@pytest.fixture
async def engine():
    url = os.environ.get("STROOM_TEST_DB_URL")
    if not url:
        pytest.skip("STROOM_TEST_DB_URL must point to a disposable database")
    schema = "for_you_test_" + uuid4().hex
    eng = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    async with eng.begin() as conn:
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
        raw = await conn.get_raw_connection()
        await raw.driver_connection.execute("""
            CREATE TYPE item_status AS ENUM ('new','pinned','later','archived');
            CREATE TABLE sources (id uuid PRIMARY KEY, name text, image_url text,
                active boolean NOT NULL DEFAULT true);
            CREATE TABLE items (id uuid PRIMARY KEY, source_id uuid REFERENCES sources(id),
                title text DEFAULT 'Titel', description text, author text,
                thumbnail_url text, media_url text,
                published_at timestamptz DEFAULT now(), created_at timestamptz DEFAULT now(),
                format text DEFAULT 'article', status item_status DEFAULT 'new',
                processing_status text DEFAULT 'ready', quality_score int,
                scheduled_for timestamptz, summary text, transcript text);
        """)
    yield eng
    async with eng.begin() as conn:
        await conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    await eng.dispose()


async def _source(engine, name, active=True):
    sid = uuid4()
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO sources (id, name, active) VALUES (:i, :n, :a)"),
                           {"i": sid, "n": name, "a": active})
    return sid


async def _item(engine, source, score, title, age_days=0, **cols):
    iid = uuid4()
    extra = "".join(f", {k}" for k in cols)
    vals = "".join(f", :{k}" for k in cols)
    async with engine.begin() as conn:
        await conn.execute(text(
            f"INSERT INTO items (id, source_id, quality_score, title, published_at{extra}) "
            f"VALUES (:i, :s, :q, :t, now() - make_interval(days => :d){vals})"
        ), {"i": iid, "s": source, "q": score, "t": title, "d": age_days, **cols})
    return iid


async def _titles(engine, **kw):
    params = {"days": 7, "per_source": 3, "limit": 30} | kw
    async with AsyncSession(engine) as session:
        rows = await fy.for_you(session=session, user=USER, **params)
    return [r["title"] for r in rows]


async def test_orders_by_score_and_caps_per_source(engine):
    busy = await _source(engine, "Drukke feed")
    quiet = await _source(engine, "Stille feed")
    for n, score in enumerate([9, 9, 8, 8, 7]):
        await _item(engine, busy, score, f"druk-{n}-{score}", age_days=n)
    await _item(engine, quiet, 6, "stil-6")

    assert await _titles(engine, per_source=2) == ["druk-0-9", "druk-1-9", "stil-6"]
    assert await _titles(engine, per_source=3, limit=2) == ["druk-0-9", "druk-1-9"]


async def test_leaves_out_unscored_archived_old_and_inactive(engine):
    src = await _source(engine, "Bron")
    off = await _source(engine, "Uitgezet", active=False)
    await _item(engine, src, 8, "goed")
    await _item(engine, src, None, "geen score")
    await _item(engine, src, 10, "gelezen", status="archived")
    await _item(engine, src, 10, "te oud", age_days=10)
    await _item(engine, src, 10, "zonder format", format=None)
    await _item(engine, off, 10, "bron uit")

    assert await _titles(engine) == ["goed"]
    assert "te oud" in await _titles(engine, days=30)


async def test_shape_matches_huygens_item(engine):
    src = await _source(engine, "Bron")
    await _item(engine, src, 7, "met tekst", summary="kort", transcript="")
    async with AsyncSession(engine) as session:
        [row] = await fy.for_you(days=7, per_source=3, limit=30, session=session, user=USER)
    assert row["source_name"] == "Bron"
    assert row["has_summary"] is True and row["has_transcript"] is False
    assert row["quality_score"] == 7 and row["status"] == "new"
