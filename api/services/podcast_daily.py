"""Dagpodcast: een script met een of twee sprekers opnemen via Gemini TTS.

Zelfde aanpak als `render_gemini.py` van Uitzoeklab: de Interactions API, stukken
van hooguit 450 woorden, per stuk een cachebestand. Een onderbroken opname gaat
daardoor verder waar hij was en betaalt geen stuk twee keer.

Geen GPU en geen lokaal model: het enige wat hier schaars is, is Googles daglimiet
op TTS-verzoeken. Die wordt gedeeld met Uitzoeklab, dus Stroom houdt zich aan een
eigen dagmaximum (`PODCAST_DAILY_MAX_REQUESTS`).
"""
import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from sqlalchemy import text as sql

log = logging.getLogger(__name__)

API_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
RENDER_LOCK = 73102404
QUEUE_LOCK = 73102405
SAMPLE_RATE = 24000                 # vast formaat van Gemini TTS: 24 kHz, mono, 16 bit
BYTES_PER_SECOND = SAMPLE_RATE * 2
GAP_SECONDS = 0.35                  # stilte tussen twee stukken
# Het model geeft hooguit 16.384 audiotokens (~10,9 min) per verzoek. 450 woorden
# is ~2,5 min; korte stukken houden bovendien de stemmen stabieler.
CHUNK_WORDS = 450
MAX_SCRIPT_CHARS = 120_000
MAX_SCRIPT_WORDS = 14_000           # een uur is ongeveer 10.800 woorden
MAX_WAITING = 3
TEMPO_RANGE = (120, 235)            # woorden per minuut; daarbuiten is een opname verdacht
TEMPO_MIN_WORDS = 40                # onder dit aantal zegt het tempo te weinig
AUDIO_TOKENS_PER_SECOND = 25
USD_PER_M_AUDIO_TOKENS = {"gemini-3.8-flash-tts": 9.0, "gemini-3.8-flash-lite-tts": 6.0}
DEFAULT_MODEL = "gemini-3.8-flash-tts"
# Nederlandstalige bibliotheekstemmen van volwassen leeftijd. De lijst met alle stemmen geeft
# GET /v1beta/voices?languageCode=nl-NL; Leda en Puck (Uitzoeklab) klinken te jong voor deze podcast.
DEFAULT_VOICES = "nl-nl-techagent-5,nl-nl-storyteller-2"
ATTEMPTS = 5
RETRY_BASE_SECONDS = 10.0
PAUSE_AFTER_LIMIT_SECONDS = 1800.0
VOICE_PATTERN = re.compile(r"^[A-Za-z0-9-]{2,40}$")
COLUMNS = """id, day, minutes, title, status, voices, model, message, words, chunks_total,
    chunks_done, requests, audio_seconds, audio_bytes, cost_usd, created_at, queued_at,
    started_at, finished_at, script_model, auto_record"""

_paused_until = 0.0


class DailyLimit(Exception):
    """Googles daglimiet of het eigen dagmaximum is bereikt; later verder."""


class RenderError(ValueError):
    """De opname kan niet af; de melding is voor de gebruiker."""


def api_key():
    return (os.environ.get("PODCAST_GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY") or "").strip()


def enabled():
    switch = os.environ.get("PODCAST_DAILY_ENABLED", "").strip().lower()
    return switch in ("1", "true", "yes") and bool(api_key())


def media_dir():
    return Path(os.environ.get("PODCAST_DAILY_MEDIA_DIR", "/data/podcast-daily"))


def audio_path(job_id):
    return media_dir() / f"{UUID(str(job_id))}.mp3"


def cache_dir(job_id):
    return media_dir() / "cache" / str(UUID(str(job_id)))


