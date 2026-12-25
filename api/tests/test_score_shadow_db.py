"""DB-tests voor de schaduwmeting (services/score_shadow.py) tegen een echte
Postgres: welke stukken een ronde pakt, wat er bij fouten wordt bewaard, en of
de rapportquery de signalen goed leest. De modelcall is gemockt.

Draait alleen met STROOM_TEST_DB_URL; zie test_score_guards_db.py voor lokaal
draaien met pgserver.
"""
import json
import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from services import decision_scorer as ds
from services import score_shadow as ss

pytestmark = pytest.mark.db
SCHEMA = "score_shadow_test"
USER = str(uuid.uuid4())

_DDL = """
CREATE TABLE sources (id uuid PRIMARY KEY, name text NOT NULL);
CREATE TABLE items (
    id uuid PRIMARY KEY, source_id uuid REFERENCES sources(id), title text, summary text,
    summary_generated_at timestamptz, type text, format text, status text NOT NULL DEFAULT 'new',
    quality_score smallint, quality_score_reason varchar, quality_score_updated_at timestamptz,
    quality_score_detail jsonb);
CREATE TABLE lessons (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), item_id uuid NOT NULL,
                      title text NOT NULL DEFAULT 'les', rating smallint);
CREATE TABLE feed_events (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), item_id uuid NOT NULL,
                          event_type text NOT NULL, created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE reading_queue (user_id uuid NOT NULL, item_id uuid NOT NULL, PRIMARY KEY (user_id, item_id));
CREATE TABLE app_settings (key text PRIMARY KEY, value jsonb NOT NULL,
                           updated_at timestamptz NOT NULL DEFAULT now());
"""


@pytest.fixture
async def db(monkeypatch):
    url = os.environ.get("STROOM_TEST_DB_URL")
    if not url:
        pytest.skip("STROOM_TEST_DB_URL not set")
    conn = await asyncpg.connect(urlunsplit(urlsplit(url)._replace(scheme="postgresql")))
    await conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; CREATE SCHEMA {SCHEMA}; SET search_path TO {SCHEMA};")
    await conn.execute(_DDL)
    await conn.execute((Path(__file__).resolve().parents[2] / "schema/migrations/035-score-shadow.sql").read_text())
    await conn.execute("INSERT INTO sources (id, name) VALUES ($1, 'FD Dagkoers')", SOURCE)
    await conn.close()
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": SCHEMA}})
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(ss, "ENABLED", True)
    monkeypatch.setattr(ss, "SHADOW_MODEL", "qwen")
    monkeypatch.delenv("SHADOW_SCORER_VARIANTS", raising=False)
    ss.state.update(last_run_at=None, last_result=None, outage_since=None)
    yield maker
    await engine.dispose()


SOURCE = uuid.uuid4()


async def item(db, *, summary="Samenvatting", age_days=0.0, fmt="article", status="new",
               nimble=None, manual=None) -> str:
    item_id = str(uuid.uuid4())
    detail = {"raw": nimble, "model": "nimble"} if nimble is not None else None
    async with db() as session:
        await session.exec(sql("""
            INSERT INTO items (id, source_id, title, summary, summary_generated_at, type, format, status,
                               quality_score, quality_score_reason, quality_score_updated_at, quality_score_detail)
            VALUES (CAST(:i AS uuid), CAST(:s AS uuid), 'Titel', :t,
                    now() - make_interval(secs => :age), 'rss', :f, :st,
                    CAST(:q AS smallint), :r, CASE WHEN CAST(:q AS smallint) IS NOT NULL THEN now() END,
                    CAST(:d AS jsonb))
        """).bindparams(i=item_id, s=str(SOURCE), t=summary, age=age_days * 86400, f=fmt, st=status,
                        q=manual if manual is not None else (5 if nimble is not None else None),
                        r="high_quality" if manual is not None else ("auto" if nimble is not None else None),
                        d=json.dumps(detail) if detail else None))
        await session.commit()
    return item_id


async def shadow(db, item_id, variant, fraction):
    await ss._write(db, item_id, variant, fraction=fraction, probabilities={}, detail={})


async def rows(db, variant=None):
    async with db() as session:
        r = await session.exec(sql(
            "SELECT item_id::text, variant, fraction, error, attempts, detail FROM score_shadow "
            "WHERE (CAST(:v AS text) IS NULL OR variant = :v) ORDER BY variant").bindparams(v=variant))
        return [tuple(x) for x in r.all()]


async def set_profile(db, text="Reader likes AI and energy."):
    async with db() as session:
        return await ds.save_profile(session, text, source="manual")


