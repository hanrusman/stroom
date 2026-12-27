"""DB-tests voor de dagplanner (services/podcast_plan.py) en de twee
ondertekende routes, tegen een echte Postgres. ntfy is gemockt."""
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from xml.etree import ElementTree as ET

import asyncpg
import pytest
from fastapi import BackgroundTasks, HTTPException, Request
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from routers import podcast_daily as routes
from services import podcast_daily as pd
from services import podcast_page as page
from services import podcast_plan as plan

pytestmark = pytest.mark.db
SCHEMA = "podcast_plan_test"
# Alleen de kolommen die de lessenpagina gebruikt, met de echte typen.
TABLES = """
CREATE TYPE content_kind AS ENUM ('youtube', 'rss', 'podcast');
CREATE TYPE item_format AS ENUM ('article', 'podcast', 'video', 'short');
CREATE TYPE item_status AS ENUM ('new', 'archived');
CREATE TYPE processing_status AS ENUM ('pending', 'summarize_queued', 'ready');
CREATE TABLE sources(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), kind content_kind NOT NULL, name text NOT NULL,
    url text NOT NULL, active boolean NOT NULL DEFAULT true, created_at timestamptz DEFAULT now());
CREATE TABLE items(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), source_id uuid NOT NULL REFERENCES sources(id),
    external_id text NOT NULL, type content_kind NOT NULL, format item_format, title text NOT NULL, author text,
    media_url text, published_at timestamptz, duration_seconds int, transcript text, summary text, summary_model text,
    summary_generated_at timestamptz, processing_status processing_status NOT NULL DEFAULT 'pending',
    status item_status NOT NULL DEFAULT 'new', queued_at timestamptz, UNIQUE (source_id, external_id));
CREATE TABLE lessons(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), item_id uuid NOT NULL REFERENCES items(id),
    idx int NOT NULL, title text NOT NULL, body text NOT NULL, rating smallint, UNIQUE (item_id, idx));
"""
TODAY = date(2026, 12, 25)
TOMORROW = date(2026, 12, 26)


class Ntfy:
    """Onthoudt de meldingen; `ok` bepaalt of versturen lukt."""

    def __init__(self):
        self.sent, self.ok = [], True

    async def __call__(self, client, title, body, **kwargs):
        if self.ok:
            self.sent.append((title, body, kwargs))
        return self.ok


@pytest.fixture
async def db(monkeypatch, tmp_path):
    url = os.environ.get("STROOM_TEST_DB_URL")
    if not url:
        pytest.skip("STROOM_TEST_DB_URL not set")
    conn = await asyncpg.connect(urlunsplit(urlsplit(url)._replace(scheme="postgresql")))
    await conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; CREATE SCHEMA {SCHEMA}; SET search_path TO {SCHEMA};")
    await conn.execute(TABLES)
    for migration in ("033-podcast-episodes.sql", "034-podcast-script.sql", "036-podcast-plan.sql"):
        await conn.execute((Path(__file__).resolve().parents[2] / "schema/migrations" / migration).read_text())
    await conn.close()
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": SCHEMA}})
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setenv("STROOM_INTERNAL_TOKEN", "geheim-token")
    monkeypatch.setenv("PODCAST_DAILY_PUBLIC_URL", "https://stroom.test/api")
    monkeypatch.setenv("NTFY_TOPIC", "onderwerp")
    monkeypatch.setenv("PODCAST_DAILY_MEDIA_DIR", str(tmp_path))
    for name in ("PODCAST_DAILY_ASK_AT", "PODCAST_DAILY_MAKE_AT", "PODCAST_DAILY_DEFAULT_MINUTES", "PODCAST_DAILY_LINK_SECRET"):
        monkeypatch.delenv(name, raising=False)
    ntfy = Ntfy()
    monkeypatch.setattr(plan, "notify", ntfy)
    maker.ntfy = ntfy
    yield maker
    await engine.dispose()


def req(range_header=None, method="GET"):
    headers = [(b"range", range_header.encode())] if range_header else []
    return Request({"type": "http", "method": method, "headers": headers, "path": "/", "query_string": b""})


async def content(response):
    return b"".join([part async for part in response.body_iterator])


