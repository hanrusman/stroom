"""DB-tests voor de omzetting van opgeslagen title_keys (scripts/rekey_tips.py) tegen
een echte Postgres. Draait alleen met STROOM_TEST_DB_URL, in schema `stroom_test`.
"""
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel.ext.asyncio.session import AsyncSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import rekey_tips as rk  # noqa: E402
from services import tips_marks, tips_service  # noqa: E402

pytestmark = pytest.mark.db

TEST_DB_URL = os.environ.get("STROOM_TEST_DB_URL", "")
SCHEMA = "stroom_test"
MIGRATIONS = Path(__file__).resolve().parents[2] / "schema" / "migrations"


def _day(n: int) -> datetime:
    return datetime(2026, 12, n, tzinfo=timezone.utc)


@pytest.fixture
async def engine():
    if not TEST_DB_URL:
        pytest.skip("STROOM_TEST_DB_URL niet gezet")
    dsn = urlunsplit(urlsplit(TEST_DB_URL)._replace(scheme="postgresql"))
    conn = await asyncpg.connect(dsn, server_settings={"search_path": f"{SCHEMA}, public"})
    try:
        await conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        await conn.execute(
            f"CREATE SCHEMA {SCHEMA};"
            "CREATE TABLE sources (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), name text);"
            "CREATE TABLE items (id uuid PRIMARY KEY, source_id uuid REFERENCES sources(id),"
            " title text, published_at timestamptz);"
            "INSERT INTO sources (name) VALUES ('Show A');")
        for name in ("025-tips.sql", "031-tip-marks.sql"):
            await conn.execute((MIGRATIONS / name).read_text())
    finally:
        await conn.close()
    engine = create_async_engine(
        TEST_DB_URL, connect_args={"server_settings": {"search_path": f"{SCHEMA}, public"}})
    yield engine
    await engine.dispose()


async def _mention(conn, title: str, key: str, category: str = "book") -> None:
    item = str(uuid.uuid4())
    await conn.execute(text(
        "INSERT INTO items SELECT CAST(:i AS uuid), id, 'Aflevering', now() FROM sources"
    ), {"i": item})
    await conn.execute(text(
        "INSERT INTO tip_mentions (item_id, window_offset, category, title, title_key, "
        "strength, model) VALUES (CAST(:i AS uuid), 0, :c, :t, :k, 'strong', 'm')"
    ), {"i": item, "c": category, "t": title, "k": key})


async def _work(conn, key, title, keep=True, model="m", day=1, category="book") -> None:
    await conn.execute(text(
        "INSERT INTO tip_works (category, title_key, keep, title, confidence, model, verified_at) "
        "VALUES (:c, :k, :keep, :t, 'high', :m, :at)"
    ), {"c": category, "k": key, "t": title, "keep": keep, "m": model, "at": _day(day)})


async def _mark(conn, key, title, status="seen", situation=None, note=None, day=1) -> None:
    await conn.execute(text(
        "INSERT INTO tip_marks (category, title_key, title, status, situation, note, updated_at) "
        "VALUES ('book', :k, :t, :s, :sit, :n, :at)"
    ), {"k": key, "t": title, "s": status, "sit": situation, "n": note, "at": _day(day)})


async def _run(engine, **kw):
    async with engine.begin() as conn:
        return await rk.rekey(conn, **kw)


async def _state(engine):
    queries = (
        "SELECT title, title_key FROM tip_mentions ORDER BY 1, 2",
        "SELECT category, title_key, keep, title, model FROM tip_works ORDER BY 1, 2",
        "SELECT title_key, title, status, situation, note FROM tip_marks ORDER BY 1",
    )
    async with engine.connect() as conn:
        return [[tuple(r) for r in (await conn.execute(text(q))).all()] for q in queries]


