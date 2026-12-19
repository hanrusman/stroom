"""DB-tests voor onderwerp-lenzen (services/topic_lenses + migratie 032) tegen
een echte Postgres met pgvector. De embed-sidecar is gemockt met de vaste
vectoren uit test_search_db: 'fiets' en 'wielrennen' liggen op dezelfde as.

Draait alleen met STROOM_TEST_DB_URL, in schema `stroom_test`.
"""
import uuid
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel.ext.asyncio.session import AsyncSession

from routers import admin_topics
from services import search_index as si
from services import topic_lenses as tl
from tests.test_search_db import TEST_DB_URL, _asyncpg_dsn, _fake_vector, _statements

pytestmark = pytest.mark.db

SCHEMA = "stroom_test"
MIGRATIONS = Path(__file__).resolve().parents[2] / "schema" / "migrations"
USER = {"id": str(uuid.uuid4())}
REQUEST = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(http_client=None)))
SOURCE = "00000000-0000-0000-0000-000000000001"

_DDL = f"""
CREATE EXTENSION IF NOT EXISTS vector SCHEMA public;
CREATE SCHEMA {SCHEMA};
CREATE TYPE item_format AS ENUM ('article','podcast','video');
CREATE TYPE item_status AS ENUM ('new','pinned','later','archived');
CREATE TABLE sources (id uuid PRIMARY KEY, name text NOT NULL);
CREATE TABLE items (
    id uuid PRIMARY KEY,
    source_id uuid NOT NULL REFERENCES sources(id),
    title text NOT NULL,
    description text,
    summary text,
    summary_generated_at timestamptz,
    transcript text,
    format item_format,
    status item_status NOT NULL DEFAULT 'new',
    published_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    search_tsv tsvector GENERATED ALWAYS AS (
        to_tsvector('simple', coalesce(title, '') || ' ' || coalesce(summary, ''))) STORED
);
CREATE TABLE topics (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug text UNIQUE NOT NULL,
    name text NOT NULL,
    sort_order int NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE source_topics (
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    topic_id uuid NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    PRIMARY KEY (source_id, topic_id)
);
CREATE TABLE item_topics (
    item_id uuid NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    topic_id uuid NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    PRIMARY KEY (item_id, topic_id)
);
CREATE TABLE topic_digests (topic_id uuid REFERENCES topics(id) ON DELETE CASCADE);
INSERT INTO sources (id, name) VALUES ('{SOURCE}', 'Bron');
"""


@pytest.fixture
async def engine(monkeypatch):
    if not TEST_DB_URL:
        pytest.skip("STROOM_TEST_DB_URL niet gezet")
    conn = await asyncpg.connect(_asyncpg_dsn(TEST_DB_URL),
                                 server_settings={"search_path": f"{SCHEMA}, public"})
    try:
        await conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        await conn.execute(_DDL)
        for name in ("024-search-stemming-embeddings.sql", "032-topic-lenses.sql",
                     "032-topic-lenses.sql"):  # 032 is herhaalbaar
            for stmt in _statements((MIGRATIONS / name).read_text()):
                await conn.execute(stmt)
    finally:
        await conn.close()
    eng = create_async_engine(
        TEST_DB_URL, connect_args={"server_settings": {"search_path": f"{SCHEMA}, public"}})

    async def fake_embed(client, texts, prefix, timeout):
        return [_fake_vector(t) for t in texts]
    monkeypatch.setattr(si, "embed", fake_embed)
    monkeypatch.setattr(si, "EMBED_SERVICE_URL", "http://fake-embed")
    yield eng
    await eng.dispose()


async def _item(engine, title, days_ago=0, status="new") -> str:
    iid = str(uuid.uuid4())
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO items (id, source_id, title, format, status, published_at) "
            "VALUES (CAST(:i AS uuid), CAST(:s AS uuid), :t, 'article', CAST(:st AS item_status), "
            "now() - make_interval(days => :d))"
        ), {"i": iid, "s": SOURCE, "t": title, "st": status, "d": days_ago})
    return iid


async def _embed_all(engine) -> None:
    while await si.embed_batch(lambda: AsyncSession(engine), None):
        pass


async def _links(engine, slug) -> dict[str, str]:
    async with engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT i.title, it.origin FROM item_topics it "
            "JOIN items i ON i.id = it.item_id JOIN topics t ON t.id = it.topic_id "
            "WHERE t.slug = :s"), {"s": slug})).all()
    return dict(rows)


async def _create(engine, name, lens=None):
    async with AsyncSession(engine) as session:
        return await admin_topics.create_topic(
            admin_topics.TopicCreate(name=name, lens_query=lens), REQUEST,
            session=session, user=USER)


async def _update(engine, slug, **kw):
    async with AsyncSession(engine) as session:
        return await admin_topics.update_topic(
            slug, admin_topics.TopicUpdate(**kw), REQUEST, session=session, user=USER)


