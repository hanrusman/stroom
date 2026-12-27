"""Elke aflevering van de dagpodcast als gewoon item in Stroom.

De shownotes linken ernaar (`/?item=<id>`): samenvatting, lessen om te bewaren, het
script en de vragenknop bestaan daar al. Het item heeft hetzelfde id als de aflevering.
De bron staat uit en het item is gearchiveerd, dus het duikt niet op in de lijsten en
nooit in het materiaal voor een volgende aflevering.
"""
import json

from sqlalchemy import text as sql

from services import podcast_plan as planner

SOURCE_NAME = "Stroom Dagpodcast"
SOURCE_URL = "stroom://dagpodcast"

# De gewone lessenopdracht vraagt om "bruikbare" lessen en krijgt dan aansporingen. Hier: het inzicht zelf.
LESSONS_SYSTEM = """Je schrijft op wat er te leren viel uit een aflevering van een Nederlandse podcast, voor een volwassen
luisteraar die de aflevering heeft gehoord en over een half jaar wil teruglezen wat het inzicht was.

Per les:
- title: het inzicht zelf als gewone, volledige zin van vijf tot tien woorden. Geen gebiedende wijs, geen kreet.
- body: twee of drie zinnen. Vertel wat er gebeurde of werd gevonden en waarom dat zo werkt, met het feit uit de
  aflevering dat het draagt. Schrijf voluit, zodat het los van de aflevering te begrijpen is.

Regels:
- Beschrijf, adviseer niet. Nergens een opdracht of raad aan de lezer: geen "controleer", "vraag", "zorg dat",
  "let op", "je moet", "dus altijd", en geen moraal aan het eind.
- Alleen wat in de aflevering staat. Is iets daar een mening of bewering van iemand, schrijf dan van wie.
- Neem namen, bedragen en juridische woorden precies over: aansprakelijk is iets anders dan schuldig. Wat nog
  niet vaststaat, staat ook hier niet vast. Leg geen verband dat de aflevering zelf niet legt.
- Schrijf getallen boven de tien als cijfers, ook als ze in de tekst zijn uitgeschreven.
- Gewoon, vloeiend Nederlands. Geen Engelse woorden waar een Nederlands woord bestaat, geen gedachtestreepjes,
  geen "niet dit, maar dat".
- Elk verhaal in de aflevering levert één of twee lessen op, samen hooguit zes. Sla over wat alleen nieuws is en
  geen inzicht geeft. Liever drie goede dan zes.

Antwoord met strikt JSON: {"lessons": [{"title": "…", "body": "…"}]}"""
# Een uur is ongeveer 55.000 tekens; de standaardgrens zou na twintig minuten afkappen.
LESSONS = {"system": LESSONS_SYSTEM, "model": "cloud-kimi", "max_chars": 70_000}


def meta_of(value):
    return (json.loads(value) if isinstance(value, str) else value) or {}


def page_url(episode_id):
    base = planner.public_url().removesuffix("/api")
    return f"{base}/?item={episode_id}" if base else ""


async def _source_id(session):
    await session.execute(sql("SELECT pg_advisory_xact_lock(hashtext('stroom-dagpodcast-bron'))"))
    query = sql("SELECT id FROM sources WHERE url=:url ORDER BY created_at LIMIT 1")
    found = (await session.execute(query, {"url": SOURCE_URL})).scalar()
    return found or (await session.execute(sql("""
        INSERT INTO sources(kind, name, url, active) VALUES ('podcast', :name, :url, false) RETURNING id
    """), {"name": SOURCE_NAME, "url": SOURCE_URL})).scalar_one()


async def publish(session_maker, episode_id):
    """Zet of ververs de pagina van een opgenomen aflevering.

    Staan `summary` en `lessons` in script_meta, dan komen die op de pagina. Anders gaat
    het item in de gewone samenvatrij, die daarna ook de lessen maakt. Een waardering
    die al aan een les hangt, blijft staan.
    """
    async with session_maker() as session:
        row = (await session.execute(sql("""
            SELECT id, day, title, script, script_meta, audio_seconds, finished_at FROM podcast_episodes
            WHERE id=CAST(:id AS uuid) AND status='ready' AND script IS NOT NULL
        """), {"id": str(episode_id)})).mappings().first()
        if not row:
            return False
        meta = meta_of(row["script_meta"])
        summary = (meta.get("summary") or "").strip() or None
        base = planner.public_url()
        await session.execute(sql("""
            INSERT INTO items(id, source_id, external_id, type, format, title, author, media_url, published_at,
                              duration_seconds, transcript, summary, summary_model, summary_generated_at,
                              processing_status, status, queued_at)
            VALUES (CAST(:id AS uuid), :source, :id, 'podcast', 'podcast', :title, 'Stroom', :media, :published,
                    :seconds, :script, CAST(:summary AS text), CASE WHEN :ready THEN 'handmatig' END,
                    CASE WHEN :ready THEN now() END,
                    CAST(CASE WHEN :ready THEN 'ready' ELSE 'summarize_queued' END AS processing_status),
                    'archived', CASE WHEN :ready THEN NULL ELSE now() END)
            ON CONFLICT (id) DO UPDATE SET title=EXCLUDED.title, transcript=EXCLUDED.transcript,
                media_url=EXCLUDED.media_url, duration_seconds=EXCLUDED.duration_seconds,
                summary=COALESCE(EXCLUDED.summary, items.summary),
                processing_status=CASE WHEN EXCLUDED.summary IS NULL AND items.summary IS NOT NULL
                    THEN items.processing_status ELSE EXCLUDED.processing_status END
        """), {"id": str(row["id"]), "source": await _source_id(session), "title": row["title"] or "Dagpodcast",
               "media": f"{base}/podcast-daily/{row['id']}/audio" if base else None,
               "published": row["finished_at"], "seconds": round(row["audio_seconds"] or 0) or None,
               "script": row["script"], "summary": summary, "ready": summary is not None})
        for index, lesson in enumerate(meta.get("lessons") or [], 1):
            await session.execute(sql("""
                INSERT INTO lessons(item_id, idx, title, body) VALUES (CAST(:id AS uuid), :index, :title, :body)
                ON CONFLICT (item_id, idx) DO UPDATE SET title=EXCLUDED.title, body=EXCLUDED.body
            """), {"id": str(row["id"]), "index": index, "title": lesson["title"], "body": lesson["body"]})
        await session.commit()
    return True


async def extras(session, rows):
    """Wat de shownotes nodig hebben naast de aflevering zelf: links van bronnen, samenvattingen en lessen."""
    episodes = [str(row["id"]) for row in rows]
    sources = sorted({str(item) for row in rows for block in meta_of(row["script_meta"]).get("blocks") or []
                      for item in block.get("item_ids") or []})
    links = (await session.execute(sql(
        "SELECT id::text, media_url FROM items WHERE id::text = ANY(:ids) AND media_url LIKE 'http%'"
    ), {"ids": sources})).all()
    pages = (await session.execute(sql(
        "SELECT id::text, summary FROM items WHERE id::text = ANY(:ids)"), {"ids": episodes})).all()
    lessons = (await session.execute(sql(
        "SELECT item_id::text, title FROM lessons WHERE item_id::text = ANY(:ids) ORDER BY item_id, idx"
    ), {"ids": episodes})).all()
    titles = {}
    for episode, title in lessons:
        titles.setdefault(episode, []).append(title)
    return {"links": dict(map(tuple, links)), "summaries": dict(map(tuple, pages)), "lessons": titles}
