"""DB-tests voor zelf ingestuurde tips (services/tips_manual.py + POST /inbox/tips)
tegen een echte Postgres. Draait alleen met STROOM_TEST_DB_URL, in schema
`stroom_test`; zie test_score_guards_db.py voor lokaal draaien met pgserver.
"""
import os
import sys
import time
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from routers import tips as tips_router  # noqa: E402
from services import tips_manual as tm  # noqa: E402
from services import tips_service as ts  # noqa: E402

pytestmark = pytest.mark.db

TEST_DB_URL = os.environ.get("STROOM_TEST_DB_URL", "")
SCHEMA = "stroom_test"
MIGRATION = Path(__file__).resolve().parents[2] / "schema" / "migrations" / "025-tips.sql"
SHOW = "00000000-0000-0000-0000-000000000001"

# De kolommen van sources/items die de ingestuurde lijst raakt, zoals in productie.
_DDL = f"""
CREATE SCHEMA {SCHEMA};
CREATE TYPE content_kind AS ENUM ('youtube', 'rss', 'podcast');
CREATE TYPE item_format AS ENUM ('article', 'podcast', 'video', 'short');
CREATE TYPE processing_status AS ENUM ('pending', 'ready', 'failed');
CREATE TYPE item_status AS ENUM ('new', 'pinned', 'later', 'archived');
CREATE TABLE sources (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(), kind content_kind NOT NULL,
    name text NOT NULL, url text NOT NULL, active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE items (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    external_id text NOT NULL, type content_kind NOT NULL, format item_format,
    title text NOT NULL, description text, author text, media_url text,
    published_at timestamptz, transcript text,
    processing_status processing_status NOT NULL DEFAULT 'pending',
    status item_status NOT NULL DEFAULT 'new',
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_id, external_id));
INSERT INTO sources (id, kind, name, url) VALUES ('{SHOW}', 'podcast', 'Show A', 'https://a.example/feed');
"""

LIJST = "Barack Obama's favoriete films van 2026"


def _asyncpg_dsn(url: str) -> str:
    return urlunsplit(urlsplit(url)._replace(scheme="postgresql"))


@pytest.fixture
async def db():
    if not TEST_DB_URL:
        pytest.skip("STROOM_TEST_DB_URL niet gezet")
    conn = await asyncpg.connect(_asyncpg_dsn(TEST_DB_URL),
                                 server_settings={"search_path": f"{SCHEMA}, public"})
    try:
        await conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        await conn.execute(_DDL)
        await conn.execute(MIGRATION.read_text())
    finally:
        await conn.close()
    engine = create_async_engine(
        TEST_DB_URL, connect_args={"server_settings": {"search_path": f"{SCHEMA}, public"}})
    yield engine, sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


async def _fetch(engine, sql: str, **params):
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).all()


async def _episode_mention(engine, title_key: str, category: str, keep=None) -> None:
    """Een vermelding uit een gewone podcastaflevering, met optioneel een oordeel."""
    item_id = str(uuid.uuid4())
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO items (id, source_id, external_id, type, title, published_at) VALUES "
            "(CAST(:i AS uuid), CAST(:s AS uuid), :i, 'podcast', 'Aflevering', now())"
        ), {"i": item_id, "s": SHOW})
        await conn.execute(text(
            "INSERT INTO tip_mentions (item_id, window_offset, category, title, title_key, "
            "strength, model) VALUES (CAST(:i AS uuid), 0, :c, :k, :k, 'strong', 'cloud-gemma')"
        ), {"i": item_id, "c": category, "k": title_key})
        if keep is not None:
            await conn.execute(text(
                "INSERT INTO tip_works (category, title_key, keep, model) "
                "VALUES (:c, :k, :keep, 'cloud-mistral') ON CONFLICT DO NOTHING"
            ), {"c": category, "k": title_key, "keep": keep})


def _tips(*titles, category="film") -> list[dict]:
    return tm.clean_manual_tips(
        [{"title": t, "category": category, "creator": "Regisseur"} for t in titles],
        "Barack Obama")


async def _submit(maker, tips, **kw):
    async with maker() as s:
        return await tm.submit_list(s, list_title=kw.pop("list_title", LIJST), tips=tips,
                                    recommended_by="Barack Obama", **kw)