async def episode(db, day):
    async with db() as session:
        row = (await session.execute(sql(
            "SELECT id, minutes, status, asked_at, chosen_at, announced_at, queued_at FROM podcast_episodes WHERE day=:d"),
            {"d": day})).mappings().first()
        return dict(row) if row else None


async def put(db, day, status="planned", minutes=15, **extra):
    columns = {"day": day, "status": status, "minutes": minutes, **extra}
    names = ", ".join(columns)
    async with db() as session:
        await session.execute(sql(f"INSERT INTO podcast_episodes(id, model, {names}) "
                                  f"VALUES (gen_random_uuid(), 'm', {', '.join(':' + n for n in columns)})"), columns)
        await session.commit()


async def test_evening_question_plans_tomorrow_with_the_default(db):
    assert await plan.ask(db, None, TODAY) == "gevraagd"
    row = await episode(db, TOMORROW)
    assert (row["minutes"], row["status"]) == (15, "planned") and row["asked_at"] and row["chosen_at"] is None
    title, body, extra = db.ntfy.sent[0]
    assert title == "Dagpodcast morgen: hoe lang?"
    assert "zaterdag 26 december" in body and "een kwartier" in body
    assert [label for label, _ in extra["actions"]] == ["Kwartier", "Half uur", "Uur"]
    assert extra["actions"][2][1] == plan.choice_url(TOMORROW, 60)
    # Een tweede ronde vraagt niet nog eens.
    assert await plan.ask(db, None, TODAY) == "bestond al" and len(db.ntfy.sent) == 1


async def test_failed_notification_is_retried_next_round(db):
    db.ntfy.ok = False
    assert await plan.ask(db, None, TODAY) == "melding mislukt"
    assert await episode(db, TOMORROW) is None
    db.ntfy.ok = True
    assert await plan.ask(db, None, TODAY) == "gevraagd" and len(db.ntfy.sent) == 1


async def test_a_day_planned_by_hand_is_not_asked_about(db):
    await put(db, TOMORROW, minutes=60)
    assert await plan.ask(db, None, TODAY) == "bestond al"
    row = await episode(db, TOMORROW)
    assert row["minutes"] == 60 and row["asked_at"] and db.ntfy.sent == []


async def test_without_a_public_url_the_day_is_planned_silently(db, monkeypatch):
    monkeypatch.delenv("PODCAST_DAILY_PUBLIC_URL")
    assert await plan.ask(db, None, TODAY) == "gepland zonder vraag"
    assert (await episode(db, TOMORROW))["minutes"] == 15 and db.ntfy.sent == []


async def test_choice_changes_the_length_until_the_episode_is_being_made(db):
    await plan.ask(db, None, TODAY)
    async with db() as session:
        assert await plan.choose(session, TOMORROW, 30) == 30
    row = await episode(db, TOMORROW)
    assert row["minutes"] == 30 and row["chosen_at"]
    assert await plan.start(db, TOMORROW) == 30
    async with db() as session:
        assert await plan.choose(session, TOMORROW, 60) is None        # te laat
    assert (await episode(db, TOMORROW))["minutes"] == 30


async def test_choice_before_the_row_exists_creates_it(db):
    async with db() as session:
        assert await plan.choose(session, TOMORROW, 60) == 60
    assert (await episode(db, TOMORROW))["status"] == "planned"


async def test_start_hands_the_day_to_the_script_worker_once(db):
    await put(db, TODAY, minutes=30)
    assert await plan.start(db, TODAY) == 30
    row = await episode(db, TODAY)
    assert row["status"] == "scripting" and row["queued_at"]
    assert await plan.start(db, TODAY) is None                         # loopt al


async def test_start_without_a_planned_day_uses_the_default(db):
    assert await plan.start(db, TODAY) == 15
    assert (await episode(db, TODAY))["status"] == "scripting"


async def test_start_leaves_a_finished_or_failed_day_alone(db):
    await put(db, TODAY, status="failed", message="stuk")
    assert await plan.start(db, TODAY) is None
    assert (await episode(db, TODAY))["status"] == "failed"