def model_name():
    return os.environ.get("PODCAST_DAILY_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL


def max_requests():
    try:
        return int(os.environ.get("PODCAST_DAILY_MAX_REQUESTS", "40"))
    except ValueError:
        return 40


def word_count(turns):
    return sum(len(spoken.split()) for _, spoken in turns)


def parse_script(script):
    """'Naam: tekst' per regel; lege regels en regels met # tellen niet mee."""
    turns = []
    for number, line in enumerate(script.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        speaker, separator, spoken = line.partition(":")
        speaker, spoken = speaker.strip(), spoken.strip()
        if not separator or not speaker or not spoken or len(speaker) > 30:
            raise ValueError(f"Regel {number}: verwacht 'Naam: tekst'.")
        if len(spoken.split()) > CHUNK_WORDS:
            raise ValueError(f"Regel {number}: een beurt mag hooguit {CHUNK_WORDS} woorden zijn.")
        turns.append((speaker, spoken))
    if not turns:
        raise ValueError("Het script heeft geen regels.")
    speakers = list(dict.fromkeys(speaker for speaker, _ in turns))
    if len(speakers) > 2:
        raise ValueError("Het script heeft meer dan twee sprekers: " + ", ".join(speakers[:5]) + ".")
    if word_count(turns) > MAX_SCRIPT_WORDS:
        raise ValueError(f"Het script is langer dan {MAX_SCRIPT_WORDS} woorden.")
    return turns


def resolve_voices(turns, voices=None):
    """Spreker -> stem. Zonder opgave: de sprekers in volgorde van opkomst."""
    speakers = list(dict.fromkeys(speaker for speaker, _ in turns))
    if voices:
        missing = [speaker for speaker in speakers if speaker not in voices]
        if missing:
            raise ValueError("Geen stem opgegeven voor: " + ", ".join(missing) + ".")
        mapping = {speaker: str(voices[speaker]).strip() for speaker in speakers}
    else:
        defaults = [v.strip() for v in os.environ.get("PODCAST_DAILY_VOICES", DEFAULT_VOICES).split(",") if v.strip()]
        if len(defaults) < len(speakers):
            raise ValueError("PODCAST_DAILY_VOICES heeft te weinig stemmen voor dit script.")
        mapping = dict(zip(speakers, defaults))
    for voice in mapping.values():
        if not VOICE_PATTERN.match(voice):
            raise ValueError(f"Ongeldige stemnaam: {voice[:40]!r}.")
    if len(set(mapping.values())) < len(mapping):
        raise ValueError("Beide sprekers hebben dezelfde stem.")
    return mapping


def speaker_styles(voices):
    """Toonaanwijzing per spreker uit PODCAST_DAILY_STYLES ('eerste spreker|tweede spreker'); leeg = geen."""
    styles = [s.strip() for s in os.environ.get("PODCAST_DAILY_STYLES", "").split("|")]
    return {speaker: style for speaker, style in zip(voices, styles) if style}


def chunk(turns, max_words=CHUNK_WORDS):
    chunks, current, words = [], [], 0
    for turn in turns:
        count = len(turn[1].split())
        if current and words + count > max_words:
            chunks.append(current)
            current, words = [], 0
        current.append(turn)
        words += count
    if current:
        chunks.append(current)
    return chunks


def payload(turns, voices, model, styles=None):
    """Het verzoek zoals `render_gemini.py` het stuurt; die vorm is in productie beproefd.
    `styles` geeft per spreker een toonaanwijzing mee in het veld `style`."""
    styles = styles or {}
    present = [speaker for speaker in voices if any(turn[0] == speaker for turn in turns)]

    def annotation(speaker, labelled):
        meta = {"type": "speech_metadata"}
        if labelled:
            meta["speaker"] = speaker
        if styles.get(speaker):
            meta["style"] = styles[speaker]
        return meta

    if len(present) == 2:
        content = [{"type": "text", "text": spoken, "annotations": [annotation(speaker, True)]}
                   for speaker, spoken in turns]
        speech = {"speakers": [{"speaker": speaker, "voice": voices[speaker]} for speaker in present]}
    else:  # één spreker in dit stuk: het enkelvoudige formaat, zonder sprekerlabel
        content = [{"type": "text", "text": spoken, "annotations": [annotation(speaker, False)]}
                   if styles.get(speaker) else {"type": "text", "text": spoken} for speaker, spoken in turns]
        speech = [{"voice": voices[present[0]]}]
    return {
        "model": model,
        "input": [{"type": "user_input", "content": content}],
        "response_format": {"type": "audio", "mime_type": "audio/l16", "sample_rate": SAMPLE_RATE},
        "generation_config": {"speech_config": speech},
    }


def audio_from(response):
    blocks = [
        part for step in response.get("steps") or [] if step.get("type") == "model_output"
        for part in step.get("content") or [] if part.get("type") == "audio" and part.get("data")
    ]
    if not blocks:
        raise RenderError("Gemini gaf een antwoord zonder audio.")
    try:
        pcm = base64.b64decode(blocks[-1]["data"], validate=True)
    except (ValueError, TypeError):
        raise RenderError("Gemini gaf onleesbare audio terug.") from None
    if pcm[:4] == b"RIFF":          # toch een WAV gekregen: kop van 44 bytes eraf
        pcm = pcm[44:]
    pcm = pcm[: len(pcm) - len(pcm) % 2]
    if len(pcm) < BYTES_PER_SECOND // 2:
        raise RenderError("Gemini gaf een leeg audiofragment terug.")
    return pcm


def usage_tokens(response, seconds):
    usage = response.get("usage") or {}
    try:
        tokens = int(usage.get("total_output_tokens") or usage.get("output_tokens") or 0)
    except (TypeError, ValueError):
        tokens = 0
    return tokens or round(seconds * AUDIO_TOKENS_PER_SECOND)


def cost_usd(tokens, model):
    return tokens / 1e6 * USD_PER_M_AUDIO_TOKENS.get(model, USD_PER_M_AUDIO_TOKENS[DEFAULT_MODEL])


def tempo_distance(words, seconds):
    """0 binnen de band; anders hoeveel woorden per minuut de opname ernaast zit."""
    if words < TEMPO_MIN_WORDS or seconds <= 0:
        return 0.0
    tempo = words / seconds * 60
    return max(TEMPO_RANGE[0] - tempo, tempo - TEMPO_RANGE[1], 0.0)


def _error_detail(response):
    try:
        detail = response.json().get("error", {}).get("message", "")
    except (ValueError, AttributeError):
        detail = ""
    return " ".join(str(detail or response.text).split())[:200]


def _is_daily_limit(response):
    try:
        retry_after = float(response.headers.get("retry-after") or 0)
    except ValueError:
        retry_after = 0.0
    body = response.text.lower()
    return retry_after > 900 or "perday" in body or "per day" in body


async def synthesize(client, body, reserve):
    """Eén stuk opnemen, met herhaling bij 429 en 5xx. `reserve` telt elk verzoek."""
    last = "geen antwoord"
    for attempt in range(ATTEMPTS):
        await reserve()
        wait = min(120.0, RETRY_BASE_SECONDS * 2 ** attempt)
        try:
            # De sleutel gaat in een header, nooit in de URL of het log.
            response = await client.post(API_URL, json=body, headers={"x-goog-api-key": api_key()},
                                         timeout=httpx.Timeout(900, connect=15))
        except httpx.HTTPError as exc:
            last = f"netwerkfout ({type(exc).__name__})"
        else:
            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError:
                    last = "onleesbaar antwoord"
            elif response.status_code == 429 and _is_daily_limit(response):
                raise DailyLimit("De daglimiet van Gemini TTS is bereikt.")
            elif response.status_code in (429, 500, 502, 503, 504):
                last = f"HTTP {response.status_code}"
                try:
                    wait = min(120.0, float(response.headers.get("retry-after") or wait))
                except ValueError:
                    pass
            else:
                raise RenderError(f"Gemini weigerde het verzoek (HTTP {response.status_code}): {_error_detail(response)}")
        if attempt + 1 < ATTEMPTS:
            await asyncio.sleep(wait)
    raise RenderError(f"Gemini gaf na {ATTEMPTS} pogingen geen audio ({last}).")


async def render_chunk(client, turns, voices, model, directory, reserve):
    """Geeft (pad, seconden, betaalde tokens, tempo buiten de band)."""
    body = payload(turns, voices, model, speaker_styles(voices))
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]
    target = directory / f"{digest}.pcm"
    words = word_count(turns)
    if target.is_file() and target.stat().st_size >= BYTES_PER_SECOND // 2:
        seconds = target.stat().st_size / BYTES_PER_SECOND
        return target, seconds, 0, tempo_distance(words, seconds) > 0
    best, tokens = None, 0
    for _ in range(2):              # tempo buiten de band: één herkansing, de beste blijft
        response = await synthesize(client, body, reserve)
        pcm = audio_from(response)
        seconds = len(pcm) / BYTES_PER_SECOND
        tokens += usage_tokens(response, seconds)
        distance = tempo_distance(words, seconds)
        if best is None or distance < best[0]:
            best = (distance, pcm)
        if distance == 0:
            break
    partial = target.with_suffix(".part")
    partial.write_bytes(best[1])
    partial.replace(target)
    return target, len(best[1]) / BYTES_PER_SECOND, tokens, best[0] > 0


def _mp3_options():
    """Vaste bitrate voor spraak in mono. Gemeten bij 24 kHz: 0.4 = 96, 0.6 = 64 en
    0.8 = 40 kbit/s; 1.0 weigert libsndfile, vandaar de bovengrens."""
    level = os.environ.get("PODCAST_DAILY_MP3_LEVEL", "0.6")
    try:
        return {"compression_level": min(0.9, max(0.0, float(level))), "bitrate_mode": "CONSTANT"}
    except ValueError:
        return {}


def assemble(parts, destination):
    """Stukken met stilte ertussen naar één MP3, gestreamd: nooit een uur audio in het geheugen."""
    import numpy as np
    import soundfile as sf

    destination.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(destination.parent).free < 512 * 1024 * 1024:
        raise RenderError("Te weinig vrije ruimte voor het audiobestand.")
    partial = destination.with_suffix(".part")
    gap = np.zeros(int(SAMPLE_RATE * GAP_SECONDS), dtype=np.int16)
    kwargs = {"mode": "w", "samplerate": SAMPLE_RATE, "channels": 1, "format": "MP3", "subtype": "MPEG_LAYER_III"}
    try:
        try:
            output = sf.SoundFile(str(partial), **kwargs, **_mp3_options())
        except (TypeError, RuntimeError):   # oudere soundfile of libsndfile kent de opties niet
            output = sf.SoundFile(str(partial), **kwargs)
        with output:
            for index, part in enumerate(parts):
                if index:
                    output.write(gap)
                with open(part, "rb") as source:
                    while block := source.read(BYTES_PER_SECOND * 30):
                        output.write(np.frombuffer(block, dtype=np.int16))
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)
    return destination.stat().st_size


