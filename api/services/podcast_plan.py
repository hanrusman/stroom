"""Dagplanner voor de dagpodcast: elke dag een aflevering, zonder dat iemand
de API hoeft aan te roepen.

Om 20:00 vraagt Stroom via ntfy welke lengte de aflevering van morgen krijgt,
met drie knoppen. Elke knop is een ondertekende link naar deze API; de telefoon
roept hem aan zonder in te loggen. Komt er geen antwoord, dan blijft het bij de
standaardlengte van een kwartier. Om 05:30 gaat de dag naar de scriptworker
(services/podcast_script.py), daarna naar de opname (services/podcast_daily.py).
Staat de aflevering klaar, dan volgt een melding met een link naar de audio.

De handtekening is een HMAC over de dag en de keuze, met het interne token als
sleutel (of PODCAST_DAILY_LINK_SECRET). Wie een link onderschept kan hooguit de
lengte van die ene dag kiezen of die ene aflevering afspelen. Kiezen kan tot de
dag zelf, luisteren zolang de aflevering bestaat. De podcastfeed heeft één vast
adres; wie dat heeft, hoort alle afleveringen.

Aan met PODCAST_DAILY_AUTO=1, bovenop PODCAST_DAILY_ENABLED. Zonder
PODCAST_DAILY_PUBLIC_URL of NTFY_TOPIC komt er geen vraag en wordt elke
aflevering een kwartier.
"""
import asyncio
import hashlib
import hmac
import logging
import os
from datetime import date, datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text as sql

from services import podcast_daily as pd
from services import podcast_script as ps

log = logging.getLogger(__name__)

LENGTHS = (15, 30, 60)
LABELS = {15: "Kwartier", 30: "Half uur", 60: "Uur"}
SPOKEN = {15: "een kwartier", 30: "een half uur", 60: "een uur"}
# Tot zo lang na de starttijd begint de planner nog aan de aflevering van vandaag.
# Daarna (bijvoorbeeld na een storing tot in de middag) slaat hij de dag over.
MAKE_WINDOW = timedelta(hours=6)
TICK_SECONDS = 60


def enabled():
    return pd.enabled() and os.environ.get("PODCAST_DAILY_AUTO", "").strip().lower() in ("1", "true", "yes")


def default_minutes():
    try:
        value = int(os.environ.get("PODCAST_DAILY_DEFAULT_MINUTES", "15"))
    except ValueError:
        return 15
    return value if value in LENGTHS else 15


def _clock(name, fallback):
    try:
        hour, minute = os.environ.get(name, "").strip().split(":")
        return time(int(hour), int(minute))
    except ValueError:
        return fallback


def ask_at():
    return _clock("PODCAST_DAILY_ASK_AT", time(20, 0))


def make_at():
    return _clock("PODCAST_DAILY_MAKE_AT", time(5, 30))


def now():
    try:
        return datetime.now(ZoneInfo(os.environ.get("TZ") or "Europe/Amsterdam"))
    except Exception:       # geen tijdzonebestanden in de image: de klok van de container
        return datetime.now().astimezone()


def public_url():
    return os.environ.get("PODCAST_DAILY_PUBLIC_URL", "").strip().rstrip("/")


# --- Ondertekende links ----------------------------------------------------

def _secret() -> str:
    """Eigen sleutel als die er is, zodat de links los van het interne token in
    te trekken zijn; anders het interne token."""
    return (os.environ.get("PODCAST_DAILY_LINK_SECRET") or os.environ.get("STROOM_INTERNAL_TOKEN") or "").strip()


def secret_source() -> str:
    if (os.environ.get("PODCAST_DAILY_LINK_SECRET") or "").strip():
        return "PODCAST_DAILY_LINK_SECRET"
    return "STROOM_INTERNAL_TOKEN" if _secret() else "geen sleutel"


def _hmac(what: str) -> str:
    secret = _secret()
    if not secret:
        return ""
    return hmac.new(secret.encode(), f"podcast-daily:{what}".encode(), hashlib.sha256).hexdigest()[:32]