async def test_omzetten_en_herhalen(engine):
    async with engine.begin() as conn:
        await _mention(conn, "De zes zwanen", "zes zwanen")
        await _work(conn, "zes zwanen", "De Zes Zwanen (sprookje)")
        await _mark(conn, "zes zwanen", "De zes zwanen")
        # Canonieke titel die niet bij de sleutel hoort, en geen vermeldingen.
        await _work(conn, "acht bergen", "De acht gebergten")
        # Niet geraakt door de nieuwe regel.
        await _mention(conn, "The A-Team", "a team")
        await _work(conn, "a team", "The A-Team")

    before = await _state(engine)
    assert (await _run(engine, dry_run=True))["mentions"] == 1
    assert await _state(engine) == before

    await _run(engine)
    after = await _state(engine)
    assert after == [
        [("De zes zwanen", "6 zwanen"), ("The A-Team", "a team")],
        [("book", "6 zwanen", True, "De Zes Zwanen (sprookje)", "m"),
         ("book", "8 bergen", True, "De acht gebergten", "m"),
         ("book", "a team", True, "The A-Team", "m")],
        [("6 zwanen", "De zes zwanen", "seen", None, None)],
    ]
    assert set((await _run(engine)).values()) == {0}
    assert await _state(engine) == after


async def _overview(engine):
    """Het overzicht en het advies zoals de API ze uit de tabellen opbouwt."""
    async with AsyncSession(engine) as session:
        works = tips_service.aggregate(await tips_service.load_mentions(session),
                                       await tips_service.load_works(session))
        advice = tips_marks.build_advice(works, await tips_marks.load_marks(session), "")
    cards = sorted((w["title_key"], w["title"], w["episodes"]) for w in works)
    return cards, advice


async def test_botsingen(engine):
    async with engine.begin() as conn:
        # Het modeloordeel gaat voor op een handmatige rij, ook als het ouder is.
        await _work(conn, "zes zwanen", "De zes zwanen", keep=False, day=1)
        await _work(conn, "6 zwanen", "De 6 zwanen", model="handmatig", day=2)
        # Behouden gaat voor ruis.
        await _work(conn, "negen levens", "Negen levens", keep=True, day=1)
        await _work(conn, "9 levens", "9 levens", keep=False, day=2)
        # Het nieuwste oordeel wint; situatie en maker komen van ouder, notities samen.
        await _mark(conn, "zes zwanen", "De zes zwanen", "want", "kids", "mooi", day=1)
        await _mark(conn, "6 zwanen", "De 6 zwanen", "seen", note="nog eens", day=2)
        await _mark(conn, "acht bergen", "Acht bergen", note="zelfde", day=1)
        await _mark(conn, "8 bergen", "8 bergen", note="zelfde", day=2)
        await conn.execute(text(
            "UPDATE tip_marks SET creator = 'Grimm' WHERE title_key = 'zes zwanen'"))

    n = await _run(engine)
    assert (n["works_botsing"], n["marks_botsing"], n["oordelen_los"]) == (2, 2, 0)
    _, works, marks = await _state(engine)
    assert works == [("book", "6 zwanen", False, "De zes zwanen", "m"),
                     ("book", "9 levens", True, "Negen levens", "m")]
    assert marks == [("6 zwanen", "De 6 zwanen", "seen", "kids", "nog eens\n\nmooi"),
                     ("8 bergen", "8 bergen", "seen", None, "zelfde")]
    async with engine.connect() as conn:
        assert (await conn.execute(text(
            "SELECT creator FROM tip_marks WHERE title_key = '6 zwanen'"))).scalar() == "Grimm"
    assert set((await _run(engine)).values()) == {0}


async def test_kopie_uit_splitsing_verdringt_geen_eigen_rij(engine):
    async with engine.begin() as conn:
        await _mention(conn, "E\u00e9n tegen 100", "tegen 100")
        await _mention(conn, "Een tegen 100", "tegen 100")
        await _mention(conn, "1 tegen 100", "1 tegen 100")
        await _work(conn, "tegen 100", "Een tegen 100", day=2)
        await _work(conn, "1 tegen 100", "1 tegen 100", day=1)
        await _mark(conn, "1 tegen 100", "1 tegen 100")

    n = await _run(engine)
    assert n["oordelen_los"] == 0
    _, works, _ = await _state(engine)
    assert [(w[1], w[3]) for w in works] == [
        ("1 tegen 100", "1 tegen 100"), ("tegen 100", "Een tegen 100")]
    cards, advice = await _overview(engine)
    assert cards == [("1 tegen 100", "1 tegen 100", 2), ("tegen 100", "Een tegen 100", 1)]
    assert [s["title"] for s in advice["seen"]] == ["1 tegen 100"]
    assert [c["title"] for c in advice["candidates"]] == ["Een tegen 100"]
    assert set((await _run(engine)).values()) == {0}