def _voices(value):
    return json.loads(value) if isinstance(value, str) else dict(value or {})


def public_job(row, with_script=False):
    data = dict(row)
    data["id"] = str(data["id"])
    data["day"] = data["day"].isoformat() if data.get("day") else None
    data["voices"] = _voices(data.get("voices"))
    data["cost_usd"] = float(data["cost_usd"]) if data.get("cost_usd") is not None else None
    for key in ("created_at", "queued_at", "started_at", "finished_at"):
        data[key] = data[key].isoformat() if data.get(key) else None
    data["audio_url"] = f"/api/podcast-daily/{data['id']}/audio" if data["status"] == "ready" else None
    meta = data.pop("script_meta", None)
    if with_script:
        data["script_meta"] = json.loads(meta) if isinstance(meta, str) else meta
    else:
        data.pop("script", None)
    return data


async def usage(session):
    used = (await session.execute(sql("""
        SELECT requests FROM podcast_tts_usage
        WHERE quota_day = (now() AT TIME ZONE 'America/Los_Angeles')::date
    """))).scalar()
    return {"requests_today": int(used or 0), "max_requests": max_requests()}


async def reserve_request(session_maker, job_id):
    """Tel één verzoek, of stop als het eigen dagmaximum bereikt is."""
    limit = max_requests()
    async with session_maker() as session:
        counted = (await session.execute(sql("""
            INSERT INTO podcast_tts_usage(quota_day, requests)
            SELECT (now() AT TIME ZONE 'America/Los_Angeles')::date, 1 WHERE :limit > 0
            ON CONFLICT (quota_day) DO UPDATE SET requests = podcast_tts_usage.requests + 1
            WHERE podcast_tts_usage.requests < :limit
            RETURNING requests
        """), {"limit": limit})).first()
        if not counted:
            await session.rollback()
            raise DailyLimit(f"Het eigen dagmaximum van {limit} verzoeken is bereikt.")
        await session.execute(sql("UPDATE podcast_episodes SET requests = requests + 1 WHERE id=CAST(:id AS uuid)"),
                              {"id": str(job_id)})
        await session.commit()


