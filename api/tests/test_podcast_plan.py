"""Unit tests voor services/podcast_plan.py: handtekeningen, links, tijden en
de ntfy-melding (httpx.MockTransport). Geen netwerk, geen database."""
from datetime import date, time

import httpx
import pytest

from services import podcast_plan as plan

pytestmark = pytest.mark.unit
DAY = date(2026, 12, 26)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("STROOM_INTERNAL_TOKEN", "geheim-token")
    monkeypatch.setenv("PODCAST_DAILY_PUBLIC_URL", "https://stroom.test/api/")
    monkeypatch.setenv("NTFY_TOPIC", "onderwerp")
    monkeypatch.setenv("NTFY_ENDPOINT", "https://ntfy.test")
    for name in ("NTFY_TOKEN", "PODCAST_DAILY_ASK_AT", "PODCAST_DAILY_MAKE_AT", "PODCAST_DAILY_DEFAULT_MINUTES",
                 "PODCAST_DAILY_LINK_SECRET"):
        monkeypatch.delenv(name, raising=False)


def test_signature_binds_day_and_choice():
    good = plan.sign(DAY, 30)
    assert len(good) == 32 and plan.valid(DAY, 30, good)
    assert not plan.valid(DAY, 60, good)                       # andere lengte
    assert not plan.valid(date(2026, 12, 27), 30, good)        # andere dag
    assert not plan.valid(DAY, "audio", good)                  # andere handeling
    assert not plan.valid(DAY, 30, "") and not plan.valid(DAY, 30, None)


def test_without_a_secret_nothing_is_valid(monkeypatch):
    monkeypatch.delenv("STROOM_INTERNAL_TOKEN")
    assert plan.sign(DAY, 30) == "" and not plan.valid(DAY, 30, "")
    assert not plan.can_ask()


def test_own_link_secret_replaces_the_internal_token(monkeypatch):
    with_token = plan.sign(DAY, 30)
    monkeypatch.setenv("PODCAST_DAILY_LINK_SECRET", "eigen-sleutel")
    assert plan.sign(DAY, 30) != with_token and not plan.valid(DAY, 30, with_token)
    monkeypatch.delenv("STROOM_INTERNAL_TOKEN")
    assert plan.valid(DAY, 30, plan.sign(DAY, 30)) and plan.can_ask()


def test_links_point_at_the_public_url():
    assert plan.choice_url(DAY, 15) == f"https://stroom.test/api/podcast-daily/link/2026-12-26/length/15?sig={plan.sign(DAY, 15)}"
    assert plan.audio_url(DAY) == f"https://stroom.test/api/podcast-daily/link/2026-12-26/audio.mp3?sig={plan.sign(DAY, 'audio')}"


def test_asking_needs_url_secret_and_topic(monkeypatch):
    assert plan.can_ask()
    monkeypatch.delenv("PODCAST_DAILY_PUBLIC_URL")
    assert not plan.can_ask()


def test_times_and_default_length_follow_the_env(monkeypatch):
    assert plan.ask_at() == time(20, 0) and plan.make_at() == time(5, 30) and plan.default_minutes() == 15
    monkeypatch.setenv("PODCAST_DAILY_ASK_AT", "21:15")
    monkeypatch.setenv("PODCAST_DAILY_MAKE_AT", "kwart over zes")
    monkeypatch.setenv("PODCAST_DAILY_DEFAULT_MINUTES", "45")
    assert plan.ask_at() == time(21, 15) and plan.make_at() == time(5, 30) and plan.default_minutes() == 15
    monkeypatch.setenv("PODCAST_DAILY_DEFAULT_MINUTES", "30")
    assert plan.default_minutes() == 30


def test_planner_needs_both_switches(monkeypatch):
    monkeypatch.setenv("PODCAST_DAILY_ENABLED", "1")
    monkeypatch.setenv("GEMINI_API_KEY", "sleutel")
    monkeypatch.delenv("PODCAST_DAILY_AUTO", raising=False)
    assert not plan.enabled()
    monkeypatch.setenv("PODCAST_DAILY_AUTO", "1")
    assert plan.enabled()
    monkeypatch.setenv("PODCAST_DAILY_ENABLED", "0")
    assert not plan.enabled()


async def test_notify_sends_three_buttons(monkeypatch):
    monkeypatch.setenv("NTFY_TOKEN", "tk_abc")
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sent = await plan.notify(client, "Dagpodcast morgen: hoe lang?", "Kies de lengte voor één dag.",
                                 actions=[(plan.LABELS[m], plan.choice_url(DAY, m)) for m in plan.LENGTHS])
    request = seen[0]
    assert sent and str(request.url) == "https://ntfy.test/onderwerp"
    assert request.content.decode() == "Kies de lengte voor één dag."
    assert request.headers["authorization"] == "Bearer tk_abc"
    buttons = request.headers["actions"].split("; ")
    assert len(buttons) == 3
    assert buttons[1] == f"http, Half uur, {plan.choice_url(DAY, 30)}, method=POST, clear=true"


async def test_notify_reports_failure_without_raising(monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        assert not await plan.notify(client, "Titel", "tekst")

    def broken(request):
        raise httpx.ConnectError("dicht")

    async with httpx.AsyncClient(transport=httpx.MockTransport(broken)) as client:
        assert not await plan.notify(client, "Titel", "tekst")
    monkeypatch.delenv("NTFY_TOPIC")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        assert not await plan.notify(client, "Titel", "tekst")
