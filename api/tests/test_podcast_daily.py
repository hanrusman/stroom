import base64
import json

import httpx
import pytest
from pydantic import ValidationError

from routers.podcast_daily import RenderRequest
from services import podcast_daily as pd

pytestmark = pytest.mark.unit

VOICES = {"Eva": "Leda", "Daan": "Puck"}


def pcm(seconds):
    return b"\x01\x00" * int(pd.SAMPLE_RATE * seconds)


def answer(seconds, tokens=None):
    body = {"steps": [{"type": "model_output", "content": [
        {"type": "audio", "data": base64.b64encode(pcm(seconds)).decode()}]}]}
    if tokens is not None:
        body["usage"] = {"total_output_tokens": tokens}
    return body


def words(count):
    return " ".join(["woord"] * count)


class Counter:
    def __init__(self):
        self.calls = 0

    async def __call__(self):
        self.calls += 1


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(pd, "RETRY_BASE_SECONDS", 0.0)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("PODCAST_GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("PODCAST_DAILY_VOICES", "Leda,Puck")
    monkeypatch.delenv("PODCAST_DAILY_STYLES", raising=False)


def test_parse_script():
    turns = pd.parse_script("# kop\n\nEva: Hallo.\nDaan: Dag, het is tien over acht: tijd.\n")
    assert turns == [("Eva", "Hallo."), ("Daan", "Dag, het is tien over acht: tijd.")]
    for bad in ("", "# alleen commentaar", "Geen spreker hier", "Eva:   ", ": tekst",
                "A: een\nB: twee\nC: drie", f"Eva: {words(pd.CHUNK_WORDS + 1)}"):
        with pytest.raises(ValueError):
            pd.parse_script(bad)
    with pytest.raises(ValueError, match="Regel 2"):
        pd.parse_script("Eva: goed\nfout")


def test_request_validates_script_and_minutes():
    assert RenderRequest(script="Eva: Hallo.", minutes=30).minutes == 30
    with pytest.raises(ValidationError):
        RenderRequest(script="geen sprekers")
    with pytest.raises(ValidationError):
        RenderRequest(script="Eva: Hallo.", minutes=45)


def test_voices(monkeypatch):
    turns = [("Eva", "a"), ("Daan", "b"), ("Eva", "c")]
    assert pd.resolve_voices(turns) == {"Eva": "Leda", "Daan": "Puck"}
    assert pd.resolve_voices(turns, {"Daan": "nl-nl-tutor-8", "Eva": "nl-nl-tutor-6", "X": "y"}) == {
        "Eva": "nl-nl-tutor-6", "Daan": "nl-nl-tutor-8"}
    for bad in ({"Eva": "Leda"}, {"Eva": "Leda", "Daan": "Leda"}, {"Eva": "Leda", "Daan": "een stem!"}):
        with pytest.raises(ValueError):
            pd.resolve_voices(turns, bad)
    monkeypatch.setenv("PODCAST_DAILY_VOICES", "Leda")
    with pytest.raises(ValueError):
        pd.resolve_voices(turns)
    assert pd.resolve_voices([("Eva", "a")]) == {"Eva": "Leda"}


def test_chunks_stay_under_the_word_limit():
    turns = [("Eva" if i % 2 == 0 else "Daan", words(100)) for i in range(11)]
    chunks = pd.chunk(turns)
    assert [len(c) for c in chunks] == [4, 4, 3]
    assert [turn for c in chunks for turn in c] == turns
    assert all(pd.word_count(c) <= pd.CHUNK_WORDS for c in chunks)


def test_payload_two_speakers_and_one():
    body = pd.payload([("Daan", "Hoi."), ("Eva", "Dag.")], VOICES, "m")
    assert body["generation_config"]["speech_config"] == {"speakers": [
        {"speaker": "Eva", "voice": "Leda"}, {"speaker": "Daan", "voice": "Puck"}]}
    assert body["input"][0]["content"][0] == {
        "type": "text", "text": "Hoi.", "annotations": [{"type": "speech_metadata", "speaker": "Daan"}]}
    assert body["response_format"] == {"type": "audio", "mime_type": "audio/l16", "sample_rate": 24000}
    solo = pd.payload([("Daan", "Hoi."), ("Daan", "Nog iets.")], VOICES, "m")
    assert solo["generation_config"]["speech_config"] == [{"voice": "Puck"}]
    assert solo["input"][0]["content"] == [{"type": "text", "text": "Hoi."}, {"type": "text", "text": "Nog iets."}]


def test_payload_carries_a_style_per_speaker(monkeypatch):
    monkeypatch.setenv("PODCAST_DAILY_STYLES", "rustig en zakelijk | droog")
    styles = pd.speaker_styles(VOICES)
    assert styles == {"Eva": "rustig en zakelijk", "Daan": "droog"}
    body = pd.payload([("Daan", "Hoi."), ("Eva", "Dag.")], VOICES, "m", styles)
    assert body["input"][0]["content"][0]["annotations"] == [{"type": "speech_metadata", "speaker": "Daan", "style": "droog"}]
    solo = pd.payload([("Eva", "Dag.")], VOICES, "m", styles)
    assert solo["input"][0]["content"] == [{"type": "text", "text": "Dag.", "annotations": [{"type": "speech_metadata", "style": "rustig en zakelijk"}]}]
    monkeypatch.setenv("PODCAST_DAILY_STYLES", "|droog")
    assert pd.speaker_styles(VOICES) == {"Daan": "droog"}


def test_audio_from():
    assert pd.audio_from(answer(1)) == pcm(1)
    wav = {"steps": [{"type": "model_output", "content": [
        {"type": "audio", "data": base64.b64encode(b"RIFF" + b"\x00" * 40 + pcm(1) + b"\x07").decode()}]}]}
    assert pd.audio_from(wav) == pcm(1)
    for bad in ({}, {"steps": [{"type": "model_output", "content": [{"type": "text", "text": "x"}]}]},
                answer(0.1), {"steps": [{"type": "model_output", "content": [{"type": "audio", "data": "@@"}]}]}):
        with pytest.raises(pd.RenderError):
            pd.audio_from(bad)


def test_tempo_and_cost():
    assert pd.tempo_distance(300, 100) == 0          # 180 woorden per minuut
    assert pd.tempo_distance(300, 60) == 65          # 300 per minuut: te snel
    assert pd.tempo_distance(300, 180) == 20         # 100 per minuut: te traag
    assert pd.tempo_distance(10, 60) == 0            # te kort om iets te zeggen
    assert pd.usage_tokens(answer(1, tokens=40), 1) == 40
    assert pd.usage_tokens(answer(2), 2) == 50
    assert round(pd.cost_usd(27000, "gemini-3.8-flash-tts"), 3) == 0.243


async def test_synthesize_retries_and_keeps_the_key_out_of_the_url():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(503) if len(seen) < 3 else httpx.Response(200, json=answer(1))

    reserve = Counter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert pd.audio_from(await pd.synthesize(client, {"model": "m"}, reserve)) == pcm(1)
    assert reserve.calls == 3
    assert all(r.headers["x-goog-api-key"] == "test-key" and "test-key" not in str(r.url) for r in seen)


async def test_synthesize_stops_on_daily_limit_and_refusals():
    daily = httpx.Response(429, json={"error": {"message": "Quota exceeded", "details": [
        {"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}]}})
    reserve = Counter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: daily)) as client:
        with pytest.raises(pd.DailyLimit):
            await pd.synthesize(client, {}, reserve)
    assert reserve.calls == 1
    refused = httpx.Response(400, json={"error": {"message": "Unknown voice"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: refused)) as client:
        with pytest.raises(pd.RenderError, match="Unknown voice"):
            await pd.synthesize(client, {}, reserve)
    minute = httpx.Response(429, headers={"retry-after": "0"}, json={"error": {"message": "per minute"}})
    reserve = Counter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: minute)) as client:
        with pytest.raises(pd.RenderError, match="5 pogingen"):
            await pd.synthesize(client, {}, reserve)
    assert reserve.calls == pd.ATTEMPTS


async def test_chunk_cache_and_tempo_retry(tmp_path):
    turns = [("Eva", words(150)), ("Daan", words(150))]       # 300 woorden
    lengths = iter([30, 100])                                  # eerst 600 per minuut, dan 180
    reserve = Counter()

    def handler(request):
        assert json.loads(request.content)["model"] == "m"
        return httpx.Response(200, json=answer(next(lengths), tokens=1000))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        path, seconds, tokens, suspect = await pd.render_chunk(client, turns, VOICES, "m", tmp_path, reserve)
        assert (seconds, tokens, suspect, reserve.calls) == (100, 2000, False, 2)
        assert path.read_bytes() == pcm(100) and not list(tmp_path.glob("*.part"))
        # Tweede keer: uit de cache, zonder verzoek en zonder kosten.
        again = await pd.render_chunk(client, turns, VOICES, "m", tmp_path, reserve)
        assert again == (path, 100, 0, False) and reserve.calls == 2


async def test_chunk_keeps_the_best_take_when_both_are_off(tmp_path):
    turns = [("Eva", words(300))]
    lengths = iter([30, 60])                                   # 600 en 300 per minuut
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json=answer(next(lengths))))) as client:
        _, seconds, _, suspect = await pd.render_chunk(client, turns, VOICES, "m", tmp_path, Counter())
    assert (seconds, suspect) == (60, True)


def test_assemble_writes_one_mp3(tmp_path):
    sf = pytest.importorskip("soundfile")
    if "MP3" not in sf.available_formats():
        pytest.skip("libsndfile zonder MP3")
    parts = []
    for index, seconds in enumerate((2, 3)):
        part = tmp_path / f"{index}.pcm"
        part.write_bytes(pcm(seconds))
        parts.append(part)
    target = tmp_path / "uit" / "aflevering.mp3"
    size = pd.assemble(parts, target)
    info = sf.info(str(target))
    assert size == target.stat().st_size > 1000
    assert info.format == "MP3" and info.samplerate == 24000 and info.channels == 1
    assert abs(info.duration - (5 + pd.GAP_SECONDS)) < 0.2
    assert not list(target.parent.glob("*.part"))