async def update_job(session_maker, job_id, **fields):
    # Kolomnamen komen alleen uit interne keyword-argumenten.
    async with session_maker() as session:
        assignments = ", ".join(f"{key}=:{key}" for key in fields)
        await session.execute(sql(f"UPDATE podcast_episodes SET {assignments} WHERE id=CAST(:id AS uuid)"),
                              {**fields, "id": str(job_id)})
        await session.commit()


async def render_episode(session_maker, client, job):
    turns = parse_script(job["script"])
    voices = _voices(job["voices"]) or resolve_voices(turns)
    chunks = chunk(turns)
    directory = cache_dir(job["id"])
    directory.mkdir(parents=True, exist_ok=True)

    async def reserve():
        await reserve_request(session_maker, job["id"])

    parts, seconds, off_tempo = [], 0.0, 0
    for index, piece in enumerate(chunks, 1):
        path, length, tokens, suspect = await render_chunk(client, piece, voices, job["model"], directory, reserve)
        parts.append(path)
        seconds += length
        off_tempo += suspect
        async with session_maker() as session:
            await session.execute(sql("""
                UPDATE podcast_episodes SET chunks_done=:done, cost_usd=COALESCE(cost_usd, 0) + :cost
                WHERE id=CAST(:id AS uuid)
            """), {"done": index, "cost": cost_usd(tokens, job["model"]), "id": str(job["id"])})
            await session.execute(sql("""
                UPDATE podcast_tts_usage SET audio_seconds = audio_seconds + :seconds
                WHERE quota_day = (now() AT TIME ZONE 'America/Los_Angeles')::date
            """), {"seconds": length if tokens else 0.0})
            await session.commit()
    size = await asyncio.to_thread(assemble, parts, audio_path(job["id"]))
    shutil.rmtree(directory, ignore_errors=True)
    message = f"Let op: bij {off_tempo} van de {len(chunks)} stukken ligt het tempo buiten de band." if off_tempo else None
    return {"audio_bytes": size, "audio_seconds": round(seconds + GAP_SECONDS * (len(parts) - 1), 1), "message": message}