def fake_score(monkeypatch, outcome=None):
    """outcome(variant, item) -> fractie, of een exception om te gooien."""
    seen = []

    async def fake(client, variant, item, profile):
        seen.append((variant.name, item.id, profile))
        value = outcome(variant, item) if outcome else 0.5
        if isinstance(value, Exception):
            raise value
        return {"fraction": value, "probabilities": {"2": 1.0}, "detail": {"model": "qwen4"}}

    monkeypatch.setattr(ss, "score_one", fake)
    return seen


async def test_round_scores_recent_items_for_both_variants(db, monkeypatch):
    profile = await set_profile(db)
    fresh = await item(db)
    await item(db, age_days=10)           # te oud
    await item(db, summary="")            # geen samenvatting
    seen = fake_score(monkeypatch, lambda variant, it: 0.25 if variant.name == "kwaliteit" else 0.75)
    result = await ss.run_batch(db, client=object())
    assert result["error"] is None
    assert result["variants"]["qwen-kwaliteit"] == {"selected": 1, "scored": 1, "item_errors": 0, "error": None}
    stored = await rows(db)
    assert [(r[0], r[1], r[2]) for r in stored] == [(fresh, "qwen-kwaliteit", 0.25), (fresh, "qwen-persoonlijk", 0.75)]
    assert stored[0][5]["profile_version"] is None                  # de kwaliteitsvraag kent geen profiel
    assert stored[1][5]["profile_version"] == profile["version"]
    assert {s[2] for s in seen} == {"Reader likes AI and energy."}
    # Een tweede ronde vindt niets meer.
    again = await ss.run_batch(db, client=object())
    assert again["variants"]["qwen-kwaliteit"]["selected"] == 0 and len(seen) == 2


async def test_round_leaves_the_visible_score_alone(db, monkeypatch):
    await set_profile(db)
    scored = await item(db, nimble=0.6)
    fake_score(monkeypatch)
    await ss.run_batch(db, client=object())
    async with db() as session:
        row = (await session.exec(sql("SELECT quality_score, quality_score_reason, quality_score_detail "
                                      "FROM items WHERE id = CAST(:i AS uuid)").bindparams(i=scored))).one()
    assert tuple(row) == (5, "auto", {"raw": 0.6, "model": "nimble"})


async def test_personal_variant_waits_for_a_profile(db, monkeypatch):
    await item(db)
    seen = fake_score(monkeypatch)
    result = await ss.run_batch(db, client=object())
    assert result["variants"]["qwen-persoonlijk"] == {"skipped": "geen interesseprofiel"}
    assert [s[0] for s in seen] == ["kwaliteit"]


async def test_item_error_is_stored_once_a_later_item_works(db, monkeypatch):
    monkeypatch.setenv("SHADOW_SCORER_VARIANTS", "kwaliteit")
    bad = await item(db, summary="kapot", age_days=0.1)
    good = await item(db, age_days=0.2)
    fake_score(monkeypatch, lambda variant, it: ss.ShadowItemError("400: nee") if it.summary == "kapot" else 0.5)
    result = await ss.run_batch(db, client=object())
    assert result["variants"]["qwen-kwaliteit"]["item_errors"] == 1
    stored = {r[0]: r for r in await rows(db)}
    assert stored[bad][2] is None and stored[bad][3] == "400: nee" and stored[good][2] == 0.5
    # Binnen de wachttijd komt het stuk met de fout niet terug.
    assert (await ss.run_batch(db, client=object()))["variants"]["qwen-kwaliteit"]["selected"] == 0


async def test_failed_item_returns_after_the_wait_and_stops_after_three_attempts(db, monkeypatch):
    monkeypatch.setenv("SHADOW_SCORER_VARIANTS", "kwaliteit")
    bad = await item(db)
    await ss._write(db, bad, "qwen-kwaliteit", error="400: nee")

    async def age():
        async with db() as session:
            await session.exec(sql("UPDATE score_shadow SET scored_at = now() - interval '7 hours'"))
            await session.commit()

    await age()
    fake_score(monkeypatch)
    result = await ss.run_batch(db, client=object())
    assert result["variants"]["qwen-kwaliteit"]["scored"] == 1
    assert (await rows(db))[0][2:5] == (0.5, None, 2)     # fout vervangen door een score

    async with db() as session:
        await session.exec(sql("UPDATE score_shadow SET fraction = NULL, error = 'x', attempts = 3"))
        await session.commit()
    await age()
    assert (await ss.run_batch(db, client=object()))["variants"]["qwen-kwaliteit"]["selected"] == 0


async def test_three_errors_in_a_row_are_an_outage_and_mark_nothing(db, monkeypatch):
    await set_profile(db)
    for n in range(4):
        await item(db, age_days=n / 100)
    seen = fake_score(monkeypatch, lambda variant, it: ss.ShadowItemError("400: model stuk"))
    result = await ss.run_batch(db, client=object())
    assert "3 stukken op rij mislukt" in result["error"] and result["error"].startswith("qwen-kwaliteit")
    assert len(seen) == 3                       # de tweede variant is niet meer geprobeerd
    assert await rows(db) == []
    assert ss.state["outage_since"] is not None