async def test_ready_episode_is_announced_once_with_a_listen_link(db):
    await put(db, TODAY, status="ready", script="A: hallo", title="Meta en de bril", audio_seconds=905)
    assert await plan.announce(db, None, TODAY) == "ready"
    title, body, extra = db.ntfy.sent[0]
    assert title == "Je dagpodcast staat klaar" and body == "Meta en de bril, 15 minuten. Tik om te luisteren."
    assert extra["click"] == plan.audio_url(TODAY)
    assert await plan.announce(db, None, TODAY) is None and len(db.ntfy.sent) == 1


async def test_failed_episode_is_reported_and_unsent_reports_are_retried(db):
    await put(db, TODAY, status="failed", message="Te weinig materiaal voor een uur.")
    db.ntfy.ok = False
    assert await plan.announce(db, None, TODAY) is None
    assert (await episode(db, TODAY))["announced_at"] is None
    db.ntfy.ok = True
    assert await plan.announce(db, None, TODAY) == "failed"
    assert db.ntfy.sent[0][:2] == ("Dagpodcast mislukt", "Te weinig materiaal voor een uur.")


@pytest.mark.parametrize("clock, asked, started", [
    ("19:59", False, False), ("20:00", True, False), ("23:59", True, False),
    ("05:29", False, False), ("05:30", False, True), ("11:29", False, True), ("11:30", False, False),
])
async def test_tick_follows_the_clock(db, clock, asked, started):
    hour, minute = map(int, clock.split(":"))
    done = await plan.tick(db, None, datetime(2026, 12, 25, hour, minute))
    assert ("ask" in done) == asked and ("start" in done) == started
    assert (await episode(db, TOMORROW) is not None) == asked
    assert (await episode(db, TODAY) is not None) == started


async def test_button_link_sets_the_length_and_confirms(db, monkeypatch):
    monkeypatch.setattr(plan, "now", lambda: datetime(2026, 12, 25, 20, 5))
    await plan.ask(db, None, TODAY)

    class Request:
        class app:
            class state:
                http_client = object()

    background = BackgroundTasks()
    async with db() as session:
        result = await routes.choose_link(TOMORROW, 30, Request, background, sig=plan.sign(TOMORROW, 30), session=session)
    assert result == {"day": "2026-12-26", "minutes": 30} and (await episode(db, TOMORROW))["minutes"] == 30
    await background()
    assert db.ntfy.sent[-1][:2] == ("Dagpodcast: lengte gekozen", "Zaterdag 26 december wordt het een half uur.")


async def test_button_link_refuses_wrong_signature_old_day_and_late_choice(db, monkeypatch):
    monkeypatch.setattr(plan, "now", lambda: datetime(2026, 12, 25, 20, 5))

    async def call(day, minutes, sig):
        async with db() as session:
            return await routes.choose_link(day, minutes, None, BackgroundTasks(), sig=sig, session=session)

    for day, minutes, sig, status in [
        (TOMORROW, 30, plan.sign(TOMORROW, 60), 403),                       # handtekening van een andere knop
        (TOMORROW, 45, plan.sign(TOMORROW, 45), 403),                       # geen bestaande lengte
        (TODAY - timedelta(days=1), 30, plan.sign(TODAY - timedelta(days=1), 30), 410),
        (TODAY + timedelta(days=9), 30, plan.sign(TODAY + timedelta(days=9), 30), 410),
    ]:
        with pytest.raises(HTTPException) as error:
            await call(day, minutes, sig)
        assert error.value.status_code == status
    assert await episode(db, TOMORROW) is None
    await put(db, TOMORROW, status="scripting")
    with pytest.raises(HTTPException) as error:
        await call(TOMORROW, 30, plan.sign(TOMORROW, 30))
    assert error.value.status_code == 409