def render_error(exc):
    if isinstance(exc, ValueError):
        return str(exc)
    if isinstance(exc, OSError):
        return "Het audiobestand kon niet worden geschreven. Controleer de mediamap."
    return "De opname is mislukt. Controleer de serverlogs en probeer opnieuw."


async def publish_page(session_maker, job_id):
    """De lessenpagina is extra: gaat dat mis, dan blijft de opname gewoon goed."""
    from services import podcast_page

    try:
        await podcast_page.publish(session_maker, job_id)
    except Exception:
        log.exception("Lessenpagina voor dagpodcast %s mislukt", job_id)


async def run_next(session_maker, client):
    """Eén opname tegelijk; een DB-transactie houdt het slot vast, ook over replica's heen."""
    global _paused_until
    from datetime import datetime, timezone

    if time.monotonic() < _paused_until:
        return False
    async with session_maker() as lease:
        if not bool((await lease.execute(sql("SELECT pg_try_advisory_xact_lock(:key)"), {"key": RENDER_LOCK})).scalar()):
            return False
        # Wie dit slot heeft, weet dat geen andere opname nog loopt. Een onderbroken
        # opname gaat terug in de rij: de stukken die af waren, staan in de cache.
        async with session_maker() as session:
            await session.execute(sql("""
                UPDATE podcast_episodes SET status='queued', message='Hervat na een herstart.'
                WHERE status='rendering'
            """))
            job = (await session.execute(sql("""
                SELECT * FROM podcast_episodes WHERE status='queued'
                ORDER BY queued_at NULLS FIRST, created_at LIMIT 1
            """))).mappings().first()
            await session.commit()
            if not job:
                return False
            job = dict(job)
        # Voorwaardelijk: de aflevering kan intussen verwijderd of vervangen zijn.
        async with session_maker() as session:
            claimed = (await session.execute(sql("""
                UPDATE podcast_episodes SET status='rendering', message=NULL,
                    started_at=COALESCE(started_at, :now)
                WHERE id=CAST(:id AS uuid) AND status='queued' AND queued_at IS NOT DISTINCT FROM :queued
            """), {"id": str(job["id"]), "now": datetime.now(timezone.utc), "queued": job["queued_at"]})).rowcount
            await session.commit()
        if not claimed:
            return True
        try:
            result = await render_episode(session_maker, client, job)
            await update_job(session_maker, job["id"], status="ready",
                             finished_at=datetime.now(timezone.utc), **result)
            await publish_page(session_maker, job["id"])
        except DailyLimit as exc:
            _paused_until = time.monotonic() + PAUSE_AFTER_LIMIT_SECONDS
            await update_job(session_maker, job["id"], status="queued",
                             message=f"{exc} De opname gaat later vanzelf verder.")
            return False
        except asyncio.CancelledError:
            await update_job(session_maker, job["id"], status="queued", message="Hervat na een herstart.")
            raise
        except Exception as exc:
            log.warning("Dagpodcast %s mislukt (%s)", job["id"], type(exc).__name__)
            await update_job(session_maker, job["id"], status="failed", message=render_error(exc),
                             finished_at=datetime.now(timezone.utc))
        return True