def _same(expected: str, signature: Optional[str]) -> bool:
    return bool(expected) and hmac.compare_digest(expected.encode(), (signature or "").encode())


def sign(day: date, what) -> str:
    return _hmac(f"{day.isoformat()}:{what}")


def valid(day: date, what, signature: Optional[str]) -> bool:
    return _same(sign(day, what), signature)


def sign_feed() -> str:
    return _hmac("feed")


def valid_feed(signature: Optional[str]) -> bool:
    return _same(sign_feed(), signature)


def choice_url(day: date, minutes: int) -> str:
    return f"{public_url()}/podcast-daily/link/{day.isoformat()}/length/{minutes}?sig={sign(day, minutes)}"


def audio_url(day: date) -> str:
    return f"{public_url()}/podcast-daily/link/{day.isoformat()}/audio.mp3?sig={sign(day, 'audio')}"


def cover_url() -> str:
    """Het logo van de podcast. Zonder handtekening: het beeld is niet geheim."""
    return f"{public_url()}/podcast-daily/link/omslag.jpg"


def feed_url() -> str:
    """Het vaste adres van de podcastfeed; leeg als er geen adres of sleutel is."""
    if not (public_url() and _secret()):
        return ""
    return f"{public_url()}/podcast-daily/link/feed.xml?sig={sign_feed()}"


def can_ask() -> bool:
    return bool(public_url() and _secret() and os.environ.get("NTFY_TOPIC"))


# --- ntfy -------------------------------------------------------------------

async def notify(client: httpx.AsyncClient, title: str, body: str, *, actions=None,
                 click: Optional[str] = None, priority: int = 3, tags: str = "studio_microphone") -> bool:
    """Stuur een melding. De titel gaat als header mee en moet dus ASCII zijn;
    alles met accenten hoort in de tekst."""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return False
    endpoint = (os.environ.get("NTFY_ENDPOINT", "").strip() or "https://ntfy.sh").rstrip("/")
    headers = {"Title": title, "Priority": str(priority), "Tags": tags}
    if actions:
        headers["Actions"] = "; ".join(f"http, {label}, {url}, method=POST, clear=true" for label, url in actions)
    if click:
        headers["Click"] = click
    if os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['NTFY_TOKEN']}"
    try:
        response = await client.post(f"{endpoint}/{topic}", content=body.encode(), headers=headers, timeout=15)
    except httpx.HTTPError as exc:
        log.warning("ntfy voor de dagpodcast faalde: %s", type(exc).__name__)
        return False
    return response.status_code < 300


# --- Stappen ----------------------------------------------------------------

async def ask(session_maker, client, today: date) -> str:
    """De avondvraag voor morgen. Pas als de melding verstuurd is, komt de dag in
    de tabel; mislukt het versturen, dan probeert de volgende ronde het opnieuw."""
    tomorrow = today + timedelta(days=1)
    async with session_maker() as session:
        row = (await session.execute(sql("SELECT status, asked_at FROM podcast_episodes WHERE day=:day"),
                                     {"day": tomorrow})).mappings().first()
        if row:
            if row["asked_at"] is None:     # de dag is al met de hand gepland: niet nog eens vragen
                await session.execute(sql("UPDATE podcast_episodes SET asked_at=now() WHERE day=:day"), {"day": tomorrow})
                await session.commit()
            return "bestond al"
    minutes = default_minutes()
    if can_ask():
        sent = await notify(
            client, "Dagpodcast morgen: hoe lang?",
            f"Kies de lengte voor {ps.spoken_date(tomorrow)}. Zonder antwoord wordt het {SPOKEN[minutes]}.",
            actions=[(LABELS[m], choice_url(tomorrow, m)) for m in LENGTHS])
        if not sent:
            return "melding mislukt"
    async with session_maker() as session:
        await session.execute(sql("""
            INSERT INTO podcast_episodes(id, day, minutes, status, model, auto_record, asked_at)
            VALUES (gen_random_uuid(), :day, :minutes, 'planned', :model, true, now())
            ON CONFLICT (day) DO UPDATE SET asked_at = now()
        """), {"day": tomorrow, "minutes": minutes, "model": pd.model_name()})
        await session.commit()
    return "gevraagd" if can_ask() else "gepland zonder vraag"


