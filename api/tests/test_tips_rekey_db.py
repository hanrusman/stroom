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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import rekey_tips as rk  # noqa: E402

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
        await conn.execute(f"CREATE SCHEMA {SCHEMA}; CREATE TABLE items (id uuid PRIMARY KEY);")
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
    await conn.execute(text("INSERT INTO items VALUES (CAST(:i AS uuid))"), {"i": item})
    await conn.execute(text(
        "INSERT INTO tip_mentions (item_id, window_offset, category, title, title_key, "
        "strength, model) VALUES (CAST(:i AS uuid), 0, :c, :t, :k, 'strong', 'm')"
    ), {"i": item, "c": category, "t": title, "k": key})


async def _work(conn, key, title, keep=True, model="m", day=1, category="book") -> None:
    await conn.execute(text(
        "INSERT INTO tip_works (category, title_key, keep, title, model, verified_at) "
        "VALUES (:c, :k, :keep, :t, :m, :at)"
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


async def test_botsingen(engine):
    async with engine.begin() as conn:
        # Handmatig gaat voor, ook als het ouder is.
        await _work(conn, "zes zwanen", "De zes zwanen", model="handmatig", day=1)
        await _work(conn, "6 zwanen", "De 6 zwanen", keep=False, day=2)
        # Behouden gaat voor ruis.
        await _work(conn, "negen levens", "Negen levens", keep=True, day=1)
        await _work(conn, "9 levens", "9 levens", keep=False, day=2)
        # Het nieuwste oordeel wint; situatie en notitie blijven bewaard.
        await _mark(conn, "zes zwanen", "De zes zwanen", "want", "kids", "mooi", day=1)
        await _mark(conn, "6 zwanen", "De 6 zwanen", "seen", day=2)

    n = await _run(engine)
    assert (n["works_botsing"], n["marks_botsing"]) == (2, 1)
    _, works, marks = await _state(engine)
    assert works == [("book", "6 zwanen", True, "De zes zwanen", "handmatig"),
                     ("book", "9 levens", True, "Negen levens", "m")]
    assert marks == [("6 zwanen", "De 6 zwanen", "seen", "kids", "mooi")]
    assert set((await _run(engine)).values()) == {0}


async def test_een_met_accent_splitst_van_lidwoord(engine):
    async with engine.begin() as conn:
        await _mention(conn, "E\u00e9n nacht", "nacht")
        await _mention(conn, "Een nacht", "nacht")
        await _work(conn, "nacht", "Nacht")
        await _mark(conn, "nacht", "E\u00e9n nacht")

    await _run(engine)
    mentions, works, marks = await _state(engine)
    assert sorted(k for _, k in mentions) == ["1 nacht", "nacht"]
    assert [w[1] for w in works] == ["1 nacht", "nacht"]
    assert [m[0] for m in marks] == ["1 nacht"]
    assert set((await _run(engine)).values()) == {0}