async def test_listen_link_serves_the_audio_of_that_day(db, monkeypatch):
    monkeypatch.setattr(plan, "now", lambda: datetime(2026, 12, 25, 7, 0))
    await put(db, TODAY, status="ready", script="A: hallo")
    job_id = (await episode(db, TODAY))["id"]
    pd.audio_path(job_id).write_bytes(b"mp3")
    async with db() as session:
        response = await routes.listen_link(TODAY, req(), sig=plan.sign(TODAY, "audio"), session=session)
        assert await content(response) == b"mp3" and response.media_type == "audio/mpeg"
        with pytest.raises(HTTPException) as error:
            await routes.listen_link(TODAY, req(), sig=plan.sign(TODAY, 30), session=session)
        assert error.value.status_code == 403
        with pytest.raises(HTTPException) as error:
            await routes.listen_link(TODAY - timedelta(days=3), req(), sig=plan.sign(TODAY - timedelta(days=3), "audio"), session=session)
        assert error.value.status_code == 404                  # geldige link, geen aflevering
        # Maanden later werkt dezelfde link nog; de dag ervoor nog niet.
        monkeypatch.setattr(plan, "now", lambda: datetime(2027, 6, 1, 7, 0))
        assert await content(await routes.listen_link(TODAY, req(), sig=plan.sign(TODAY, "audio"), session=session)) == b"mp3"
        monkeypatch.setattr(plan, "now", lambda: datetime(2026, 12, 24, 7, 0))
        with pytest.raises(HTTPException) as error:
            await routes.listen_link(TODAY, req(), sig=plan.sign(TODAY, "audio"), session=session)
        assert error.value.status_code == 404


async def test_audio_comes_in_parts_for_podcast_apps(tmp_path):
    path = tmp_path / "a.mp3"
    path.write_bytes(bytes(range(100)))
    for header, status, expected, where in [
        (None, 200, bytes(range(100)), None), ("bytes=0-1", 206, b"\x00\x01", "bytes 0-1/100"),
        ("bytes=90-", 206, bytes(range(90, 100)), "bytes 90-99/100"), ("bytes=-5", 206, bytes(range(95, 100)), "bytes 95-99/100"),
        ("bytes=50-999", 206, bytes(range(50, 100)), "bytes 50-99/100"),
        ("bytes=9-3", 200, bytes(range(100)), None), ("bytes=0-1,5-6", 200, bytes(range(100)), None), ("bytes=-", 200, bytes(range(100)), None),
    ]:
        response = routes.audio_response(path, req(header), "a.mp3")
        assert (response.status_code, await content(response)) == (status, expected), header
        assert response.headers.get("content-range") == where and response.headers["content-length"] == str(len(expected))
    for header in ("bytes=100-", "bytes=-0"):
        assert routes.audio_response(path, req(header), "a.mp3").status_code == 416
    head = routes.audio_response(path, req(method="HEAD"), "a.mp3")
    assert head.body == b"" and head.headers["content-length"] == "100" and head.headers["accept-ranges"] == "bytes"


async def test_feed_lists_what_can_still_be_played(db, monkeypatch):
    monkeypatch.setattr(plan, "now", lambda: datetime(2026, 12, 25, 7, 0))
    meta = {"blocks": [{"title": "Kaas & brood <b>", "sources": ["Bron: Titel\x07"]}]}
    for day, status in ((TODAY, "ready"), (TODAY - timedelta(days=1), "failed"), (TODAY - timedelta(days=2), "ready"),
                        (TODAY - timedelta(days=3), "ready"), (TODAY - timedelta(days=15), "ready")):
        await put(db, day, status=status, script="A: hallo", title="Kaas & brood", audio_seconds=612.4,
                  finished_at=datetime.fromisoformat("2026-12-25T05:40:00+00:00"))
        if day != TODAY - timedelta(days=3):                       # van die dag is het bestand weg
            pd.audio_path((await episode(db, day))["id"]).write_bytes(b"mp3")
    async with db() as session:
        await session.execute(sql("UPDATE podcast_episodes SET script_meta=CAST(:m AS jsonb) WHERE day=:d"), {"m": json.dumps(meta), "d": TODAY})
        await session.commit()
        response = await routes.feed_link(sig=plan.sign_feed(), session=session)
        for wrong in ("", "é", plan.sign(TODAY, "audio")):
            with pytest.raises(HTTPException) as error:
                await routes.feed_link(sig=wrong, session=session)
            assert error.value.status_code == 403
    assert response.media_type == "application/rss+xml"
    channel = ET.fromstring(response.body).find("channel")
    itunes = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
    assert channel.findtext(itunes + "block") == "Yes"
    items = channel.findall("item")
    assert [i.findtext("title") for i in items] == ["Kaas & brood (vrijdag 25 december)", "Kaas & brood (woensdag 23 december)",
                                                    "Kaas & brood (donderdag 10 december)"]
    first = items[0]
    assert first.findtext("description") == "<p><b>Kaas &amp; brood &lt;b&gt;</b></p><ul><li>Bron: Titel</li></ul>" and first.findtext(itunes + "duration") == "612"
    assert first.findtext("pubDate") == "Fri, 25 Dec 2026 05:40:00 +0000"
    assert first.find("enclosure").attrib == {"url": plan.audio_url(TODAY), "length": "3", "type": "audio/mpeg"}
    assert (await routes.feed_address())["url"] == plan.feed_url() == f"https://stroom.test/api/podcast-daily/link/feed.xml?sig={plan.sign_feed()}"
    monkeypatch.delenv("PODCAST_DAILY_PUBLIC_URL")
    with pytest.raises(HTTPException) as error:
        await routes.feed_address()
    assert error.value.status_code == 503