async def test_nieuwe_lijst_wordt_item_met_vermeldingen(db):
    engine, maker = db
    res = await _submit(maker, _tips("Paper Tiger", "The Odyssey"),
                        url="https://example.org/obama", published=date(2026, 12, 5))
    assert (res["total"], res["new"], res["replaced"], res["dry_run"]) == (2, 2, False, False)
    assert [t["status"] for t in res["tips"]] == ["new", "new"]

    # Bron staat uit, item is gearchiveerd en klaar: geen poll, geen wachtrij, geen inbox.
    rows = await _fetch(engine, """
        SELECT s.name, s.active, s.kind::text, i.id::text, i.type::text, i.format::text,
               i.title, i.author, i.media_url, i.processing_status::text, i.status::text,
               to_char(i.published_at AT TIME ZONE 'UTC', 'YYYY-MM-DD'), i.description,
               i.transcript
        FROM items i JOIN sources s ON s.id = i.source_id WHERE s.url = :u""",
                        u=tm.MANUAL_SOURCE_URL)
    assert [tuple(r) for r in rows] == [(
        "Ingestuurde tips", False, "rss", res["item_id"], "rss", "article", LIJST, "Barack Obama",
        "https://example.org/obama", "ready", "archived", "2026-12-05",
        "Paper Tiger (Regisseur); The Odyssey (Regisseur)",
        "Aanbevolen door Barack Obama.\nBron: https://example.org/obama\n\n"
        "- **Paper Tiger** (film), Regisseur\n- **The Odyssey** (film), Regisseur")]

    mentions = await _fetch(engine, """
        SELECT category, title, title_key, creator, recommended_by, strength, quote, model
        FROM tip_mentions ORDER BY title""")
    assert [tuple(m) for m in mentions] == [
        ("film", "Paper Tiger", "paper tiger", "Regisseur", "Barack Obama", "strong", None,
         "handmatig"),
        ("film", "The Odyssey", "odyssey", "Regisseur", "Barack Obama", "strong", None,
         "handmatig")]
    works = await _fetch(engine, "SELECT category, title_key, keep, title, canon_category, "
                                 "confidence, model FROM tip_works ORDER BY title_key")
    assert [tuple(w) for w in works] == [
        ("film", "odyssey", True, "The Odyssey", "film", "high", "handmatig"),
        ("film", "paper tiger", True, "Paper Tiger", "film", "high", "handmatig")]

    # De scan- en verificatiejob laten de lijst met rust.
    async with maker() as s:
        assert await ts.pick_items(s, 10) == []
    assert await ts.verify_new_works(maker, None, "nep") == 0


async def test_antwoord_zegt_wat_al_bekend_was(db):
    engine, maker = db
    await _episode_mention(engine, "paper tiger", "film", keep=True)
    await _episode_mention(engine, "paper tiger", "film", keep=True)
    await _episode_mention(engine, "project hail mary", "book", keep=True)
    await _episode_mention(engine, "tony", "film", keep=False)
    await _episode_mention(engine, "odyssey", "film")
    await _episode_mention(engine, "odyssey", "book", keep=True)

    res = await _submit(maker, _tips("Paper Tiger", "Project Hail Mary", "Tony", "The Odyssey",
                                     "Club Kid"))
    by_title = {t["title"]: t for t in res["tips"]}
    assert res["new"] == 1
    assert by_title["Paper Tiger"]["status"] == "known"
    assert by_title["Paper Tiger"]["known"] == [{"category": "film", "episodes": 2, "keep": True}]
    assert by_title["Project Hail Mary"]["status"] == "other_category"
    assert by_title["Project Hail Mary"]["known"] == [
        {"category": "book", "episodes": 1, "keep": True}]
    assert by_title["Tony"]["known"] == [{"category": "film", "episodes": 1, "keep": False}]
    assert by_title["The Odyssey"]["status"] == "known"
    assert by_title["The Odyssey"]["known"] == [
        {"category": "book", "episodes": 1, "keep": True},
        {"category": "film", "episodes": 1, "keep": None}]
    assert by_title["Club Kid"] == {
        "title": "Club Kid", "category": "film", "title_key": "club kid",
        "creator": "Regisseur", "status": "new", "known": []}

    # Een bestaand oordeel blijft staan, ook een afkeuring …
    kept = await _fetch(engine, "SELECT keep, model FROM tip_works "
                                "WHERE category = 'film' AND title_key = 'tony'")
    assert [tuple(r) for r in kept] == [(False, "cloud-mistral")]
    # … maar de ingestuurde vermelding staat toch in het overzicht, en alleen die.
    async with maker() as s:
        works = ts.aggregate(await ts.load_mentions(s), await ts.load_works(s))
    tony = next(w for w in works if w["title_key"] == "tony")
    assert (tony["episodes"], tony["who"], tony["sources"]) == (
        1, ["Barack Obama"], ["Ingestuurde tips"])
    tiger = next(w for w in works if w["title_key"] == "paper tiger")
    assert tiger["episodes"] == 3 and tiger["sources"] == ["Ingestuurde tips", "Show A"]