async def choose(session, day: date, minutes: int) -> Optional[int]:
    """Leg de gekozen lengte vast. None als de aflevering al gemaakt wordt."""
    row = (await session.execute(sql("""
        INSERT INTO podcast_episodes(id, day, minutes, status, model, auto_record, chosen_at)
        VALUES (gen_random_uuid(), :day, :minutes, 'planned', :model, true, now())
        ON CONFLICT (day) DO UPDATE SET minutes = EXCLUDED.minutes, chosen_at = now()
            WHERE podcast_episodes.status = 'planned'
        RETURNING minutes
    """), {"day": day, "minutes": minutes, "model": pd.model_name()})).first()
    await session.commit()
    return row[0] if row else None


async def start(session_maker, today: date) -> Optional[int]:
    """Zet de aflevering van vandaag in de rij voor het script. Geeft de lengte
    terug als er nu iets gestart is."""
    async with session_maker() as session:
        row = (await session.execute(sql("""
            INSERT INTO podcast_episodes(id, day, minutes, status, model, auto_record, queued_at)
            VALUES (gen_random_uuid(), :day, :minutes, 'scripting', :model, true, now())
            ON CONFLICT (day) DO UPDATE SET status = 'scripting', queued_at = now(), message = NULL
                WHERE podcast_episodes.status = 'planned'
            RETURNING minutes
        """), {"day": today, "minutes": default_minutes(), "model": pd.model_name()})).first()
        await session.commit()
    if row:
        log.info("Dagpodcast van %s gestart: %s minuten", today, row[0])
    return row[0] if row else None


async def announce(session_maker, client, today: date) -> Optional[str]:
    """Meld één keer dat de aflevering van vandaag klaarstaat of mislukt is."""
    async with session_maker() as session:
        row = (await session.execute(sql("""
            SELECT id, title, status, message, audio_seconds FROM podcast_episodes
            WHERE day = :day AND announced_at IS NULL AND status IN ('ready', 'failed')
        """), {"day": today})).mappings().first()
    if not row:
        return None
    if row["status"] == "ready":
        length = f"{round((row['audio_seconds'] or 0) / 60)} minuten"
        linked = bool(public_url() and sign(today, "audio"))
        sent = await notify(client, "Je dagpodcast staat klaar",
                            f"{row['title'] or ps.spoken_date(today)}, {length}."
                            + (" Tik om te luisteren." if linked else ""),
                            click=audio_url(today) if linked else None, tags="headphones")
    else:
        sent = await notify(client, "Dagpodcast mislukt",
                            (row["message"] or "Geen melding van de fout.")[:300], tags="warning")
    if sent:
        async with session_maker() as session:
            await session.execute(sql("UPDATE podcast_episodes SET announced_at=now() WHERE id=:id"), {"id": row["id"]})
            await session.commit()
    return row["status"] if sent else None


async def tick(session_maker, client, moment: Optional[datetime] = None) -> dict:
    moment = moment or now()
    today, clock = moment.date(), moment.replace(tzinfo=None)
    done: dict = {}
    if clock.time() >= ask_at():
        done["ask"] = await ask(session_maker, client, today)
    begin = datetime.combine(today, make_at())
    if begin <= clock < begin + MAKE_WINDOW:
        done["start"] = await start(session_maker, today)
    done["announce"] = await announce(session_maker, client, today)
    return done


async def worker(session_maker, client):
    while True:
        try:
            await tick(session_maker, client)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Dagplanner van de podcast faalde; controleer migratie 036")
        await asyncio.sleep(TICK_SECONDS)