async def set_meta(db, day, meta):
    async with db() as session:
        await session.execute(sql("UPDATE podcast_episodes SET script_meta=CAST(:m AS jsonb) WHERE day=:d"),
                              {"m": json.dumps(meta), "d": day})
        await session.commit()


async def feed_item(db):
    async with db() as session:
        response = await routes.feed_link(sig=plan.sign_feed(), session=session)
    return ET.fromstring(response.body).find("channel/item")


async def test_handmade_episode_gets_a_lessons_page_and_shownotes(db, monkeypatch):
    monkeypatch.setattr(plan, "now", lambda: datetime(2026, 12, 25, 7, 0))
    await put(db, TODAY, status="ready", script="A: hallo", title="Wie bepaalt de tijd?", audio_seconds=2712.4)
    job_id = str((await episode(db, TODAY))["id"])
    pd.audio_path(job_id).write_bytes(b"mp3")
    meta = {"origin": "handmatig", "intro": "Over klokken & macht.", "summary": "Een *eigen* samenvatting.",
            "lessons": [{"title": "Tijd is een afspraak", "body": "Laboratoria leggen hem samen vast."}],
            "blocks": [{"title": "Parijs", "start": 65, "sources": ["BIPM", "Boek"], "links": ["https://example.org/a?b=1&c=2"]},
                       {"title": "Slot", "start": 3700}]}
    await set_meta(db, TODAY, meta)
    assert await page.publish(db, job_id)
    async with db() as session:
        row = (await session.execute(sql("""
            SELECT i.*, i.processing_status::text AS state, i.status::text AS shelf, s.active, s.name AS source
            FROM items i JOIN sources s ON s.id=i.source_id"""))).mappings().one()
        assert (str(row["id"]), row["state"], row["shelf"], row["active"], row["source"]) == (
            job_id, "ready", "archived", False, page.SOURCE_NAME)
        assert (row["summary"], row["transcript"], row["duration_seconds"]) == ("Een *eigen* samenvatting.", "A: hallo", 2712)
        assert row["media_url"] == f"https://stroom.test/api/podcast-daily/{job_id}/audio"      # zonder handtekening
        await session.execute(sql("UPDATE lessons SET rating=1"))
        await session.commit()
    meta["lessons"][0]["body"] = "Beter gezegd."
    await set_meta(db, TODAY, meta)
    assert await page.publish(db, job_id)                       # verversen: geen dubbele, waardering blijft
    async with db() as session:
        assert [tuple(r) for r in await session.execute(sql("SELECT idx, body, rating FROM lessons"))] == [(1, "Beter gezegd.", 1)]
        assert (await session.execute(sql("SELECT count(*) FROM sources"))).scalar() == 1
    entry = await feed_item(db)
    assert entry.findtext("title") == "Wie bepaalt de tijd?"
    assert entry.findtext("description") == (
        "<p>Over klokken &amp; macht.</p>"
        f'<p><a href="https://stroom.test/?item={job_id}">Lessen bekijken en bewaren in Stroom</a></p>'
        "<ul><li>Tijd is een afspraak</li></ul>"
        '<p><b>1:05 Parijs</b></p><ul><li><a href="https://example.org/a?b=1&amp;c=2">BIPM</a></li><li>Boek</li></ul>'
        "<p><b>1:01:40 Slot</b></p>")