async def test_lens_vindt_op_woord_en_op_betekenis_binnen_het_venster(engine):
    await _item(engine, "Fiets van het jaar")
    await _item(engine, "Wielrennen in de bergen")       # alleen semantisch
    await _item(engine, "Gelezen fietsverhaal", status="archived")
    await _item(engine, "Oude fiets", days_ago=200)       # buiten het venster
    await _item(engine, "Koken met seizoensgroente")
    await _embed_all(engine)

    topic = await _create(engine, "Fietsen & zo", lens="fiets")

    assert topic.slug == "fietsen-zo"
    assert topic.lens_match_count == 3
    assert await _links(engine, "fietsen-zo") == {
        "Fiets van het jaar": "lens", "Wielrennen in de bergen": "lens",
        "Gelezen fietsverhaal": "lens"}


async def test_nieuwe_lens_vervangt_lens_rijen_maar_niet_bron_of_hand(engine):
    await _item(engine, "Fiets van het jaar")
    koken = await _item(engine, "Koken met seizoensgroente")
    kabinet = await _item(engine, "Het kabinet valt")
    await _embed_all(engine)
    await _create(engine, "Hobby", lens="fiets")
    async with engine.begin() as conn:
        tid = (await conn.execute(text("SELECT id FROM topics WHERE slug = 'hobby'"))).scalar()
        await conn.execute(text(
            "INSERT INTO item_topics (item_id, topic_id, origin) VALUES "
            "(CAST(:k AS uuid), :t, 'source'), (CAST(:p AS uuid), :t, 'manual')"
        ), {"k": koken, "p": kabinet, "t": tid})

    topic = await _update(engine, "hobby", lens_query="koken")

    assert topic.lens_match_count == 1
    links = await _links(engine, "hobby")
    # De fiets-treffer is weg; bron en hand blijven met hun eigen herkomst.
    assert links == {"Koken met seizoensgroente": "source", "Het kabinet valt": "manual"}

    # Lens leeg = lens weg, de rest blijft.
    topic = await _update(engine, "hobby", lens_query="  ")
    assert topic.lens_query is None and topic.lens_match_count is None
    assert await _links(engine, "hobby") == links


async def test_met_de_hand_weggehaald_komt_niet_terug(engine):
    weg = await _item(engine, "Fiets die je niet wilt")
    await _item(engine, "Fiets die je wel wilt")
    await _embed_all(engine)
    await _create(engine, "Fietsen", lens="fiets")
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO item_topic_exclusions (item_id, topic_id) "
            "SELECT CAST(:i AS uuid), id FROM topics WHERE slug = 'fietsen'"), {"i": weg})

    async with AsyncSession(engine) as session:
        await admin_topics.refresh_topic_lens("fietsen", REQUEST, session=session, user=USER)

    assert await _links(engine, "fietsen") == {"Fiets die je wel wilt": "lens"}


async def test_zonder_zoekvector_blijven_de_oude_treffers_staan(engine, monkeypatch):
    await _item(engine, "Fiets van het jaar")
    await _item(engine, "Wielrennen in de bergen")
    await _embed_all(engine)
    await _create(engine, "Fietsen", lens="fiets")
    before = await _links(engine, "fietsen")

    async def kapot(client, texts, prefix, timeout):
        raise RuntimeError("sidecar weg")
    monkeypatch.setattr(si, "embed", kapot)

    async with AsyncSession(engine) as session:
        assert await tl.refresh_all(session, None) == {"refreshed": 0, "failed": 1}
        with pytest.raises(HTTPException) as e:
            await admin_topics.lens_preview(REQUEST, q="fiets", session=session, user=USER)
    assert e.value.status_code == 503
    assert await _links(engine, "fietsen") == before


async def test_voorbeeld_schrijft_niets(engine):
    await _item(engine, "Fiets van het jaar")
    await _embed_all(engine)
    await _create(engine, "Leeg")
    async with AsyncSession(engine) as session:
        preview = await admin_topics.lens_preview(REQUEST, q="fiets", session=session, user=USER)
    assert preview.count == 1 and preview.limit == tl.LENS_LIMIT
    assert preview.hits[0].title == "Fiets van het jaar"
    assert preview.hits[0].match == "both"
    assert await _links(engine, "leeg") == {}


async def test_aanmaken_achteraan_en_dubbele_naam_geweigerd(engine):
    eerste = await _create(engine, "Eerste")
    tweede = await _create(engine, "Tweede")
    assert tweede.sort_order > eerste.sort_order
    with pytest.raises(HTTPException) as e:
        await _create(engine, "eerste")
    assert e.value.status_code == 409
    renamed = await _update(engine, "tweede", name="Twee")
    assert (renamed.slug, renamed.name) == ("tweede", "Twee")


async def test_verwijderen_verhuist_geen_lens_treffers(engine):
    await _item(engine, "Fiets van het jaar")
    eigen = await _item(engine, "Eigen keuze")
    await _embed_all(engine)
    await _create(engine, "Fietsen", lens="fiets")
    await _create(engine, "Rest")
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO item_topics (item_id, topic_id, origin) "
            "SELECT CAST(:i AS uuid), id, 'manual' FROM topics WHERE slug = 'fietsen'"), {"i": eigen})
    async with AsyncSession(engine) as session:
        await admin_topics.delete_topic("fietsen", admin_topics.TopicDeleteBody(reassign_to="rest"),
                                        session=session, user=USER)
    assert await _links(engine, "rest") == {"Eigen keuze": "manual"}