async def test_botsing_kiest_de_titel_met_een_oordeel(engine, capsys):
    async with engine.begin() as conn:
        await _mention(conn, "Negen levens", "negen levens")
        await _mention(conn, "Negen levens", "negen levens")
        await _mention(conn, "9 levens", "9 levens")
        await _work(conn, "negen levens", "Negen levens van Tom", day=1)
        await _work(conn, "9 levens", "9 levens", day=2)
        await _mark(conn, "negen levens van tom", "Negen levens van Tom")

    assert (await _run(engine, dry_run=True))["oordelen_los"] == 0
    out = capsys.readouterr().out
    assert "tip_marks [book] negen levens van tom → 9 levens van tom, titel: Negen" in out
    assert "Botsing in tip_works [book] 9 levens → 9 levens, titel: 9 levens (vervalt)" in out
    await _run(engine)
    cards, advice = await _overview(engine)
    assert cards == [("9 levens van tom", "Negen levens van Tom", 3)]
    assert advice["candidates"] == []


async def test_dry_run_meldt_een_oordeel_dat_loskomt(engine, capsys):
    async with engine.begin() as conn:
        await _mention(conn, "Negen levens", "negen levens")
        await _mention(conn, "9 levens", "9 levens")
        await _mention(conn, "9 levens", "9 levens")
        await _work(conn, "negen levens", "Negen levens van Tom", day=1)
        await _work(conn, "9 levens", "9 levens van Kat", day=2)
        await _mark(conn, "negen levens van tom", "Negen levens van Tom")
        await _mark(conn, "9 levens van kat", "9 levens van Kat")

    before = await _state(engine)
    assert (await _run(engine, dry_run=True))["oordelen_los"] == 1
    assert "Oordeel komt los [book] negen levens van tom" in capsys.readouterr().out
    assert await _state(engine) == before


async def test_een_met_accent_splitst_van_lidwoord(engine, capsys):
    async with engine.begin() as conn:
        await _mention(conn, "E\u00e9n nacht", "nacht")
        await _mention(conn, "De nacht", "nacht")
        await _work(conn, "nacht", "De nacht")
        await _mark(conn, "nacht", "E\u00e9n nacht")

    await _run(engine, dry_run=True)
    out = capsys.readouterr().out
    assert "Splitsing [book] nacht → 1 nacht, titel: E\u00e9n nacht" in out
    assert "tip_marks [book] nacht → 1 nacht" in out

    assert (await _run(engine))["oordelen_los"] == 0
    mentions, works, marks = await _state(engine)
    assert sorted(k for _, k in mentions) == ["1 nacht", "nacht"]
    assert [(w[1], w[3]) for w in works] == [("1 nacht", None), ("nacht", "De nacht")]
    assert [m[0] for m in marks] == ["1 nacht"]
    async with engine.begin() as conn:
        await _mention(conn, "1 nacht", "1 nacht")
    cards, advice = await _overview(engine)
    # "Eén nacht" en "1 nacht" staan gelijk: welke titel de kaart krijgt ligt niet vast.
    assert [(key, episodes) for key, _, episodes in cards] == [("1 nacht", 2), ("nacht", 1)]
    assert [c["title"] for c in advice["candidates"]] == ["De nacht"]
    assert set((await _run(engine)).values()) == {0}


async def test_titel_van_het_andere_deel_blijft_niet_op_de_oude_sleutel(engine):
    async with engine.begin() as conn:
        await _mention(conn, "E\u00e9n nacht", "nacht")
        await _mention(conn, "De nacht", "nacht")
        await _work(conn, "nacht", "E\u00e9n nacht")

    await _run(engine)
    _, works, _ = await _state(engine)
    assert [(w[1], w[3]) for w in works] == [("1 nacht", "E\u00e9n nacht"), ("nacht", None)]
    cards, _ = await _overview(engine)
    assert cards == [("1 nacht", "E\u00e9n nacht", 1), ("nacht", "De nacht", 1)]
