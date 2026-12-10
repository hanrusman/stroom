"""DB-tests voor het eigen oordeel over tips (services/tips_marks.py, migratie 031
en de /internal/tips-eindpunten) tegen een echte Postgres. Draait alleen met
STROOM_TEST_DB_URL, in schema `stroom_test`.
"""
import os
import sys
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
from services.tips_helpers import title_key  # noqa: E402

pytestmark = pytest.mark.db

TEST_DB_URL = os.environ.get("STROOM_TEST_DB_URL", "")
SCHEMA = "stroom_test"
MIGRATIONS = Path(__file__).resolve().parents[2] / "schema" / "migrations"

_DDL = f"""
CREATE SCHEMA {SCHEMA};
CREATE TABLE app_settings (key text PRIMARY KEY, value jsonb NOT NULL,
                           updated_at timestamptz NOT NULL DEFAULT now());
"""


def _w(title, category="film", **kw) -> dict:
    w = {"title": title, "category": category, "title_key": title_key(title), "creator": None,
         "episodes": 2, "who": ["Show A"], "blurb": "Mooi", "sources": ["Show A"]}
    w.update(kw)
    return w


WORKS = [_w("Mad Max: Fury Road", creator="George Miller"), _w("The West Wing", "series"),
         _w("Dune", "book"), _w("Dune")]


def _asyncpg_dsn(url: str) -> str:
    return urlunsplit(urlsplit(url)._replace(scheme="postgresql"))


@pytest.fixture
async def db(monkeypatch):
    if not TEST_DB_URL:
        pytest.skip("STROOM_TEST_DB_URL niet gezet")
    conn = await asyncpg.connect(_asyncpg_dsn(TEST_DB_URL),
                                 server_settings={"search_path": f"{SCHEMA}, public"})
    try:
        await conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        await conn.execute(_DDL)
        await conn.execute((MIGRATIONS / "031-tip-marks.sql").read_text())
    finally:
        await conn.close()
    engine = create_async_engine(
        TEST_DB_URL, connect_args={"server_settings": {"search_path": f"{SCHEMA}, public"}})

    async def works(session, since):
        return WORKS
    monkeypatch.setattr(tips_router, "_aggregated_works", works)
    yield engine, sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


async def _rows(engine):
    async with engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT category, title_key, title, creator, status, situation, note "
            "FROM tip_marks ORDER BY title"))).all()
    return [tuple(r) for r in rows]


def _req(**kw):
    return tips_router.MarkRequest(**kw)


async def test_oordeel_vastleggen_bijwerken_en_weghalen(db):
    engine, maker = db
    async with maker() as s:
        res = await tips_router.tips_mark(
            _req(title="mad max fury road", status="want", category="film", situation="Kickr"),
            session=s)
    assert res == {"category": "film", "title_key": "mad max", "title": "Mad Max: Fury Road",
                   "creator": "George Miller", "status": "want", "situation": "kickr",
                   "note": None, "known_tip": True}

    # "Gezien" zeggen zonder situatie: de situatie blijft staan, de notitie komt erbij.
    async with maker() as s:
        res = await tips_router.tips_mark(
            _req(title="Mad Max: Fury Road", status="seen", note="top"), session=s)
    assert (res["status"], res["situation"], res["note"]) == ("seen", "kickr", "top")
    assert await _rows(engine) == [
        ("film", "mad max", "Mad Max: Fury Road", "George Miller", "seen", "kickr", "top")]

    # Een situatie in gewone woorden komt bij de bestaande uit.
    async with maker() as s:
        res = await tips_router.tips_mark(
            _req(title="Dune", status="want", category="film", situation="op de Kickr"), session=s)
        assert res["situation"] == "kickr"
        res = await tips_router.tips_mark(
            _req(title="Dune", status="want", category="film", situation="In de trein"), session=s)
        assert res["situation"] == "in de trein"
        await tips_router.tips_mark(_req(title="Dune", status="clear", category="film"), session=s)
    assert [r[2] for r in await _rows(engine)] == ["Mad Max: Fury Road"]

    async with maker() as s:
        res = await tips_router.tips_mark(_req(title="Mad Max", status="clear"), session=s)
    assert res["status"] is None and await _rows(engine) == []