async def test_zelfde_titel_opnieuw_vervangt_de_lijst(db):
    engine, maker = db
    first = await _submit(maker, _tips("Paper Tiger", "Tony", "Club Kid"),
                          published=date(2026, 12, 5))
    again = await _submit(maker, _tips("Paper Tiger", "Fatherland"),
                          list_title="  barack obama's favoriete films van 2026 ")
    assert again["replaced"] is True and again["item_id"] == first["item_id"]
    # De eigen, eerdere versie van de lijst telt niet als "al bekend".
    assert [t["status"] for t in again["tips"]] == ["new", "new"]
    assert await _fetch(engine, "SELECT count(*) FROM sources WHERE name = :n",
                        n=tm.MANUAL_SOURCE_NAME) == [(1,)]
    rows = await _fetch(engine, "SELECT title_key FROM tip_mentions ORDER BY title_key")
    assert [r[0] for r in rows] == ["fatherland", "paper tiger"]
    # De goedkeuring van de geschrapte tips gaat mee weg.
    rows = await _fetch(engine, "SELECT title_key FROM tip_works ORDER BY title_key")
    assert [r[0] for r in rows] == ["fatherland", "paper tiger"]
    # Zonder nieuwe datum blijft de eerste publicatiedatum staan.
    assert await _fetch(engine, "SELECT to_char(published_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') "
                                "FROM items") == [("2026-12-05",)]

    other = await _submit(maker, _tips("Paper Tiger"), list_title="Favoriete films van 2025")
    assert other["replaced"] is False and other["item_id"] != first["item_id"]
    assert other["tips"][0]["known"] == [{"category": "film", "episodes": 1, "keep": True}]


async def test_bron_herkend_aan_url_niet_aan_naam(db):
    engine, maker = db
    # Een gewone, actieve bron die toevallig zo heet blijft erbuiten.
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO sources (kind, name, url, created_at) VALUES "
            "('rss', :n, 'https://example.org/feed', now() - interval '1 day')"
        ), {"n": tm.MANUAL_SOURCE_NAME})
    first = await _submit(maker, _tips("Paper Tiger"))
    # Hernoemen in de web-UI verandert niets: de volgende lijst komt bij dezelfde bron.
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE sources SET name = 'Eigen lijsten' WHERE url = :u"),
                           {"u": tm.MANUAL_SOURCE_URL})
    again = await _submit(maker, _tips("Paper Tiger", "Tony"))
    assert again["replaced"] is True and again["item_id"] == first["item_id"]
    rows = await _fetch(engine, "SELECT s.url, s.active, count(i.id) FROM sources s "
                                "LEFT JOIN items i ON i.source_id = s.id "
                                "WHERE s.id <> CAST(:show AS uuid) GROUP BY s.id ORDER BY s.url",
                        show=SHOW)
    assert [tuple(r) for r in rows] == [
        ("https://example.org/feed", True, 0), (tm.MANUAL_SOURCE_URL, False, 1)]


async def test_opruimen_laat_andermans_oordeel_en_andere_lijsten_staan(db):
    engine, maker = db
    await _episode_mention(engine, "tony", "film", keep=True)
    await _submit(maker, _tips("Tony", "Club Kid", "Fatherland"))
    await _submit(maker, _tips("Club Kid"), list_title="Favoriete films van 2025")
    await _submit(maker, _tips("Josephine"))
    # Tony: oordeel van het verificatiemodel; Club Kid: staat nog in de andere lijst.
    rows = await _fetch(engine, "SELECT title_key, model FROM tip_works ORDER BY title_key")
    assert [tuple(r) for r in rows] == [
        ("club kid", "handmatig"), ("josephine", "handmatig"), ("tony", "cloud-mistral")]


async def test_dry_run_schrijft_niets(db):
    engine, maker = db
    await _episode_mention(engine, "paper tiger", "film", keep=True)
    res = await _submit(maker, _tips("Paper Tiger", "Tony"), dry_run=True)
    assert (res["item_id"], res["dry_run"], res["replaced"], res["new"]) == (None, True, False, 1)
    assert await _fetch(engine, "SELECT count(*) FROM sources") == [(1,)]
    assert await _fetch(engine, "SELECT count(*) FROM tip_mentions") == [(1,)]
    assert await _fetch(engine, "SELECT count(*) FROM tip_works") == [(1,)]


async def test_ongeldige_invoer_schrijft_niets(db):
    engine, maker = db
    for kw in ({"list_title": "  a "}, {"url": "ftp://example.org/lijst"}):
        with pytest.raises(tm.ManualTipsError):
            await _submit(maker, _tips("Paper Tiger"), **kw)
    assert await _fetch(engine, "SELECT count(*) FROM items") == [(0,)]


async def test_endpoint_slaat_op_en_leegt_de_cache(db):
    engine, maker = db
    tips_router._cache["x"] = (time.time(), None, [])
    body = tips_router.ManualTipsRequest(
        list_title=LIJST, recommended_by="Barack Obama", dry_run=True,
        tips=[{"title": "Paper Tiger", "category": "film"}])
    async with maker() as s:
        res = await tips_router.submit_tips(body, session=s, user={"id": None})
    assert res["total"] == 1 and "x" in tips_router._cache

    body.dry_run = False
    async with maker() as s:
        res = await tips_router.submit_tips(body, session=s, user={"id": None})
    assert res["replaced"] is False and tips_router._cache == {}
    assert await _fetch(engine, "SELECT recommended_by FROM tip_mentions") == [("Barack Obama",)]

    body.tips[0].category = "toneelstuk"
    async with maker() as s:
        with pytest.raises(HTTPException) as exc:
            await tips_router.submit_tips(body, session=s, user={"id": None})
    assert exc.value.status_code == 400 and "toneelstuk" in exc.value.detail