async def test_outage_stops_the_round_and_keeps_what_was_scored(db, monkeypatch):
    monkeypatch.setenv("SHADOW_SCORER_VARIANTS", "kwaliteit")
    first = await item(db, age_days=0.0)
    await item(db, summary="weg", age_days=0.1)
    fake_score(monkeypatch, lambda variant, it: ss.ShadowUnavailable("ConnectError") if it.summary == "weg" else 0.5)
    result = await ss.run_batch(db, client=object())
    assert "ConnectError" in result["error"]
    assert [r[0] for r in await rows(db)] == [first]
    # Na herstel pakt de volgende ronde de rest en is de storing voorbij.
    fake_score(monkeypatch)
    await ss.run_batch(db, client=object())
    assert len(await rows(db)) == 2 and ss.state["outage_since"] is None


async def test_disabled_round_does_nothing(db, monkeypatch):
    monkeypatch.setattr(ss, "ENABLED", False)
    await item(db)
    assert await ss.run_batch(db, client=object()) == {"skipped": "disabled"}


async def test_counts_summarise_each_variant(db):
    a, b = await item(db), await item(db)
    await shadow(db, a, "qwen-kwaliteit", 0.4)
    await shadow(db, b, "qwen-kwaliteit", 0.6)
    await ss._write(db, a, "qwen-persoonlijk", error="400")
    async with db() as session:
        got = {c["variant"]: c for c in await ss.counts(session)}
    assert (got["qwen-kwaliteit"]["scored"], got["qwen-kwaliteit"]["errors"]) == (2, 0)
    assert got["qwen-kwaliteit"]["mean_fraction"] == pytest.approx(0.5)
    assert (got["qwen-persoonlijk"]["scored"], got["qwen-persoonlijk"]["errors"]) == (0, 1)


async def test_report_reads_the_signals_from_the_database(db, monkeypatch):
    monkeypatch.setenv("SHADOW_SCORER_VARIANTS", "kwaliteit")
    liked = await item(db, age_days=5, fmt="podcast", nimble=0.7)
    pinned = await item(db, age_days=5, status="pinned", nimble=0.6)
    later_then_archived = await item(db, age_days=5, status="archived", nimble=0.6)
    queued = await item(db, age_days=5, nimble=0.6)
    manual_high = await item(db, age_days=5, nimble=0.4, manual=9)
    manual_low = await item(db, age_days=5, nimble=0.6, manual=2)
    plain = [await item(db, age_days=5, nimble=0.3) for _ in range(3)]
    disliked = await item(db, age_days=5, nimble=0.5)
    await item(db, age_days=0.5, nimble=0.9)          # te vers: Han heeft het nog niet gezien
    await item(db, age_days=40, nimble=0.9)           # buiten het venster
    no_nimble = await item(db, age_days=5)
    for item_id in [liked, pinned, later_then_archived, queued, manual_high, manual_low, *plain, disliked, no_nimble]:
        await shadow(db, item_id, "qwen-kwaliteit", 0.9 if item_id in (liked, pinned, manual_high) else 0.2)
    async with db() as session:
        await session.exec(sql("INSERT INTO lessons (item_id, rating) VALUES (CAST(:a AS uuid), 1), "
                               "(CAST(:b AS uuid), -1), (CAST(:c AS uuid), NULL)")
                           .bindparams(a=liked, b=disliked, c=plain[0]))
        await session.exec(sql("INSERT INTO feed_events (item_id, event_type) VALUES (CAST(:a AS uuid), 'later'), "
                               "(CAST(:b AS uuid), 'archived')").bindparams(a=later_then_archived, b=plain[1]))
        await session.exec(sql("INSERT INTO reading_queue (user_id, item_id) VALUES (CAST(:u AS uuid), CAST(:i AS uuid))")
                           .bindparams(u=USER, i=queued))
        await session.commit()
        report = await ss.report(session, days=28, settle_days=2, bootstrap_n=0)

    assert report["items"] == 11 and report["complete"] == 10
    assert report["coverage"] == {"nimble": 10, "qwen-kwaliteit": 11}
    assert report["signals"]["duim"]["positives"] == 1
    assert report["signals"]["bewaard"]["positives"] == 3           # vastgepind, ooit bewaard, wachtrij
    assert report["signals"]["gewaardeerd"]["positives"] == 5       # plus de handmatige 9
    assert report["manual"]["n"] == 2
    assert report["manual"]["by_scorer"] == {"nimble": None, "qwen-kwaliteit": None, "lengte": None}
    assert set(report["kinds"]) == {"article", "podcast"}
    assert report["scorers"] == ["nimble", "qwen-kwaliteit", "lengte"]
    assert report["days"] == 28 and report["baseline"] == "nimble"