async def test_titel_buiten_de_tips_en_verwante_soort(db):
    engine, maker = db
    async with maker() as s:
        res = await tips_router.tips_marks_bulk(tips_router.MarksRequest(marks=[
            _req(title="Abeltje", status="seen", category="film", note="met de kids"),
            _req(title="The West Wing", status="seen", category="film", note="beste serie ooit"),
            _req(title="Dune", status="want", category="book"),
            _req(title="abeltje", status="seen"),
        ]), session=s)
    assert res["saved"] == 4
    assert [m["known_tip"] for m in res["marks"]] == [False, True, True, False]
    assert await _rows(engine) == [
        ("film", "abeltje", "Abeltje", None, "seen", None, "met de kids"),
        ("book", "dune", "Dune", None, "want", None, None),
        ("series", "west wing", "The West Wing", None, "seen", None, "beste serie ooit")]


async def test_fout_in_een_lijst_slaat_niets_op(db):
    engine, maker = db
    for bad, fragment in ((_req(title="Dune", status="seen"), "Oordeel 2: 'Dune' bestaat als"),
                          (_req(title="Iets Nieuws", status="want"), "geef de categorie erbij"),
                          (_req(title="X", status="want", category="toneel"), "Onbekende categorie"),
                          (_req(title="!!!", status="want", category="film"), "geen bruikbare")):
        async with maker() as s:
            with pytest.raises(HTTPException) as exc:
                await tips_router.tips_marks_bulk(tips_router.MarksRequest(marks=[
                    _req(title="The West Wing", status="seen"), bad]), session=s)
        assert exc.value.status_code == 400 and fragment in exc.value.detail
    assert await _rows(engine) == []


async def test_profiel_en_advies(db):
    engine, maker = db
    async with maker() as s:
        assert await tips_router.tips_profile_get(session=s) == {"text": ""}
        await tips_router.tips_profile_put(
            tips_router.ProfileRequest(text="  Houdt van Sorkin.  "), session=s)
        await tips_router.tips_profile_put(
            tips_router.ProfileRequest(text="Houdt van Sorkin en echte verhalen."), session=s)
    async with maker() as s:
        assert await tips_router.tips_profile_get(session=s) == {
            "text": "Houdt van Sorkin en echte verhalen."}
        await tips_router.tips_marks_bulk(tips_router.MarksRequest(marks=[
            _req(title="Mad Max: Fury Road", status="want", category="film", situation="kickr"),
            _req(title="The West Wing", status="seen", note="beste serie ooit"),
            _req(title="Dune", status="want", category="book")]), session=s)
    async with maker() as s:
        out = await tips_router.tips_advice(category="kijken", situation="kickr", q=None,
                                            limit=30, session=s)
    assert out["profile"] == "Houdt van Sorkin en echte verhalen."
    assert [w["title"] for w in out["wishlist"]] == ["Mad Max: Fury Road"]
    assert out["wishlist"][0]["recommended_by"] == ["Show A"]
    assert out["seen"] == [{"title": "The West Wing", "category": "series",
                            "note": "beste serie ooit"}]
    assert [c["title"] for c in out["candidates"]] == ["Dune"]  # de film; het boek staat op de lijst
    assert out["situations"] == ["kickr"]

    async with maker() as s:
        out = await tips_router.tips_advice(category="lezen", situation=None, q=None,
                                            limit=30, session=s)
        assert [w["title"] for w in out["wishlist"]] == ["Dune"] and out["candidates"] == []
        with pytest.raises(HTTPException) as exc:
            await tips_router.tips_advice(category="toneel", situation=None, q=None,
                                          limit=30, session=s)
    assert exc.value.status_code == 400