async def test_daily_episode_goes_through_the_summary_queue_and_links_its_sources(db, monkeypatch):
    monkeypatch.setattr(plan, "now", lambda: datetime(2026, 12, 25, 7, 0))
    await put(db, TODAY, status="ready", script="A: hallo", title="Nieuws")
    job_id = str((await episode(db, TODAY))["id"])
    pd.audio_path(job_id).write_bytes(b"mp3")
    async with db() as session:
        source = (await session.execute(sql("INSERT INTO sources(kind, name, url) VALUES ('rss', 'Wired', 'x') RETURNING id"))).scalar()
        ids = [str((await session.execute(sql("""
            INSERT INTO items(source_id, external_id, type, title, media_url) VALUES (:s, :u, 'rss', 'Stuk', :u) RETURNING id
        """), {"s": source, "u": url})).scalar()) for url in ("https://wired.test/1", "javascript:alert(1)")]
        await session.commit()
    await set_meta(db, TODAY, {"blocks": [{"title": "Chips", "sources": ["Wired: Een", "Wired: Twee"], "item_ids": ids}]})
    assert await page.publish(db, job_id)
    async with db() as session:
        found = (await session.execute(sql("SELECT processing_status::text, queued_at FROM items WHERE id::text=:i"), {"i": job_id})).one()
        assert found[0] == "summarize_queued" and found[1]
        await session.execute(sql("UPDATE items SET summary=:s, processing_status='ready' WHERE id::text=:i"), {
            "i": job_id, "s": "## Kern\n\n- punt\n\nEen **gewone** alinea met ruim genoeg woorden om als inleiding van de aflevering te dienen."})
        await session.commit()
    assert await page.publish(db, job_id)
    async with db() as session:                                 # nog eens publiceren wist de samenvatting niet
        assert (await session.execute(sql("SELECT processing_status::text FROM items WHERE id::text=:i"), {"i": job_id})).scalar() == "ready"
    notes = (await feed_item(db)).findtext("description")
    assert notes.startswith("<p>Een gewone alinea met ruim genoeg") and f"/?item={job_id}" in notes
    assert '<a href="https://wired.test/1">Wired: Een</a>' in notes and "<li>Wired: Twee</li>" in notes and "javascript" not in notes


async def test_page_only_for_finished_episodes_and_never_breaks_a_recording(db, monkeypatch):
    await put(db, TODAY, status="scripting")
    job_id = (await episode(db, TODAY))["id"]
    assert not await page.publish(db, job_id)

    async def broken(*args):
        raise RuntimeError("stuk")

    monkeypatch.setattr(page, "publish", broken)
    await pd.publish_page(db, job_id)


def test_feed_and_listener_routes_are_not_swallowed_by_the_id_route():
    paths = [route.path for route in routes.router.routes]
    for path in ("/podcast-daily/feed", "/podcast-daily/listener"):
        assert paths.index(path) < paths.index("/podcast-daily/{job_id}")


async def test_feed_over_http_without_login_details(db, monkeypatch):
    import httpx
    from fastapi import FastAPI

    from core.db import get_async_session

    monkeypatch.setattr(plan, "now", lambda: datetime(2026, 12, 25, 7, 0))
    await put(db, TODAY, status="ready", script="A: hallo")
    pd.audio_path((await episode(db, TODAY))["id"]).write_bytes(b"0123456789")
    app = FastAPI()
    app.include_router(routes.router)

    async def session():
        async with db() as opened:
            yield opened

    app.dependency_overrides[get_async_session] = session
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://stroom.test") as client:
        path = lambda url: url.removeprefix("https://stroom.test/api")
        feed = await client.get(path(plan.feed_url()))
        assert feed.status_code == 200 and (await client.head(path(plan.feed_url()))).status_code == 200
        image = ET.fromstring(feed.content).find("channel/{http://www.itunes.com/dtds/podcast-1.0.dtd}image").attrib["href"]
        logo = await client.get(path(image))
        assert (logo.status_code, logo.headers["content-type"], logo.content[:2]) == (200, "image/jpeg", b"\xff\xd8")
        audio = path(ET.fromstring(feed.content).find("channel/item/enclosure").attrib["url"])
        part = await client.get(audio, headers={"Range": "bytes=2-4"})
        assert (part.status_code, part.content, part.headers["content-range"]) == (206, b"234", "bytes 2-4/10")
        head = await client.head(audio)
        assert (head.status_code, head.headers["content-length"]) == (200, "10")