async def worker(session_maker):
    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=2), follow_redirects=False) as client:
        while True:
            try:
                worked = await run_next(session_maker, client)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Dagpodcast-worker faalde; controleer migratie 033 en de mediamap")
                worked = False
            await asyncio.sleep(2 if worked else 30)


async def enqueue(session, script, day=None, minutes=None, title=None, voices=None):
    """Zet een script in de rij. Met `day` vervangt het de aflevering van die dag."""
    from fastapi import HTTPException

    try:
        turns = parse_script(script)
        mapping = resolve_voices(turns, voices)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    await session.execute(sql("SELECT pg_advisory_xact_lock(:key)"), {"key": QUEUE_LOCK})
    existing = None
    if day is not None:
        existing = (await session.execute(sql("SELECT id, status FROM podcast_episodes WHERE day=:day"),
                                          {"day": day})).mappings().first()
    if existing and existing["status"] == "rendering":
        await session.rollback()
        raise HTTPException(409, "De aflevering van deze dag wordt nu opgenomen.")
    waiting = (await session.execute(sql(
        "SELECT count(*) FROM podcast_episodes WHERE status IN ('queued','rendering')"))).scalar()
    if waiting >= MAX_WAITING and not (existing and existing["status"] == "queued"):
        await session.rollback()
        raise HTTPException(429, "Er staan al drie afleveringen klaar of in opname. Wacht tot er één af is.")
    params = {"script": script, "voices": json.dumps(mapping, ensure_ascii=False), "model": model_name(),
              "minutes": minutes, "title": title, "words": word_count(turns), "chunks": len(chunk(turns))}
    if existing:
        row = (await session.execute(sql(f"""
            UPDATE podcast_episodes SET script=:script, voices=CAST(:voices AS jsonb), model=:model,
                minutes=COALESCE(:minutes, minutes), title=COALESCE(:title, title), status='queued',
                message=NULL, words=:words, chunks_total=:chunks, chunks_done=0, requests=0,
                audio_seconds=NULL, audio_bytes=NULL, cost_usd=0, queued_at=now(),
                started_at=NULL, finished_at=NULL, script_model=NULL, script_meta=NULL
            WHERE id=:id RETURNING {COLUMNS}
        """), {**params, "id": existing["id"]})).mappings().one()
    else:
        row = (await session.execute(sql(f"""
            INSERT INTO podcast_episodes(id, day, minutes, title, status, script, voices, model,
                words, chunks_total, cost_usd, queued_at)
            VALUES (CAST(:id AS uuid), :day, :minutes, :title, 'queued', :script, CAST(:voices AS jsonb),
                :model, :words, :chunks, 0, now())
            RETURNING {COLUMNS}
        """), {**params, "id": str(uuid4()), "day": day})).mappings().one()
    await session.commit()
    if existing:
        audio_path(existing["id"]).unlink(missing_ok=True)
    return public_job(row)
