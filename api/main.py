from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends, HTTPException, Query, BackgroundTasks, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from sqlmodel import select
from pathlib import Path
from typing import Dict, List, Optional, Literal
from pydantic import BaseModel
from core.db import async_session_maker, get_async_session
from core.url_guard import UnsafeURLError, assert_public_url, safe_get as _safe_get
from models.base import (
    ItemStatus, ProcessingStatus,
    Topic, ItemFormat,
)
from sqlalchemy import text as sa_text
from services.llm_service import LLMService
from services import decision_scorer, search_index
from services import score_shadow
from services.score_guards import auto_score_guard as _auto_score_guard
import asyncio
import hmac
import httpx
import os
import re
import time
from datetime import datetime
from uuid import UUID
from starlette.middleware.base import BaseHTTPMiddleware
from core.auth import (
    SESSION_COOKIE, verify_password_or_dummy,
    check_login_rate_limit, reset_login_rate_limit,
    create_session, delete_session, get_session_user,
    set_session_cookie, clear_session_cookie, require_user,
    valid_inbox_token,
)
from routers import legacy as legacy_router
from routers import lessons as lessons_router
from routers import settings as settings_router
from routers import admin_topics as admin_topics_router
from routers import ask as ask_router
from routers import inbox as inbox_router
from routers import transcripts as transcripts_router
from routers import decision as decision_router
from routers import score_shadow as score_shadow_router
from routers import tips as tips_router
from routers import research as research_router
from services import tips_service
from services import podcast_converter
from services import podcast_daily
from services import podcast_page
from services import podcast_plan
from services import podcast_script
from services import topic_lenses
from routers import podcast_tests as podcast_tests_router
from routers import podcast_daily as podcast_daily_router
from routers import reading_queue as reading_queue_router
from routers import for_you as for_you_router


# --- Queue tunables ---
# Hard caps voorkomen dat cron/inbox de queue volgooit en de VPS plat trekt.
SUMMARIZE_QUEUE_MAX_DEPTH = int(os.environ.get('SUMMARIZE_QUEUE_MAX_DEPTH', 30))
TRANSCRIBE_QUEUE_MAX_DEPTH = int(os.environ.get('TRANSCRIBE_QUEUE_MAX_DEPTH', 30))
SUMMARIZE_WORKERS = int(os.environ.get('SUMMARIZE_WORKERS', 2))
# Retry+backoff op de summarize-LLM-call. Een enkele transiente hapering
# (timeout, 429/5xx van de proxy, of lege content van een reasoning-model)
# mag een item niet permanent op 'failed' zetten — vooral bij bulk-runs waar
# de transiente fout-staart in één keer zichtbaar wordt.
SUMMARIZE_MAX_ATTEMPTS = int(os.environ.get('SUMMARIZE_MAX_ATTEMPTS', 3))
SUMMARIZE_RETRY_BASE_SEC = float(os.environ.get('SUMMARIZE_RETRY_BASE_SEC', 2))
LLM_HTTP_TIMEOUT_SEC = float(os.environ.get('LLM_HTTP_TIMEOUT_SEC', 60))
LLM_MAX_CONCURRENT = int(os.environ.get('LLM_MAX_CONCURRENT', 4))
WORKER_IDLE_POLL_SEC = float(os.environ.get('WORKER_IDLE_POLL_SEC', 10))
QUEUE_DEPTH_LOG_EVERY_SEC = 60

# Worker-liveness heartbeat. Elke worker-loop-iteratie (óók wanneer de mem-gate
# het claimen blokkeert) zet dit op now(). _cron_unstuck gebruikt het om
# 'getemperd' (workers leven, RAM krap → niks geclaimd) te onderscheiden van
# 'stalled' (workers echt dood). Zonder dit faalt de watchdog een hele wachtrij
# die enkel op geheugen staat te wachten — de bron van de "queue stalled"-golven.
_worker_heartbeat_at: float = 0.0

# Transcription service (WhisperX wrapper) reachable from the api container.
# Override via TRANSCRIBE_AGENT_URL=http://your-host:port. Default points at a
# sibling container named `transcribe-agent` on the same docker network.
TRANSCRIBE_AGENT_URL = os.environ.get('TRANSCRIBE_AGENT_URL', 'http://transcribe-agent:8080')

# Memory-gate: workers weigeren nieuwe items te claimen als de werkelijk
# beschikbare RAM onder deze drempel zakt. Voorkomt OOM op kleine VPS waar
# andere stacks (n8n, authentik, etc.) al een paar GB opeten.
#
# Bron van "beschikbaar" staat in _available_mem_mb() hieronder: prefer
# cgroup-v2 (memory.max - memory.current) zodat de gate correct werkt
# ook als de container een memory-limit heeft. Valt terug op
# MemAvailable uit /proc/meminfo voor cgroup-v1 of niet-container setups.
#
# Drempels: 50MB transcribe / 150MB summarize. stroom-api runt zelf GEEN
# Whisper — dat zit in samenvat-agent (aparte container). De transcribe-worker
# doet hier alleen een goedkope HTTP-dispatch (paar MB); de 1.6GB-piek valt
# elders. De transcribe-drempel hoort dus LAGER te zijn dan summarize (dat wél
# in-proces LLM-werk doet), niet hoger.
#
# Regressie (#59, 2026-06-24): transcribe stond op 200 > summarize 150. Op de
# krappe 768MB cgroup hield de summarize-backlog het beschikbare geheugen tussen
# 150-200MB → summarize claimde wél, transcribe nooit → permanente uithongering
# (structureel "0 transcripties" terwijl samenvattingen doorliepen). Door de
# cheap dispatch ONDER de summarize-drempel te zetten krijgt transcribe weer
# voorrang als RAM krap is; de single-GPU-constraint (max 1 'transcribing')
# begrenst de echte capaciteit toch al.
TRANSCRIBE_MIN_FREE_MB = int(os.environ.get('TRANSCRIBE_MIN_FREE_MB', 50))
SUMMARIZE_MIN_FREE_MB = int(os.environ.get('SUMMARIZE_MIN_FREE_MB', 150))
MEM_GATE_LOG_EVERY_SEC = 300  # Throttle "wachten op geheugen"-logs naar 1x / 5min

# Transient DNS/connect-fouten naar samenvat-agent moeten niet meteen 'failed'
# opleveren — Docker's embedded DNS resolver kan kort flappen bij churn op
# personal_net. Requeue tot N pogingen voordat we echt opgeven.
TRANSCRIBE_TRIGGER_MAX_TRIES = int(os.environ.get('TRANSCRIBE_TRIGGER_MAX_TRIES', 3))
_TRANSCRIBE_TRIGGER_ATTEMPTS: dict[str, int] = {}

# Lange transcripties (podcasts, video's > 10 min) gaan via een cloud-model
# met groot context-window in plaats van de lokale 12k-trim + stroom-bulk.
# Drempel op duration_seconds (audio-tijd), met char-fallback voor items
# zonder duration. Bij cloud-faal: graceful fallback naar truncated stroom-bulk.
LONG_TRANSCRIPT_DURATION_SECONDS = int(os.environ.get('LONG_TRANSCRIPT_DURATION_SECONDS', 600))
LONG_TRANSCRIPT_CHAR_FALLBACK = int(os.environ.get('LONG_TRANSCRIPT_CHAR_FALLBACK', 20000))
LONG_TRANSCRIPT_MAX_CHARS = int(os.environ.get('LONG_TRANSCRIPT_MAX_CHARS', 150000))
LONG_TRANSCRIPT_MODEL = os.environ.get('LONG_TRANSCRIPT_MODEL', 'cloud-kimi')
LONG_TRANSCRIPT_TIMEOUT_SEC = float(os.environ.get('LONG_TRANSCRIPT_TIMEOUT_SEC', 600))

# Quality + interest scoring zit nu in stroom-api zelf (services/quality_service.py).
# Geen externe quality-scorer container meer — was: QUALITY_SCORER_URL,
# QUALITY_SCORER_MODE, _scorer_endpoint(). Verwijderd 2026-05-19.


def _cgroup_v2_available_mb() -> Optional[int]:
    """Beschikbare RAM binnen de cgroup-v2 memory-limit, in MB.

    Berekent (memory.max - memory.current) + reclaimable, waarbij
    reclaimable = inactive_file + slab_reclaimable uit memory.stat. Net als
    MemAvailable telt dit reclaimable page-cache mee als "beschikbaar": die
    cache groeit over de uptime tot tegen memory.max aan, maar de kernel
    claimt 'm terug vóór een OOM. Zonder die correctie zou (max - current)
    langzaam richting 0 zakken en de gate ten onrechte permanent blokkeren.

    Geeft None terug (→ proc-fallback) als:
      - cgroup-v2 niet beschikbaar is (bv. cgroup-v1 host)
      - memory.max op "max" staat (geen limit)
      - leesfout op max/current
    Een echte 0 (cgroup zit werkelijk vol) wordt als 0 teruggegeven, niet
    als None — zodat de gate dan blokkeert i.p.v. fail-open te gaan.
    """
    try:
        with open('/sys/fs/cgroup/memory.max') as f:
            max_str = f.read().strip()
        if max_str == 'max':
            return None  # Geen limit; proc-fallback is informatiever
        max_bytes = int(max_str)
        with open('/sys/fs/cgroup/memory.current') as f:
            cur_bytes = int(f.read().strip())
    except (FileNotFoundError, ValueError, OSError):
        return None

    # Reclaimable page-cache + slab telt mee als beschikbaar. Ontbreekt
    # memory.stat, dan reclaimable=0: conservatief (kan ten onrechte
    # blokkeren) maar nooit te optimistisch.
    reclaimable = 0
    try:
        with open('/sys/fs/cgroup/memory.stat') as f:
            for line in f:
                key, _, val = line.partition(' ')
                if key in ('inactive_file', 'slab_reclaimable'):
                    reclaimable += int(val)
    except (FileNotFoundError, ValueError, OSError):
        pass

    return max(0, (max_bytes - cur_bytes) + reclaimable) // (1024 * 1024)


def _proc_memavailable_mb() -> Optional[int]:
    """MemAvailable uit /proc/meminfo, in MB. None bij leesfout (gate uit)."""
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                if line.startswith('MemAvailable:'):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return None


def _available_mem_mb() -> Optional[int]:
    """Beschikbare RAM voor de mem-gate, in MB. None bij leesfout (gate uit).

    Prefer cgroup-v2 zodat de gate correct werkt ook als de container een
    memory-limit heeft (Docker `--memory`, compose
    `deploy.resources.limits.memory`). Valt terug op /proc/meminfo's
    MemAvailable voor cgroup-v1 hosts of niet-container setups.
    """
    cgroup = _cgroup_v2_available_mb()
    if cgroup is not None:
        return cgroup
    return _proc_memavailable_mb()


# Per-worker state voor throttled mem-gate logging.
_LAST_MEM_GATE_LOG: Dict[str, float] = {}


def _mem_gate_blocks(worker_name: str, min_mb: int) -> bool:
    """True als beschikbare RAM onder de drempel zit. Logt throttled."""
    avail = _available_mem_mb()
    if avail is None:
        return False  # mem-stats onleesbaar — gate uit, fail open
    if avail >= min_mb:
        return False
    now = time.time()
    last = _LAST_MEM_GATE_LOG.get(worker_name, 0.0)
    if now - last >= MEM_GATE_LOG_EVERY_SEC:
        print(f"[{worker_name}] mem-gate: {avail}MB available, "
              f"need {min_mb}MB — wachten", flush=True)
        _LAST_MEM_GATE_LOG[worker_name] = now
    return True


_QUALITY_WEIGHT = float(os.environ.get("QUALITY_HYBRID_QUALITY_WEIGHT", "0.4"))
_INTEREST_WEIGHT = float(os.environ.get("QUALITY_HYBRID_INTEREST_WEIGHT", "0.6"))

# Quality boost voor huygens ranking: extra seconden per quality punt boven 6
# Factor 2.0 = 2 dagen extra per punt (86400 * 2 = 172800 seconden)
_QUALITY_BOOST_FACTOR = float(os.environ.get("QUALITY_BOOST_FACTOR", "2.0"))
_QUALITY_BOOST_SECONDS = int(_QUALITY_BOOST_FACTOR * 86400)


def _calculate_hybrid(quality: Optional[int], interest: Optional[int]) -> Optional[int]:
    """Hybrid score zoals quality-scorer het deed: q*0.4 + i*0.6.
    Als een van beide ontbreekt, val terug op de andere; beide None → None."""
    if quality is None and interest is None:
        return None
    if quality is None:
        return interest
    if interest is None:
        return quality
    return round(quality * _QUALITY_WEIGHT + interest * _INTEREST_WEIGHT)


# 60-seconden cache voor de model_defaults.score lookup. Voorkomt een DB-roundtrip
# per gescord item. Save via admin-UI doet niet meteen door — pas na deze TTL.
_SCORE_MODEL_CACHE: dict = {"model": None, "ts": 0.0}
_SCORE_MODEL_CACHE_TTL = 60.0


async def _get_score_model() -> Optional[str]:
    """Lees de gekozen quality-model uit settings.model_defaults.score.
    None bij faal — quality_service.score_quality valt dan zelf terug op
    cloud-kimi default."""
    import time
    now = time.time()
    if (now - _SCORE_MODEL_CACHE["ts"]) < _SCORE_MODEL_CACHE_TTL and _SCORE_MODEL_CACHE["model"]:
        return _SCORE_MODEL_CACHE["model"]
    try:
        from core.db import async_session_maker
        from routers.settings import _load as _load_settings
        async with async_session_maker() as bg:
            defaults = await _load_settings(bg)
        _SCORE_MODEL_CACHE["model"] = defaults.score
        _SCORE_MODEL_CACHE["ts"] = now
        return defaults.score
    except Exception as e:
        print(f"[score] settings-fetch faalde, fallback default: {e}", flush=True)
        return None


async def _score_with_quality_scorer(http_client: httpx.AsyncClient, text: str, title: Optional[str] = None) -> Optional[int]:
    """Hybride 1-10 score voor een item.

    Quality via een cloud-LLM (model komt uit settings.model_defaults.score,
    default cloud-kimi), interest via lokaal embedding-model + centroid.
    `http_client` blijft in de signature voor backwards-compat van de
    call-sites; we gebruiken hem niet meer. Fail-open: returnt None bij faal.

    In decision-modus scoort niemand inline: dan None, en de batch-loop van
    services/decision_scorer.py pakt het item op (quality_score blijft NULL).
    """
    if decision_scorer.ENABLED:
        return None
    try:
        qs = app.state.quality_service
        llm = LLMService(app.state.llm_client)
        score_model = await _get_score_model()
        quality, interest = await qs.score_both(llm, text, title, model=score_model)
        hybrid = _calculate_hybrid(quality, interest)
        # Log voor evaluatie tegen de oude (lokale) quality-scorer:
        # te aggregeren via `docker logs stroom-api | grep '\[score\]'`.
        print(f"[score] m={score_model or 'default'} q={quality} i={interest} h={hybrid} "
              f"title={(title or '')[:60]!r}", flush=True)
        return hybrid
    except Exception as e:
        print(f"[quality-scorer] hybrid faalde: {e}", flush=True)
        return None


async def _score_batch_with_quality_scorer(http_client: httpx.AsyncClient, items: List[dict]) -> dict[str, int]:
    """Batch-versie van hybrid scoring.

    Loopt sequentieel zodat we cloud-Kimi niet overspoelen; gebruikt
    `score_both` per item zodat quality + interest concurrent gaan per item.
    Returnt dict id → hybrid_score (faalde items omgeven).
    """
    if not items:
        return {}
    qs = app.state.quality_service
    llm = LLMService(app.state.llm_client)
    score_model = await _get_score_model()
    out: dict[str, int] = {}
    for item in items:
        text = (item.get("text") or "")[:8000]
        title = item.get("title")
        item_id = item.get("id")
        if not text or not item_id:
            continue
        try:
            quality, interest = await qs.score_both(llm, text, title, model=score_model)
        except Exception as e:
            print(f"[quality-scorer] batch item {item_id}: {e}", flush=True)
            continue
        hybrid = _calculate_hybrid(quality, interest)
        if hybrid is not None:
            out[item_id] = hybrid
    if os.environ.get("QUALITY_SCORER_DEBUG") == "1" and out:
        lo = min(out.items(), key=lambda kv: kv[1])
        hi = max(out.items(), key=lambda kv: kv[1])
        print(f"[quality-scorer] batch debug: lowest={lo[1]} (id={lo[0]}), "
              f"highest={hi[1]} (id={hi[0]}), n={len(out)}")
    return out


async def _decision_score_loop(async_session_maker) -> None:
    """Batch-scoring via het decision model (SCORER_MODE=decision). Faalt een
    ronde, dan blijven de items NULL en pakt de volgende ronde ze op."""
    await asyncio.sleep(60)  # eerst de API en workers laten opstarten
    while True:
        try:
            await decision_scorer.run_batch(async_session_maker,
                                            LLMService(app.state.llm_client))
        except Exception as e:
            print(f"[decision] batch faalde onverwacht: {e!r}", flush=True)
        await asyncio.sleep(decision_scorer.INTERVAL_SEC)


async def _score_item_after_summary(item_id: str, summary: str, title: Optional[str]) -> None:
    """Score een item waarvan de summary buiten de summarize-worker om is
    geschreven: transcribe-callback met summary (podcasts/YouTube via
    samenvat-agent) en handmatige /summarize. Die paden scoorden nooit, en
    door de oude DEFAULT 5 zag dat eruit als een neutrale score.

    Draait als BackgroundTask zodat de caller niet op de LLM-call wacht.
    De write vereist dat de summary nog dezelfde is: is er tijdens de
    LLM-call een nieuwere summary opgeslagen, dan hoort deze score daar niet
    bij. Fail-open: bij None blijft quality_score NULL en pikt
    /admin/quality-backfill (only_null) het later op."""
    if not summary:
        return
    score = await _score_with_quality_scorer(app.state.http_client, summary, title)
    if score is None:
        return
    try:
        from core.db import async_session_maker
        async with async_session_maker() as bg:
            await bg.exec(sa_text(
                "UPDATE items SET quality_score=:q, quality_score_reason='auto', "
                "quality_score_updated_at=now() "
                "WHERE id = CAST(:i AS uuid) AND summary = :s "
                f"AND {_auto_score_guard()}"
            ).bindparams(q=score, i=item_id, s=summary))
            await bg.commit()
    except Exception as e:
        print(f"[score] opslaan faalde voor {item_id}: {e}", flush=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Generieke client voor RSS/og:image/Vikunja/Obsidian — kort timeout.
    app.state.http_client = httpx.AsyncClient(
        timeout=30.0,
        limits=httpx.Limits(max_connections=10),
    )
    # Aparte client voor LLM-calls. Beperkte pool zodat een trage LLM
    # niet de gewone API-requests platlegt.
    app.state.llm_client = httpx.AsyncClient(
        timeout=LLM_HTTP_TIMEOUT_SEC,
        limits=httpx.Limits(max_connections=LLM_MAX_CONCURRENT),
    )

    # Quality scoring (vervangt de zelf-gehoste quality-scorer container):
    # - quality via cloud-Kimi (LLM-call)
    # - interest via lokaal sentence-transformer + centroid uit /data
    # Topics/persons CRUD: direct op /data/topics_config.json.
    from services.quality_service import QualityService
    from services.topics_service import TopicsService
    app.state.quality_service = QualityService()
    app.state.topics_service = TopicsService(Path("/data/topics_config.json"))
    if os.environ.get("QUALITY_EMBEDDING_ENABLED", "true").lower() in ("true", "1", "yes"):
        try:
            await asyncio.to_thread(app.state.quality_service.load)
        except Exception as e:
            print(f"[lifespan] QualityService.load() faalde, scoring werkt degraded: {e}",
                  flush=True)
    else:
        print("[lifespan] QualityService.load() overgeslagen "
              "(QUALITY_EMBEDDING_ENABLED=false) — interest-score geeft None terug",
              flush=True)

    from core.db import async_session_maker
    worker_tasks: list[asyncio.Task] = []
    for i in range(SUMMARIZE_WORKERS):
        worker_tasks.append(asyncio.create_task(_summarize_worker(i, async_session_maker)))
    worker_tasks.append(asyncio.create_task(_transcribe_worker(async_session_maker)))
    worker_tasks.append(asyncio.create_task(_queue_depth_logger(async_session_maker)))
    if search_index.ENABLED:
        worker_tasks.append(asyncio.create_task(
            search_index.embed_loop(async_session_maker, app.state.http_client)))
    if decision_scorer.ENABLED:
        worker_tasks.append(asyncio.create_task(_decision_score_loop(async_session_maker)))
        print(f"[lifespan] decision-scorer aan: {decision_scorer.DECISION_MODEL} via "
              f"{decision_scorer.DECISION_URL}, elke {decision_scorer.INTERVAL_SEC:.0f}s",
              flush=True)

    if score_shadow.ENABLED:
        worker_tasks.append(asyncio.create_task(score_shadow.worker(async_session_maker)))
        print(f"[lifespan] schaduwmeting aan: {score_shadow.SHADOW_MODEL} via "
              f"{score_shadow.SHADOW_URL}, elke {score_shadow.INTERVAL_SEC:.0f}s", flush=True)

    if podcast_converter.enabled():
        worker_tasks.append(asyncio.create_task(podcast_converter.worker(async_session_maker)))
    if podcast_daily.enabled():
        worker_tasks.append(asyncio.create_task(podcast_daily.worker(async_session_maker)))
        worker_tasks.append(asyncio.create_task(
            podcast_script.worker(async_session_maker, LLMService(app.state.llm_client))))
    if podcast_plan.enabled():
        worker_tasks.append(asyncio.create_task(
            podcast_plan.worker(async_session_maker, app.state.http_client)))
        print(f"[lifespan] dagplanner podcast aan: vraag om {podcast_plan.ask_at():%H:%M}, "
              f"maken om {podcast_plan.make_at():%H:%M}, links ondertekend met "
              f"{podcast_plan.secret_source()}", flush=True)

    # Dossiers die midden in een stap zaten (herstart) verder laten lopen.
    try:
        from services import research_service
        n = await research_service.resume_interrupted(
            async_session_maker, LLMService(research_service.http_client()), app.state.http_client)
        if n:
            print(f"[lifespan] {n} onderbroken dossier(s) hervat", flush=True)
    except Exception as e:  # tabel bestaat nog niet (migratie 028) → niet fataal
        print(f"[lifespan] dossiers hervatten overgeslagen: {e!r:.200}", flush=True)

    yield

    for t in worker_tasks:
        t.cancel()
    for t in worker_tasks:
        try:
            await t
        except asyncio.CancelledError:
            pass
    await app.state.http_client.aclose()
    await app.state.llm_client.aclose()


# OpenAPI docs zijn handig in dev maar lekken endpoint-structuur in productie.
# Default: dicht. Zet STROOM_ENABLE_DOCS=1 om ze aan te zetten.
_DOCS_ENABLED = os.environ.get("STROOM_ENABLE_DOCS") == "1"
app = FastAPI(
    title="Stroom API",
    lifespan=lifespan,
    root_path="/api",
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)


from pipeline.digest_model_map import RetiredModelError, resolve_model  # noqa: E402


@app.exception_handler(RetiredModelError)
async def _retired_model_handler(request: Request, exc: RetiredModelError):
    """Uitgefaseerde modelnaam in een verzoek → 400 met de opvolger erbij."""
    from fastapi.responses import JSONResponse
    return JSONResponse({"detail": str(exc)}, status_code=400)

_DEFAULT_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:8101",
]
# Add deployed origins (Tailscale IP, public hostname) via env var, comma-separated:
#   STROOM_ALLOWED_ORIGINS=https://stroom.example.com,http://10.0.0.5:8101
_extra = [o.strip() for o in os.environ.get("STROOM_ALLOWED_ORIGINS", "").split(",") if o.strip()]
_ALLOWED_ORIGINS = list(dict.fromkeys(_DEFAULT_ORIGINS + _extra))

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- Auth: middleware whitelist + CSRF Origin-check ---

_PUBLIC_PATHS = {"/", "/health",
                 "/auth/login", "/auth/me", "/auth/logout"}
if _DOCS_ENABLED:
    _PUBLIC_PATHS |= {"/openapi.json", "/docs", "/redoc"}
_INTERNAL_TOKEN_PATH_SUFFIXES = (
    "/transcribe-callback",
    "/heartbeat",
    "/admin/cron/nightly",
    "/admin/cron/transcribe-podcasts",
    "/admin/cron/transcribe-videos",
    "/admin/cron/summarize-articles",
    "/admin/cron/digest-topics",
    "/admin/cron/last-result",
    "/admin/cron/tips",
    "/admin/sources/backfill-stale",
    "/admin/quality-backfill",
    "/admin/decision-score/run",
    "/admin/decision-score/status",
    "/admin/decision-profile",
    "/admin/decision-profile/rebuild",
    "/admin/score-shadow/run",
    "/admin/score-shadow/status",
    "/admin/score-shadow/report",
    # Dagpodcast: overzicht en inschieten (cron, proef) zonder login.
    "/podcast-daily",
)
# Paths that ALWAYS go through internal-token auth (no session-fallback).
# Used by sibling services that read transcripts / lessons machine-to-machine.
_INTERNAL_TOKEN_PATH_PREFIXES = (
    "/transcripts",
    "/internal/",
)
INTERNAL_TOKEN = os.environ.get("STROOM_INTERNAL_TOKEN", "")
if not INTERNAL_TOKEN:
    print("[SECURITY WARNING] STROOM_INTERNAL_TOKEN not set - internal endpoints will only work with session auth")


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path

        # 1. CSRF Origin guard: accept origins in the CORS allowlist.
        # SameSite=Lax already blocks cross-site cookies; this is belt-and-suspenders.
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and origin not in _ALLOWED_ORIGINS:
                from fastapi.responses import JSONResponse
                print(f"[csrf] rejected origin={origin!r} path={path}", flush=True)
                return JSONResponse({"detail": "Ongeldige origin"}, status_code=403)

        # 2. Path whitelist (public + auth endpoints + internal callbacks)
        if path in _PUBLIC_PATHS or path.startswith("/static"):
            return await call_next(request)

        # 2b. Ondertekende links van de dagpodcast (knoppen in de ntfy-melding):
        # geen login, de route controleert zelf de handtekening.
        if path.startswith("/podcast-daily/link/"):
            return await call_next(request)

        # 3. Internal-token paths (transcribe-agent callback, cron) — accept token
        # OR fall through to session-cookie auth (admin user kicking the cron from UI).
        if any(path.endswith(s) for s in _INTERNAL_TOKEN_PATH_SUFFIXES):
            tok = request.headers.get("x-stroom-internal-token", "")
            if INTERNAL_TOKEN and tok:
                if hmac.compare_digest(tok, INTERNAL_TOKEN):
                    return await call_next(request)
                # Invalid token - log for security monitoring
                print(f"[SECURITY] Invalid internal token attempt from {request.client.host} to {path}", flush=True)
                return JSONResponse({"detail": "Unauthorized"}, status_code=403)
            # No token provided → fall through to session-cookie auth

        # 3b. Token-only prefix paths (machine-to-machine) — no session-fallback.
        if any(path.startswith(p) for p in _INTERNAL_TOKEN_PATH_PREFIXES):
            from fastapi.responses import JSONResponse
            tok = request.headers.get("x-stroom-internal-token", "")
            if not INTERNAL_TOKEN:
                return JSONResponse({"detail": "Internal endpoints disabled"}, status_code=503)
            if not tok or not hmac.compare_digest(tok, INTERNAL_TOKEN):
                print(f"[SECURITY] Invalid/missing internal token for {path} from {request.client.host}", flush=True)
                return JSONResponse({"detail": "Unauthorized"}, status_code=401)
            return await call_next(request)

        # 3c. Inbox-token: laat de inbox-endpoints door op een geldig
        # X-Stroom-Inbox-Token (iOS Shortcut e.d.). Anders valt het door naar
        # de sessie-cookie hieronder, zodat de web-UI gewoon blijft werken.
        if path.startswith("/inbox/") and valid_inbox_token(request):
            return await call_next(request)

        # 4. Everything else needs a session cookie
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail": "Niet ingelogd"}, status_code=401)
        # Validate session lazily — endpoints that need user info use Depends(require_user).
        from core.db import async_session_maker
        async with async_session_maker() as session:
            user = await get_session_user(session, token)
        if not user:
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail": "Niet ingelogd"}, status_code=401)
        request.state.user = user
        return await call_next(request)


app.add_middleware(AuthMiddleware)

app.include_router(legacy_router.router)
app.include_router(lessons_router.router)
app.include_router(settings_router.router)
app.include_router(admin_topics_router.router)
app.include_router(ask_router.router)
app.include_router(inbox_router.router)
app.include_router(transcripts_router.router)
app.include_router(decision_router.router)
app.include_router(score_shadow_router.router)
app.include_router(tips_router.router)
app.include_router(research_router.router)
app.include_router(podcast_tests_router.router)
app.include_router(podcast_daily_router.router)
app.include_router(reading_queue_router.router)
app.include_router(for_you_router.router)


# --- Auth routes ---


class LoginBody(BaseModel):
    email: str
    password: str


@app.post("/auth/login")
async def auth_login(body: LoginBody, request: Request, response: Response,
                     session=Depends(get_async_session)):
    rate_key = request.client.host if request.client else "unknown"
    if not check_login_rate_limit(rate_key):
        raise HTTPException(status_code=429, detail="Te veel pogingen, probeer over 15 minuten opnieuw")

    email = (body.email or "").strip().lower()
    password = body.password or ""
    if not email or not password:
        raise HTTPException(status_code=400, detail="E-mail en wachtwoord vereist")

    r = await session.exec(sa_text(
        "SELECT id::text, email, password_hash FROM users WHERE email = :e"
    ).bindparams(e=email))
    row = r.first()
    stored_hash = row[2] if row else None
    if not verify_password_or_dummy(password, stored_hash) or not row:
        raise HTTPException(status_code=401, detail="Ongeldige inloggegevens")

    reset_login_rate_limit(rate_key)
    token, expires_at = await create_session(session, row[0])
    set_session_cookie(response, token, expires_at)
    return {"user": {"id": row[0], "email": row[1]}}


@app.post("/auth/logout")
async def auth_logout(request: Request, response: Response,
                      session=Depends(get_async_session)):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        await delete_session(session, token)
    clear_session_cookie(response)
    return {"ok": True}


@app.get("/auth/me")
async def auth_me(request: Request, session=Depends(get_async_session)):
    token = request.cookies.get(SESSION_COOKIE)
    user = await get_session_user(session, token)
    if not user:
        raise HTTPException(status_code=401, detail="Niet ingelogd")
    return {"user": user}


# --- Endpoints ---


@app.get("/health")
async def health_check():
    return {"status": "ok"}


# --- Huygens (topic-aggregation viewer) ---


class TopicRead(BaseModel):
    slug: str
    name: str
    item_count: int


class HuygensItem(BaseModel):
    id: str
    title: str
    description: Optional[str]
    author: Optional[str]
    thumbnail_url: Optional[str]
    media_url: Optional[str]
    source_id: str
    source_name: str
    source_image_url: Optional[str]
    published_at: Optional[str]
    format: Optional[str] = None
    status: Optional[str] = None
    processing_status: Optional[str] = None
    has_summary: bool = False
    has_transcript: bool = False
    scheduled_for: Optional[str] = None
    quality_score: Optional[int] = None


class HuygensRail(BaseModel):
    format: ItemFormat
    items: List[HuygensItem]


class HuygensTopic(BaseModel):
    slug: str
    name: str
    rails: List[HuygensRail]


class HuygensItemDetail(BaseModel):
    id: str
    format: ItemFormat
    title: str
    description: Optional[str]
    summary: Optional[str]
    summary_model: Optional[str]
    transcript: Optional[str]
    transcript_segments: Optional[List[dict]] = None
    author: Optional[str]
    media_url: Optional[str]
    thumbnail_url: Optional[str]
    source_id: str
    source_name: str
    source_url: str
    source_image_url: Optional[str]
    published_at: Optional[str]
    topics: List[str]
    status: ItemStatus
    processing_status: ProcessingStatus
    queue_position: Optional[int] = None
    scheduled_for: Optional[str] = None
    quality_score: Optional[int] = None
    # Uitleg van de decision-scorer (deelscores, kansverdeling); zie migratie 023.
    quality_score_detail: Optional[dict] = None


class StatusUpdate(BaseModel):
    status: ItemStatus


class SearchHit(BaseModel):
    id: str
    title: str
    format: str
    source_name: str
    published_at: Optional[str]
    snippet: str
    rank: float
    match: Literal["keyword", "semantic", "both"]


@app.get("/search", response_model=List[SearchHit])
async def search_items(q: str = Query(..., min_length=2),
                       format: Optional[str] = Query(None),
                       limit: int = Query(20, le=100),
                       mode: Literal["hybrid", "keyword", "semantic"] = Query("hybrid"),
                       session=Depends(get_async_session)):
    """Hybride zoeken: FTS met NL+EN-stemming over title+summary+transcript+description,
    plus semantisch via de zoekvectoren, samengevoegd met RRF (zie services/search_index).
    `q` accepteert websearch_to_tsquery syntax: 'foo bar' (AND), 'foo OR bar', '"exact phrase"'.
    Is de embed-sidecar onbereikbaar, dan valt hybrid terug op alleen keyword.
    `rank` is de RRF-score; `match` zegt uit welke ranglijst(en) de hit komt."""
    fmt = format if format in ("article", "podcast", "video") else None
    qvec = None
    if mode != "keyword":
        qvec = await search_index.embed_query(app.state.http_client, q)
    rows = await search_index.search(session, q, qvec, fmt, limit, mode)
    return [SearchHit(
        id=row[0], title=row[1], format=row[2], source_name=row[3],
        published_at=str(row[4]) if row[4] else None,
        snippet=row[5] or "",
        rank=float(row[6]),
        match=row[7],
    ) for row in rows]


@app.get("/huygens/items/{item_id}", response_model=HuygensItemDetail)
async def huygens_item(item_id: str, session=Depends(get_async_session)):
    result = await session.exec(
        sa_text(
            """
            SELECT i.id::text, i.format::text, i.title, i.description, i.summary,
                   i.summary_model,
                   i.transcript, i.author, i.media_url, i.thumbnail_url,
                   s.id::text, s.name, s.url, s.image_url, i.published_at,
                   COALESCE(array_agg(t.name) FILTER (WHERE t.id IS NOT NULL), '{}') AS topic_names,
                   i.status::text, i.processing_status::text, i.scheduled_for,
                   i.transcript_segments,
                   i.quality_score, i.quality_score_detail
            FROM items i
            JOIN sources s ON s.id = i.source_id
            LEFT JOIN item_topics it ON it.item_id = i.id
            LEFT JOIN topics t ON t.id = it.topic_id
            WHERE i.id = CAST(:iid AS uuid)
            GROUP BY i.id, s.id, s.name, s.url, s.image_url
            """
        ).bindparams(iid=item_id)
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Item not found")
    if not row[1]:
        raise HTTPException(status_code=400, detail="Item has no format")
    queue_pos: Optional[int] = None
    if row[17] == "queued":
        qr = await session.exec(sa_text(
            """
            SELECT COUNT(*) + 1 FROM items
            WHERE processing_status = 'queued'::processing_status
              AND queued_at < (SELECT queued_at FROM items WHERE id = CAST(:i AS uuid))
            """
        ).bindparams(i=item_id))
        queue_pos = qr.first()[0]

    return HuygensItemDetail(
        id=row[0], format=ItemFormat(row[1]), title=row[2],
        description=row[3], summary=row[4], summary_model=row[5],
        transcript=row[6], transcript_segments=row[19],
        author=row[7],
        media_url=row[8], thumbnail_url=row[9],
        source_id=row[10], source_name=row[11], source_url=row[12], source_image_url=row[13],
        published_at=str(row[14]) if row[14] else None,
        topics=list(row[15]),
        status=ItemStatus(row[16]),
        processing_status=ProcessingStatus(row[17]),
        queue_position=queue_pos,
        scheduled_for=str(row[18]) if row[18] else None,
        quality_score=row[20],
        quality_score_detail=row[21],
    )


async def _fetch_item_row(session, item_id: str):
    r = await session.exec(sa_text(
        "SELECT title, type::text, transcript, description, media_url, "
        "       processing_status::text, duration_seconds "
        "FROM items WHERE id = CAST(:i AS uuid)"
    ).bindparams(i=item_id))
    row = r.first()
    if not row:
        raise HTTPException(status_code=404, detail="Item not found")
    return {"title": row[0], "type": row[1], "transcript": row[2], "description": row[3],
            "media_url": row[4], "processing_status": row[5], "duration_seconds": row[6]}


@app.post("/huygens/items/{item_id}/status", response_model=HuygensItemDetail)
async def set_item_status(item_id: str, body: StatusUpdate, session=Depends(get_async_session)):
    await _fetch_item_row(session, item_id)
    await session.exec(sa_text(
        "UPDATE items SET status = CAST(:s AS item_status) WHERE id = CAST(:i AS uuid)"
    ).bindparams(s=body.status.value, i=item_id))
    await session.exec(sa_text(
        "INSERT INTO feed_events (item_id, event_type) "
        "VALUES (CAST(:i AS uuid), CAST(:e AS feed_event_type))"
    ).bindparams(i=item_id, e=body.status.value))
    await session.commit()
    return await huygens_item(item_id, session)


class ScheduleUpdate(BaseModel):
    scheduled_for: Optional[datetime] = None


@app.post("/huygens/items/{item_id}/schedule", response_model=HuygensItemDetail)
async def schedule_item(item_id: str, body: ScheduleUpdate, session=Depends(get_async_session)):
    """Set or clear scheduled_for. Setting a date also flips status to 'later'."""
    await _fetch_item_row(session, item_id)
    if body.scheduled_for is None:
        await session.exec(sa_text(
            "UPDATE items SET scheduled_for = NULL WHERE id = CAST(:i AS uuid)"
        ).bindparams(i=item_id))
    else:
        await session.exec(sa_text(
            "UPDATE items SET scheduled_for = :w, status = 'later'::item_status "
            "WHERE id = CAST(:i AS uuid)"
        ).bindparams(w=body.scheduled_for, i=item_id))
        await session.exec(sa_text(
            "INSERT INTO feed_events (item_id, event_type) "
            "VALUES (CAST(:i AS uuid), 'later'::feed_event_type)"
        ).bindparams(i=item_id))
    await session.commit()
    return await huygens_item(item_id, session)


# --- Lessons ---


# --- Filtered list (saved / summarized / scheduled) ---


HuygensFilter = Literal["all", "saved", "summarized", "scheduled", "archived", "inbox"]
HuygensWindow = Literal["all", "24h", "7d", "30d"]

_WINDOW_INTERVAL: dict[str, str] = {
    "24h": "24 hours",
    "7d":  "7 days",
    "30d": "30 days",
}


@app.get("/huygens/items", response_model=List[HuygensItem])
async def list_filtered_items(
    filter: HuygensFilter = Query("all"),
    window: HuygensWindow = Query("all"),
    topic: Optional[str] = Query(None, description="Topic slug to constrain to"),
    source_id: Optional[UUID] = Query(None, description="Source UUID to constrain to"),
    format: Optional[Literal["article", "podcast", "video"]] = Query(None),
    include_archived: bool = Query(False, description="Include archived items"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    session=Depends(get_async_session),
):

    clauses: list[str] = ["s.active = true"]
    params: dict = {"lim": limit, "off": offset}
    if format:
        clauses.append("i.format::text = :fmt")
        params["fmt"] = format

    if filter == "saved":
        clauses.append("i.status = 'pinned'::item_status")
    elif filter == "archived":
        clauses.append("i.status = 'archived'::item_status")
    elif filter == "summarized":
        clauses.append("i.summary IS NOT NULL AND i.summary <> ''")
        clauses.append("i.status <> 'archived'::item_status")
    elif filter == "scheduled":
        clauses.append("i.scheduled_for IS NOT NULL")
        clauses.append("i.status <> 'archived'::item_status")
    elif filter == "inbox":
        clauses.append("s.name = 'Inbox (handmatig)'")
        clauses.append("i.status <> 'archived'::item_status")
    elif not include_archived:
        clauses.append("i.status <> 'archived'::item_status")

    if window != "all":
        clauses.append(f"i.published_at >= now() - INTERVAL '{_WINDOW_INTERVAL[window]}'")

    join_topic = ""
    if topic:
        topic_row = (await session.exec(select(Topic).where(Topic.slug == topic))).first()
        if not topic_row:
            raise HTTPException(status_code=404, detail="Topic not found")
        join_topic = "JOIN item_topics it ON it.item_id = i.id"
        clauses.append("it.topic_id = :tid")
        params["tid"] = topic_row.id

    if source_id:
        clauses.append("i.source_id = :sid")
        params["sid"] = source_id

    order = "i.scheduled_for ASC" if filter == "scheduled" else "COALESCE(i.published_at, i.created_at) DESC"
    sql = f"""
        SELECT DISTINCT i.id::text, i.title, i.description, i.author,
               i.thumbnail_url, i.media_url,
               s.name, s.image_url, i.published_at
        FROM items i
        JOIN sources s ON s.id = i.source_id
        {join_topic}
        WHERE {" AND ".join(clauses)}
        ORDER BY {order.replace('i.', '')}
        LIMIT :lim OFFSET :off
    """
    # SELECT DISTINCT requires order columns to be in SELECT — rewrite ordering to use selected cols
    sql = f"""
        SELECT i.id::text, i.title, i.description, i.author,
               i.thumbnail_url, i.media_url,
               s.id::text, s.name, s.image_url, i.published_at, i.scheduled_for,
               i.format::text, i.status::text, i.processing_status::text,
               (i.summary IS NOT NULL AND i.summary <> '') AS has_summary,
               (i.transcript IS NOT NULL AND i.transcript <> '') AS has_transcript,
               i.quality_score
        FROM items i
        JOIN sources s ON s.id = i.source_id
        {join_topic}
        WHERE {" AND ".join(clauses)}
        GROUP BY i.id, s.id, s.name, s.image_url
        ORDER BY {order}
        LIMIT :lim OFFSET :off
    """
    result = await session.exec(sa_text(sql).bindparams(**params))
    rows = result.all()
    return [
        HuygensItem(
            id=r[0], title=r[1], description=r[2], author=r[3],
            thumbnail_url=r[4], media_url=r[5],
            source_id=r[6], source_name=r[7], source_image_url=r[8],
            published_at=str(r[9]) if r[9] else None,
            scheduled_for=str(r[10]) if r[10] else None,
            format=r[11], status=r[12], processing_status=r[13],
            has_summary=bool(r[14]), has_transcript=bool(r[15]),
            quality_score=r[16],
        )
        for r in rows
    ]


# --- Source detail ---


class SourceDetail(BaseModel):
    id: str
    name: str
    url: str
    kind: str
    image_url: Optional[str]
    item_count: int


@app.get("/sources/{source_id}", response_model=SourceDetail)
async def get_source_detail(source_id: UUID, session=Depends(get_async_session)):
    r = await session.exec(sa_text(
        """
        SELECT s.id::text, s.name, s.url, s.kind::text, s.image_url,
               (SELECT COUNT(*) FROM items WHERE source_id = s.id) AS item_count
        FROM sources s
        WHERE s.id = :sid
        """
    ).bindparams(sid=source_id))
    row = r.first()
    if not row:
        raise HTTPException(status_code=404, detail="Source not found")
    return SourceDetail(
        id=row[0], name=row[1], url=row[2], kind=row[3],
        image_url=row[4], item_count=int(row[5]),
    )


# --- Topic digest ---


class TopicDigest(BaseModel):
    markdown: Optional[str]
    item_count: Optional[int]
    model: Optional[str]
    window_hours: int
    generated_at: Optional[str]
    is_generating: bool = False
    error: Optional[str] = None


DigestWindow = Literal["daily", "weekly"]
DIGEST_WINDOWS: dict[str, int] = {"daily": 24, "weekly": 168}

# Nightly draait elke nacht; de weekdigest hoeft maar ~wekelijks. We regenereren
# 'm pas als de bestaande ouder is dan dit (6,5 dag) → zelfherstellend, geen
# 28-uurs backfill-cascade. Weekly componeert uit dag-digests, dus goedkoop.
WEEKLY_MIN_AGE_HOURS: float = 156.0
from pipeline.digest import (
    DIGEST_GENERATION_STALE_MIN,
    run_digest_generation as _pipeline_run_digest_generation,
)


@app.get("/huygens/{slug}/digest", response_model=TopicDigest)
async def get_topic_digest(slug: str,
                           window: DigestWindow = Query("daily"),
                           session=Depends(get_async_session)):
    topic = (await session.exec(select(Topic).where(Topic.slug == slug))).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")
    window_hours = DIGEST_WINDOWS[window]
    row = (await session.exec(sa_text(
        "SELECT markdown, item_count, model, window_hours, generated_at, is_generating, error "
        "FROM topic_digests WHERE topic_id = :tid AND window_hours = :w"
    ).bindparams(tid=topic.id, w=window_hours))).first()
    if not row:
        raise HTTPException(status_code=404, detail="No digest yet")
    return TopicDigest(
        markdown=row[0], item_count=row[1], model=row[2],
        window_hours=row[3],
        generated_at=str(row[4]) if row[4] else None,
        is_generating=row[5], error=row[6],
    )


# Vrije Stroom-modelnaam. Niet langer een Literal: de geldige set is dynamisch
# en komt live uit LiteLLM (zie GET /admin/models). resolve_model() vertaalt naar
# de echte alias; onbekende namen vallen as-is terug.
DigestModel = str


async def _run_digest_generation(topic_id: str, topic_name: str, slug: str,
                                 model: DigestModel, window_hours: int):
    """Wrapper: pipeline-call met onze DB-session-maker en LLM-service."""
    from core.db import async_session_maker
    llm = LLMService(app.state.http_client)
    await _pipeline_run_digest_generation(topic_id, topic_name, slug, model, window_hours,
                                          async_session_maker, llm)


class TopicDigestRun(BaseModel):
    id: str
    generated_at: str
    model: Optional[str]
    item_count: Optional[int]
    markdown: str


@app.get("/huygens/{slug}/digest/history", response_model=List[TopicDigestRun])
async def get_topic_digest_history(slug: str,
                                   window: DigestWindow = Query("daily"),
                                   limit: int = Query(7, ge=1, le=30),
                                   session=Depends(get_async_session)):
    topic = (await session.exec(select(Topic).where(Topic.slug == slug))).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")
    rows = (await session.execute(sa_text("""
        SELECT id::text, generated_at, model, item_count, markdown
        FROM topic_digest_runs
        WHERE topic_id = CAST(:tid AS uuid) AND window_hours = :w
        ORDER BY generated_at DESC
        LIMIT :lim
    """), {"tid": str(topic.id), "w": DIGEST_WINDOWS[window], "lim": limit})).all()
    return [TopicDigestRun(
        id=r[0], generated_at=str(r[1]), model=r[2], item_count=r[3], markdown=r[4]
    ) for r in rows]


@app.get("/admin/cron/digest-status")
async def admin_cron_digest_status(window: DigestWindow = Query("daily"),
                                   session=Depends(get_async_session)):
    """Snel overzicht hoeveel digests in_progress zijn — voor de UI om voortgang te tonen."""
    w = DIGEST_WINDOWS[window]
    r = (await session.execute(sa_text("""
        SELECT
          COUNT(*) FILTER (WHERE is_generating) AS in_progress,
          COUNT(*) FILTER (WHERE NOT is_generating AND markdown IS NOT NULL AND markdown <> '') AS done,
          COUNT(*) FILTER (WHERE NOT is_generating AND error IS NOT NULL) AS failed
        FROM topic_digests WHERE window_hours = :w
    """), {"w": w})).first()
    return {"window": window, "in_progress": r[0], "done": r[1], "failed": r[2]}


@app.post("/huygens/{slug}/digest", response_model=TopicDigest)
async def regenerate_topic_digest(slug: str, background_tasks: BackgroundTasks,
                                  model: DigestModel = Query("cloud-kimi"),
                                  window: DigestWindow = Query("daily"),
                                  session=Depends(get_async_session)):
    resolve_model(model)  # uitgefaseerd → 400 vóór er iets in de wachtrij gaat
    topic = (await session.exec(select(Topic).where(Topic.slug == slug))).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")
    # Capture als plain values vóór commit/close — anders triggert lazy-load na sessie-sluit.
    topic_id = str(topic.id)
    topic_name = topic.name
    window_hours = DIGEST_WINDOWS[window]

    existing = (await session.exec(sa_text(
        "SELECT is_generating, generation_started_at FROM topic_digests "
        "WHERE topic_id = CAST(:tid AS uuid) AND window_hours = :w"
    ).bindparams(tid=topic_id, w=window_hours))).first()

    # Check of er een actieve generatie bezig is of in de wachtrij staat:
    # - is_generating=true EN generation_started_at=NULL → in wachtrij
    # - is_generating=true EN generation_started_at < 30 min geleden → actief bezig
    if existing and existing[0]:
        started = existing[1]
        if started is None:
            raise HTTPException(status_code=409, detail="Staat in de wachtrij — even wachten.")
        if (datetime.now(started.tzinfo) - started).total_seconds() < DIGEST_GENERATION_STALE_MIN * 60:
            raise HTTPException(status_code=409, detail="Genereren is al bezig — even wachten.")

    # generation_started_at wordt pas gezet wanneer de task daadwerkelijk begint (in de worker)
    if existing:
        await session.exec(sa_text(
            "UPDATE topic_digests SET is_generating=true, generation_started_at=NULL, "
            "queued_at=now(), error=NULL "
            "WHERE topic_id = CAST(:tid AS uuid) AND window_hours = :w"
        ).bindparams(tid=topic_id, w=window_hours))
    else:
        await session.exec(sa_text(
            "INSERT INTO topic_digests (topic_id, window_hours, is_generating, generation_started_at, queued_at) "
            "VALUES (CAST(:tid AS uuid), :w, true, NULL, now())"
        ).bindparams(tid=topic_id, w=window_hours))
    await session.commit()

    background_tasks.add_task(_run_digest_generation, topic_id, topic_name, slug, model, window_hours)
    return await get_topic_digest(slug, window, session)


@app.post("/huygens/items/{item_id}/summarize", response_model=HuygensItemDetail)
async def summarize_item(item_id: str, background_tasks: BackgroundTasks,
                         session=Depends(get_async_session),
                         user=Depends(require_user)):
    item = await _fetch_item_row(session, item_id)
    transcript = (item["transcript"] or "").strip()

    # Geen transcript maar wel media_url én een audio/video item → eerst transcriberen.
    # Samenvat-agent levert via callback zowel transcript als summary.
    # Voor articles is media_url de artikel-URL zelf, dus skip die path.
    if not transcript and item["media_url"] and item["type"] in ("podcast", "youtube"):
        cur_status = item["processing_status"]
        if cur_status in ("queued", "transcribe_queued", "transcribing", "summarizing"):
            return await huygens_item(item_id, session)

        if not _check_transcribe_quota(user["id"]):
            raise HTTPException(status_code=429,
                                detail=f"Max {TRANSCRIBE_MAX_PER_HOUR} transcribes per uur bereikt.")

        # Altijd queueen; worker pakt op binnen WORKER_IDLE_POLL_SEC.
        # Voorkomt race tussen user-trigger en background worker.
        await session.exec(sa_text(
            "UPDATE items SET processing_status='transcribe_queued'::processing_status, "
            "queued_at=now(), processing_error=NULL "
            "WHERE id = CAST(:i AS uuid)"
        ).bindparams(i=item_id))
        await session.commit()
        return await huygens_item(item_id, session)

    # Transcript bestaat (of geen media_url) → direct samenvatten van beschikbare tekst.
    text = transcript or (item["description"] or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Geen transcript, media_url of beschrijving om te samenvatten")

    raw_text = re.sub(r"<[^>]+>", " ", text)
    is_article = item["type"] == "rss"
    route = _pick_summary_route(raw_text, item.get("duration_seconds"), is_article=is_article)
    actual_model = route["model"]

    await session.exec(sa_text(
        "UPDATE items SET processing_status='summarizing'::processing_status, queued_at=now(), processing_error=NULL "
        "WHERE id = CAST(:i AS uuid)"
    ).bindparams(i=item_id))
    await session.commit()

    try:
        llm = LLMService(app.state.http_client)
        try:
            summary = await _summarize_with_retry(llm, route["model"], [
                {"role": "system", "content": route["system_prompt"]},
                {"role": "user", "content": f"Titel: {item['title']}\n\nTekst: {route['cleaned']}"},
            ], temperature=0.3, timeout=route["timeout"])
        except Exception as inner:
            if not route["is_long"]:
                raise
            print(f"[summarize_item] long-context model {route['model']} faalde voor "
                  f"{item_id}: {inner} — fallback naar stroom-bulk truncated", flush=True)
            fallback_cleaned = re.sub(r"\s+", " ", raw_text).strip()[:12000]
            summary = await _summarize_with_retry(llm, "stroom-bulk", [
                {"role": "system",
                 "content": _ARTICLE_SUMMARY_SYSTEM if is_article else _SHORT_SUMMARY_SYSTEM},
                {"role": "user", "content": f"Titel: {item['title']}\n\nTekst: {fallback_cleaned}"},
            ], temperature=0.3, timeout=180.0)
            actual_model = f"{route['model']}-fallback-bulk"
        await session.exec(sa_text(
            "UPDATE items SET summary=:s, summary_model=:m, summary_generated_at=now(), "
            "processing_status='ready'::processing_status WHERE id = CAST(:i AS uuid)"
        ).bindparams(s=summary.strip(), m=actual_model, i=item_id))
        await session.commit()
        background_tasks.add_task(_score_item_after_summary, item_id, summary.strip(), item["title"])

        # Tekstartikelen krijgen ook lesson-distill (idempotent — slaat over als er
        # al lessen zijn). Alleen bij voldoende geëxtraheerde full-text, niet op een
        # RSS-teaser. Best-effort: distill-fout laat de summary intact.
        article_body = (item["transcript"] or "").strip()
        if is_article and len(article_body) >= ARTICLE_MIN_BODY_FOR_LESSONS:
            from core.db import async_session_maker
            try:
                await _distill_lessons_for_item(item_id, summary.strip(), article_body,
                                                llm, async_session_maker)
            except Exception as exc:
                print(f"[summarize_item] distill faalde voor {item_id}: {exc!r}", flush=True)
    except Exception as exc:
        await session.exec(sa_text(
            "UPDATE items SET processing_status='failed'::processing_status, processing_error=:e "
            "WHERE id = CAST(:i AS uuid)"
        ).bindparams(e=str(exc)[:500], i=item_id))
        await session.commit()
        raise HTTPException(status_code=502, detail=f"LLM error: {exc}")
    return await huygens_item(item_id, session)


# In-memory per-user transcribe rate-limit (max 5 / hour).
_TRANSCRIBE_LOG: dict[str, list[float]] = {}
TRANSCRIBE_WINDOW_S = 3600
TRANSCRIBE_MAX_PER_HOUR = 50


def _check_transcribe_quota(user_id: str) -> bool:
    import time as _t
    now = _t.time()
    recent = [t for t in _TRANSCRIBE_LOG.get(user_id, []) if now - t < TRANSCRIBE_WINDOW_S]
    if len(recent) >= TRANSCRIBE_MAX_PER_HOUR:
        _TRANSCRIBE_LOG[user_id] = recent
        return False
    recent.append(now)
    _TRANSCRIBE_LOG[user_id] = recent
    return True


async def _claim_next_summarize(session) -> Optional[str]:
    """Atomair één summarize_queued item claimen.

    Gebruikt FOR UPDATE SKIP LOCKED zodat meerdere workers nooit hetzelfde
    item pakken en geen worker geblokkeerd raakt op een rij die een ander
    al heeft gepakt. Returnt het id::text of None als de queue leeg is.

    Mem-gate: weigert te claimen als host-RAM onder SUMMARIZE_MIN_FREE_MB
    zit. Worker valt dan terug op de idle-poll-sleep en probeert later weer.
    """
    if _mem_gate_blocks('sum-worker', SUMMARIZE_MIN_FREE_MB):
        return None
    r = await session.exec(sa_text("""
        UPDATE items SET
          processing_status = 'summarizing'::processing_status,
          processing_error = NULL
        WHERE id = (
            SELECT id FROM items
            WHERE processing_status = 'summarize_queued'::processing_status
            ORDER BY queued_at ASC NULLS LAST
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        )
        RETURNING id::text
    """))
    row = r.first()
    await session.commit()
    return row[0] if row else None


async def _claim_next_transcribe(session) -> Optional[tuple[str, str, str]]:
    """Atomair één transcribe_queued item claimen — single GPU.

    Geeft (item_id, media_url, type) of None.
    Caller is verantwoordelijk voor het posten naar de transcribe-agent.

    Mem-gate: weigert te claimen als host-RAM onder TRANSCRIBE_MIN_FREE_MB
    zit. Whisper-medium piekt op ~1.6GB host-RAM (model + alignment + audio
    buffer) ook al draait inference op GPU.
    """
    if _mem_gate_blocks('trans-worker', TRANSCRIBE_MIN_FREE_MB):
        return None
    # Shared GPU lease (excludes only a podcast GPU render); held until claim is committed.
    if podcast_converter.enabled() and not await podcast_converter.try_gpu_share(session):
        return None
    # Eerst checken of de GPU al bezet is (slechts 1 transcribing tegelijk).
    r = await session.exec(sa_text(
        "SELECT COUNT(*) FROM items WHERE processing_status='transcribing'::processing_status"
    ))
    if r.first()[0] >= 1:
        return None
    r = await session.exec(sa_text("""
        UPDATE items SET
          processing_status = 'transcribing'::processing_status,
          processing_error = NULL
        WHERE id = (
            SELECT id FROM items
            WHERE processing_status = 'transcribe_queued'::processing_status
            ORDER BY queued_at ASC NULLS LAST
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        )
        RETURNING id::text, media_url, type::text
    """))
    row = r.first()
    await session.commit()
    if not row:
        return None
    return (row[0], row[1], row[2])


async def _summarize_worker(idx: int, async_session_maker) -> None:
    """Continu draaiende worker: claim → process → repeat.

    `SUMMARIZE_WORKERS` instances draaien parallel. Concurrency op LLM
    is daarmee per definitie begrensd op N. Geen losse `create_task`
    per item — als de pool vol zit, wacht de queue gewoon.
    """
    global _worker_heartbeat_at
    print(f"[sum-worker-{idx}] started", flush=True)
    llm = LLMService(app.state.llm_client)
    while True:
        try:
            _worker_heartbeat_at = time.time()
            async with async_session_maker() as s:
                item_id = await _claim_next_summarize(s)
            if not item_id:
                await asyncio.sleep(WORKER_IDLE_POLL_SEC)
                continue
            await _summarize_single_item(item_id, llm, async_session_maker, app.state.http_client)
        except asyncio.CancelledError:
            print(f"[sum-worker-{idx}] shutting down", flush=True)
            return
        except Exception as exc:
            print(f"[sum-worker-{idx}] error: {exc}", flush=True)
            await asyncio.sleep(5)


async def _transcribe_worker(async_session_maker) -> None:
    """Single worker voor de transcribe-queue (single GPU).

    Gebruikt een eigen httpx-client (niet `app.state.http_client`) zodat een
    eventueel kapotte connection-pool of DNS-cache-staat in de gedeelde
    client geen invloed heeft op deze hot path. Een DNS-flap op personal_net
    leek de gedeelde pool in een permanent fail-state te dwingen.
    """
    global _worker_heartbeat_at
    print("[trans-worker] started", flush=True)
    client = httpx.AsyncClient(timeout=30.0, limits=httpx.Limits(max_connections=2))
    while True:
        try:
            _worker_heartbeat_at = time.time()
            async with async_session_maker() as s:
                claim = await _claim_next_transcribe(s)
            if not claim:
                await asyncio.sleep(WORKER_IDLE_POLL_SEC)
                continue
            item_id, media_url, item_type = claim
            try:
                source_type = "podcast" if item_type == "podcast" else "general"
                r = await client.post(
                    f"{TRANSCRIBE_AGENT_URL.rstrip('/')}/process",
                    json={"url": media_url, "source_type": source_type,
                          "model_name": "medium", "stroom_item_id": item_id},
                    timeout=10.0,
                )
                if r.status_code >= 400:
                    raise RuntimeError(f"transcribe-agent {r.status_code}: {r.text[:200]}")
                _TRANSCRIBE_TRIGGER_ATTEMPTS.pop(item_id, None)
            except Exception as exc:
                transient = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
                attempts = _TRANSCRIBE_TRIGGER_ATTEMPTS.get(item_id, 0) + 1
                if transient and attempts < TRANSCRIBE_TRIGGER_MAX_TRIES:
                    _TRANSCRIBE_TRIGGER_ATTEMPTS[item_id] = attempts
                    async with async_session_maker() as bg:
                        await bg.exec(sa_text(
                            "UPDATE items SET processing_status='transcribe_queued'::processing_status, "
                            "processing_error=NULL WHERE id = CAST(:i AS uuid)"
                        ).bindparams(i=item_id))
                        await bg.commit()
                    print(f"[trans-worker] transient trigger fail voor {item_id} "
                          f"(poging {attempts}/{TRANSCRIBE_TRIGGER_MAX_TRIES}): {exc} — requeued",
                          flush=True)
                    await asyncio.sleep(5)
                else:
                    _TRANSCRIBE_TRIGGER_ATTEMPTS.pop(item_id, None)
                    async with async_session_maker() as bg:
                        await bg.exec(sa_text(
                            "UPDATE items SET processing_status='failed'::processing_status, "
                            "processing_error=:e WHERE id = CAST(:i AS uuid)"
                        ).bindparams(e=f"transcribe trigger failed: {exc}"[:500], i=item_id))
                        await bg.commit()
                    print(f"[trans-worker] kon transcribe niet starten voor {item_id}: {exc}",
                          flush=True)
        except asyncio.CancelledError:
            print("[trans-worker] shutting down", flush=True)
            return
        except Exception as exc:
            print(f"[trans-worker] error: {exc}", flush=True)
            await asyncio.sleep(5)


async def _queue_depth_logger(async_session_maker) -> None:
    """Logt elke ~60s queue-diepte. Hiermee zie je vastlopers vroeg."""
    while True:
        try:
            await asyncio.sleep(QUEUE_DEPTH_LOG_EVERY_SEC)
            async with async_session_maker() as s:
                r = await s.exec(sa_text("""
                    SELECT processing_status::text, COUNT(*) FROM items
                    WHERE processing_status IN (
                        'transcribe_queued','transcribing',
                        'summarize_queued','summarizing'
                    )
                    GROUP BY processing_status
                """))
                depth = {row[0]: row[1] for row in r.all()}
            if depth:
                print(f"[queue-depth] {depth}", flush=True)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            print(f"[queue-depth] error: {exc}", flush=True)


@app.post("/huygens/items/{item_id}/transcribe", response_model=HuygensItemDetail)
async def transcribe_item(item_id: str, session=Depends(get_async_session),
                          user=Depends(require_user)):
    item = await _fetch_item_row(session, item_id)
    if not item["media_url"]:
        raise HTTPException(status_code=400, detail="No media_url to transcribe")
    if (item["transcript"] or "").strip():
        raise HTTPException(status_code=409, detail="Item heeft al een transcript")

    r = await session.exec(sa_text(
        "SELECT processing_status::text FROM items WHERE id = CAST(:i AS uuid)"
    ).bindparams(i=item_id))
    cur = r.first()
    if cur and cur[0] in ("queued", "transcribe_queued", "transcribing"):
        raise HTTPException(status_code=409, detail=f"Dit item staat al in de queue ({cur[0]})")

    if not _check_transcribe_quota(user["id"]):
        raise HTTPException(status_code=429,
                            detail=f"Max {TRANSCRIBE_MAX_PER_HOUR} transcribes per uur bereikt.")

    # Altijd queueen; transcribe-worker pakt op binnen WORKER_IDLE_POLL_SEC.
    await session.exec(sa_text(
        "UPDATE items SET processing_status='transcribe_queued'::processing_status, "
        "queued_at=now(), processing_error=NULL "
        "WHERE id = CAST(:i AS uuid)"
    ).bindparams(i=item_id))
    await session.commit()
    return await huygens_item(item_id, session)


_LESSONS_HEADER_RE = re.compile(
    r"^##\s+(?:Kernlessen|Kernpunten|Key\s+lessons|Key\s+points|Key\s+takeaways)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_LESSON_ITEM_RE = re.compile(
    r"^\s*\d+\.\s+\*\*(?P<title>.+?)\*\*\s*[:.]?\s*(?P<body>.+?)\s*$",
    re.MULTILINE,
)


def parse_lessons(summary_text: str) -> list[tuple[str, str]]:
    """Extract (title, body) tuples from the ## Kernlessen section."""
    if not summary_text:
        return []
    m = _LESSONS_HEADER_RE.search(summary_text)
    if not m:
        return []
    section = summary_text[m.end():]
    end = re.search(r"^(##\s|---\s*$)", section, re.MULTILINE)
    if end:
        section = section[: end.start()]
    out: list[tuple[str, str]] = []
    for item in _LESSON_ITEM_RE.finditer(section):
        title = item.group("title").strip().rstrip(":").strip()
        body = item.group("body").strip()
        if title and body:
            out.append((title, body))
    return out


async def _replace_lessons(session, item_id: str, summary_text: str) -> None:
    """Idempotent: delete existing lessons, then insert parsed ones. Preserves no rating."""
    lessons = parse_lessons(summary_text)
    await session.exec(sa_text(
        "DELETE FROM lessons WHERE item_id = CAST(:i AS uuid)"
    ).bindparams(i=item_id))
    for idx, (title, body) in enumerate(lessons, start=1):
        await session.exec(sa_text(
            "INSERT INTO lessons (item_id, idx, title, body) "
            "VALUES (CAST(:i AS uuid), :idx, :t, :b)"
        ).bindparams(i=item_id, idx=idx, t=title, b=body))


class TranscribeCallback(BaseModel):
    transcript: Optional[str] = None
    transcript_segments: Optional[List[dict]] = None
    summary: Optional[str] = None
    error: Optional[str] = None


@app.post("/huygens/items/{item_id}/transcribe-callback", response_model=HuygensItemDetail)
async def transcribe_callback(item_id: str, body: TranscribeCallback,
                              background_tasks: BackgroundTasks,
                              session=Depends(get_async_session)):
    item = await _fetch_item_row(session, item_id)

    if body.error:
        await session.exec(sa_text(
            "UPDATE items SET processing_status='failed'::processing_status, "
            "processing_error=:e WHERE id = CAST(:i AS uuid)"
        ).bindparams(e=body.error[:500], i=item_id))
        await session.commit()
        # Worker pakt de volgende vanzelf op binnen WORKER_IDLE_POLL_SEC.
        return await huygens_item(item_id, session)

    transcript = (body.transcript or "").strip()
    summary = (body.summary or "").strip()
    if not transcript and not summary:
        raise HTTPException(status_code=400, detail="empty callback payload")

    import json as _json
    segments_json: Optional[str] = None
    if body.transcript_segments:
        segments_json = _json.dumps(body.transcript_segments)

    # Determine next status: ready if summary present, else queue for summarization
    next_status = 'ready' if summary else 'summarize_queued'

    await session.exec(sa_text(
        """
        UPDATE items SET
          transcript = COALESCE(NULLIF(:t, ''), transcript),
          transcript_segments = COALESCE(CAST(:segs AS jsonb), transcript_segments),
          summary = COALESCE(NULLIF(:s, ''), summary),
          summary_model = CASE WHEN NULLIF(:s, '') IS NOT NULL THEN 'transcribe-agent' ELSE summary_model END,
          summary_generated_at = CASE WHEN NULLIF(:s, '') IS NOT NULL THEN now() ELSE summary_generated_at END,
          processing_status = CAST(:ns AS processing_status),
          processing_error = NULL
        WHERE id = CAST(:i AS uuid)
        """
    ).bindparams(t=transcript, segs=segments_json, s=summary, ns=next_status, i=item_id))
    await session.commit()

    if summary:
        try:
            await _replace_lessons(session, item_id, summary)
            await session.commit()
        except Exception as exc:
            print(f"[lessons] parse/store faalde voor {item_id}: {exc}")
        # Zonder summary gaat het item naar summarize_queued en scoort de
        # worker het; mét summary loopt het niet langs de worker.
        background_tasks.add_task(_score_item_after_summary, item_id, summary, item["title"])

    # Workers (transcribe + summarize) pakken vanzelf de volgende items.
    return await huygens_item(item_id, session)


@app.post("/huygens/items/{item_id}/heartbeat")
async def heartbeat(item_id: str, session=Depends(get_async_session)):
    """Liveness-ping van samenvat-agent tijdens lange transcribes.
    Update last_progress_at zodat _cron_unstuck dit item NIET reset
    zolang er progress is. Geen logging — komt elke 30s per actief item."""
    await session.exec(sa_text(
        "UPDATE items SET last_progress_at = now() WHERE id = CAST(:i AS uuid)"
    ).bindparams(i=item_id))
    await session.commit()
    return {"ok": True}


# --- Item Topics ---

class AddItemTopicRequest(BaseModel):
    topic_slug: str


@app.post("/huygens/items/{item_id}/topics", response_model=HuygensItemDetail)
async def add_item_topic(item_id: str, body: AddItemTopicRequest,
                         session=Depends(get_async_session),
                         user=Depends(require_user)):
    """Add an item to a topic."""
    # Verify item exists
    item = await _fetch_item_row(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    # Get topic
    topic_row = (await session.exec(sa_text(
        "SELECT id FROM topics WHERE slug = :slug"
    ).bindparams(slug=body.topic_slug))).first()
    if not topic_row:
        raise HTTPException(status_code=404, detail=f"Topic '{body.topic_slug}' not found")
    topic_id = topic_row[0]

    # Met de hand = 'manual': een lens-verversing haalt hem dan niet weg.
    # Een eerdere handmatige verwijdering geldt niet meer.
    await session.exec(sa_text(
        "INSERT INTO item_topics (item_id, topic_id, origin) VALUES (CAST(:iid AS uuid), :tid, 'manual') "
        "ON CONFLICT (item_id, topic_id) DO UPDATE SET origin = 'manual'"
    ).bindparams(iid=item_id, tid=topic_id))
    await session.exec(sa_text(
        "DELETE FROM item_topic_exclusions WHERE item_id = CAST(:iid AS uuid) AND topic_id = :tid"
    ).bindparams(iid=item_id, tid=topic_id))
    await session.commit()

    return await huygens_item(item_id, session)


@app.delete("/huygens/items/{item_id}/topics/{topic_slug}", response_model=HuygensItemDetail)
async def remove_item_topic(item_id: str, topic_slug: str,
                            session=Depends(get_async_session),
                            user=Depends(require_user)):
    """Remove an item from a topic."""
    # Verify item exists
    item = await _fetch_item_row(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    # Get topic
    topic_row = (await session.exec(sa_text(
        "SELECT id FROM topics WHERE slug = :slug"
    ).bindparams(slug=topic_slug))).first()
    if not topic_row:
        raise HTTPException(status_code=404, detail=f"Topic '{topic_slug}' not found")
    topic_id = topic_row[0]

    # Remove from topic, en onthoud dat: anders zet een lens hem er weer in.
    await session.exec(sa_text(
        "DELETE FROM item_topics WHERE item_id = CAST(:iid AS uuid) AND topic_id = :tid"
    ).bindparams(iid=item_id, tid=topic_id))
    await session.exec(sa_text(
        "INSERT INTO item_topic_exclusions (item_id, topic_id) VALUES (CAST(:iid AS uuid), :tid) "
        "ON CONFLICT DO NOTHING"
    ).bindparams(iid=item_id, tid=topic_id))
    await session.commit()

    return await huygens_item(item_id, session)


# --- User: quality score feedback ---

class QualityScoreUpdate(BaseModel):
    quality_score: Optional[int] = None  # 1-10 or null for neutral
    reason: Optional[str] = None  # ScoreChangeReason value
    note: Optional[str] = None  # Optional free text note


@app.patch("/huygens/items/{item_id}/quality-score", response_model=HuygensItemDetail)
async def update_item_quality_score(
    item_id: str,
    update: QualityScoreUpdate,
    session=Depends(get_async_session),
    user=Depends(require_user),
):
    """Update the quality score of an item (user feedback).

    Allows users to correct the auto-generated quality score.
    Set to null to remove the score (neutral).

    Reasons:
    - auto: Automatisch door systeem (niet handmatig)
    - wrong_topic: Verkeerd onderwerp
    - too_many_ads: Te veel reclame
    - low_quality: Lage technische kwaliteit
    - high_quality: Hoge kwaliteit, moet hoger
    - personal_interest: Persoonlijke interesse
    - not_interesting: Niet interessant
    - other: Anders
    """
    from models.base import ScoreChangeReason

    # Verify item exists
    item = await _fetch_item_row(session, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    # Validate score range if provided
    if update.quality_score is not None:
        if not (1 <= update.quality_score <= 10):
            raise HTTPException(status_code=400, detail="Quality score must be between 1 and 10")

    # Validate reason if provided
    reason_value = None
    if update.reason:
        try:
            reason_enum = ScoreChangeReason(update.reason)
            reason_value = reason_enum.value
        except ValueError:
            valid_reasons = [r.value for r in ScoreChangeReason]
            raise HTTPException(
                status_code=400,
                detail=f"Invalid reason. Valid options: {', '.join(valid_reasons)}"
            )

    # Update the score with timestamp and reason
    await session.exec(sa_text("""
        UPDATE items
        SET quality_score = :score,
            quality_score_updated_at = NOW(),
            quality_score_reason = :reason,
            quality_score_note = :note
        WHERE id = CAST(:id AS uuid)
    """).bindparams(
        score=update.quality_score,
        id=item_id,
        reason=reason_value,
        note=update.note
    ))
    await session.commit()

    return await huygens_item(item_id, session)


# --- Admin: sources beheer ---


class AdminSource(BaseModel):
    id: str
    name: str
    url: str
    kind: str
    image_url: Optional[str]
    weight: int
    max_per_rail: Optional[int]
    active: bool
    poll_interval_min: int
    topic_slugs: List[str]
    item_count: int


class AdminSourceUpdate(BaseModel):
    name: Optional[str] = None
    url: Optional[str] = None
    kind: Optional[str] = None
    image_url: Optional[str] = None
    weight: Optional[int] = None
    max_per_rail: Optional[int] = None
    active: Optional[bool] = None
    poll_interval_min: Optional[int] = None
    topic_slugs: Optional[List[str]] = None


class AdminSourceCreate(BaseModel):
    name: str
    url: str
    kind: str  # rss / podcast / youtube
    image_url: Optional[str] = None
    weight: int = 5
    max_per_rail: Optional[int] = None
    active: bool = True
    poll_interval_min: int = 60
    topic_slugs: List[str] = []


VALID_KINDS = {"rss", "podcast", "youtube"}


async def _admin_source_row(session, source_id: str) -> AdminSource:
    r = await session.exec(sa_text(
        """
        SELECT s.id::text, s.name, s.url, s.kind::text, s.image_url,
               s.weight, s.max_per_rail, s.active, s.poll_interval_min,
               COALESCE(array_agg(t.slug) FILTER (WHERE t.id IS NOT NULL), '{}') AS slugs,
               (SELECT COUNT(*) FROM items WHERE source_id = s.id) AS item_count
        FROM sources s
        LEFT JOIN source_topics st ON st.source_id = s.id
        LEFT JOIN topics t ON t.id = st.topic_id
        WHERE s.id = CAST(:i AS uuid)
        GROUP BY s.id
        """
    ).bindparams(i=source_id))
    row = r.first()
    if not row:
        raise HTTPException(status_code=404, detail="Source not found")
    return AdminSource(
        id=row[0], name=row[1], url=row[2], kind=row[3], image_url=row[4],
        weight=row[5], max_per_rail=row[6], active=row[7], poll_interval_min=row[8],
        topic_slugs=list(row[9]), item_count=row[10],
    )


@app.get("/admin/sources", response_model=List[AdminSource])
async def admin_list_sources(session=Depends(get_async_session),
                             user=Depends(require_user)):
    r = await session.exec(sa_text(
        """
        SELECT s.id::text, s.name, s.url, s.kind::text, s.image_url,
               s.weight, s.max_per_rail, s.active, s.poll_interval_min,
               COALESCE(array_agg(t.slug ORDER BY t.slug) FILTER (WHERE t.id IS NOT NULL), '{}') AS slugs,
               (SELECT COUNT(*) FROM items WHERE source_id = s.id) AS item_count
        FROM sources s
        LEFT JOIN source_topics st ON st.source_id = s.id
        LEFT JOIN topics t ON t.id = st.topic_id
        GROUP BY s.id
        ORDER BY s.active DESC, s.name
        """
    ))
    return [
        AdminSource(
            id=row[0], name=row[1], url=row[2], kind=row[3], image_url=row[4],
            weight=row[5], max_per_rail=row[6], active=row[7], poll_interval_min=row[8],
            topic_slugs=list(row[9]), item_count=row[10],
        )
        for row in r.all()
    ]


async def _set_source_topics(session, source_id: str, slugs: List[str]) -> None:
    await session.exec(sa_text(
        "DELETE FROM source_topics WHERE source_id = CAST(:i AS uuid)"
    ).bindparams(i=source_id))
    if not slugs:
        return
    await session.exec(sa_text(
        """
        INSERT INTO source_topics (source_id, topic_id)
        SELECT CAST(:i AS uuid), id FROM topics WHERE slug = ANY(:s)
        """
    ).bindparams(i=source_id, s=list(slugs)))


@app.patch("/admin/sources/{source_id}", response_model=AdminSource)
async def admin_update_source(source_id: str, body: AdminSourceUpdate,
                              session=Depends(get_async_session),
                              user=Depends(require_user)):
    await _admin_source_row(session, source_id)  # 404 if missing

    fields = body.model_dump(exclude_unset=True, exclude_none=False)
    topic_slugs = fields.pop("topic_slugs", None)

    if "kind" in fields and fields["kind"] not in VALID_KINDS:
        raise HTTPException(status_code=400, detail=f"kind must be one of {VALID_KINDS}")
    if "weight" in fields and fields["weight"] is not None:
        if not 1 <= fields["weight"] <= 10:
            raise HTTPException(status_code=400, detail="weight 1-10")
    if "max_per_rail" in fields and fields["max_per_rail"] is not None and fields["max_per_rail"] < 1:
        raise HTTPException(status_code=400, detail="max_per_rail moet ≥1 of null zijn")

    # Bouw dynamische UPDATE
    set_parts = []
    params: dict = {"i": source_id}
    for k, v in fields.items():
        if k == "kind":
            set_parts.append(f"{k} = CAST(:{k} AS content_kind)")
        else:
            set_parts.append(f"{k} = :{k}")
        params[k] = v
    if set_parts:
        await session.exec(sa_text(
            f"UPDATE sources SET {', '.join(set_parts)} WHERE id = CAST(:i AS uuid)"
        ).bindparams(**params))

    if topic_slugs is not None:
        await _set_source_topics(session, source_id, topic_slugs)

    await session.commit()
    return await _admin_source_row(session, source_id)


@app.post("/admin/sources", response_model=AdminSource)
async def admin_create_source(body: AdminSourceCreate,
                              session=Depends(get_async_session),
                              user=Depends(require_user)):
    if body.kind not in VALID_KINDS:
        raise HTTPException(status_code=400, detail=f"kind must be one of {VALID_KINDS}")
    if not 1 <= body.weight <= 10:
        raise HTTPException(status_code=400, detail="weight 1-10")
    if body.max_per_rail is not None and body.max_per_rail < 1:
        raise HTTPException(status_code=400, detail="max_per_rail moet ≥1 of null zijn")

    r = await session.exec(sa_text(
        """
        INSERT INTO sources (name, url, kind, image_url, weight, max_per_rail, active, poll_interval_min)
        VALUES (:n, :u, CAST(:k AS content_kind), :img, :w, :mpr, :a, :poll)
        RETURNING id::text
        """
    ).bindparams(n=body.name, u=body.url, k=body.kind, img=body.image_url,
                 w=body.weight, mpr=body.max_per_rail, a=body.active,
                 poll=body.poll_interval_min))
    new_id = r.first()[0]
    if body.topic_slugs:
        await _set_source_topics(session, new_id, body.topic_slugs)
    await session.commit()
    return await _admin_source_row(session, new_id)


KIND_TO_FORMAT = {"rss": "article", "podcast": "podcast", "youtube": "video"}


def _feed_first_text(entry, *keys):
    for k in keys:
        v = entry.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, list) and v and isinstance(v[0], dict) and v[0].get("value"):
            return v[0]["value"].strip()
    return None


def _feed_media_url(entry):
    # Skip image-enclosures: veel RSS-feeds hangen featured images aan als enclosure.
    # Die horen in thumbnail_url, niet in media_url (die wordt als 'open original' link gebruikt).
    for enc in entry.get("enclosures") or []:
        if not enc.get("url"):
            continue
        t = (enc.get("type") or "").lower()
        if t.startswith("image/"):
            continue
        return enc["url"]
    if entry.get("media_content"):
        for mc in entry["media_content"]:
            if not mc.get("url"):
                continue
            t = (mc.get("type") or "").lower()
            if t.startswith("image/"):
                continue
            return mc["url"]
    return entry.get("link")


def _feed_thumb_url(entry):
    if entry.get("media_thumbnail"):
        return entry["media_thumbnail"][0].get("url")
    # Per-episode itunes:image (podcasts) of generieke image-tag.
    v = entry.get("itunes_image") or entry.get("image")
    if isinstance(v, dict):
        return v.get("href") or v.get("url")
    if isinstance(v, str):
        return v
    return None


_OG_PATTERNS = [
    re.compile(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', re.I),
    re.compile(r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']twitter:image["\']', re.I),
]


from pipeline.articles import (
    extract_article_body as _extract_article_body,
    backfill_articles as _pipeline_backfill_articles,
)


_INBOX_SOURCE_NAME = "Inbox (handmatig)"
_PODCAST_PAGE_SOURCE = podcast_page.SOURCE_NAME

_SHORT_SUMMARY_SYSTEM = (
    "Je bent een curator van hoogwaardige content. Vat het artikel samen in het "
    "Nederlands, zakelijk maar warm, max 3 zinnen.\n\n"
    "Lever alleen de samenvatting, geen extra uitleg of JSON."
)

_LONG_SUMMARY_SYSTEM = (
    "Je bent een curator van hoogwaardige content. Vat onderstaande lange transcriptie "
    "gestructureerd samen in het Nederlands, zakelijk maar warm. Lever platte tekst "
    "(geen JSON, geen markdown-fences) in deze vorm:\n"
    "- 1 zin met het hoofdonderwerp\n"
    "- 3-5 bullets met de belangrijkste subonderwerpen (1 zin per bullet)\n"
    "- 1 zin met een conclusie of inzicht"
)

_ARTICLE_SUMMARY_SYSTEM = (
    "Je bent een curator van hoogwaardige content. Vat dit artikel inhoudelijk samen "
    "in het Nederlands, zakelijk maar warm. Lever platte tekst (geen JSON, geen "
    "markdown-fences) in deze vorm:\n"
    "- 1 zin met de kern van het artikel\n"
    "- 2-5 bullets met de belangrijkste punten, argumenten of voorbeelden (1 zin per bullet)\n"
    "- 1 zin met de conclusie of het inzicht dat blijft hangen\n\n"
    "Pas het aantal bullets aan op de rijkdom van het artikel; liever 2 rake bullets "
    "dan 5 opgerekte."
)

# Minimaal aantal chars in de geëxtraheerde body voordat lesson-distill draait.
# Beschermt tegen oppervlakkige/verzonnen lessen op een RSS-teaser i.p.v. full-text.
ARTICLE_MIN_BODY_FOR_LESSONS = int(os.environ.get('ARTICLE_MIN_BODY_FOR_LESSONS', 800))
# Van de lokale Qwen (stroom-bulk) krijgen Stroom, okavango en samenvat-agent
# samen 2 verzoeken tegelijk; een derde wacht. Direct na de :01-cron wachtte
# distill zo >180s (de call_llm-default) en kreeg ~7% van de artikelen nooit
# lessen. Los duurde de call ~20-25s op Qwen3.8; op Qwen4, dat standaard langer
# nadenkt, is dat nog niet gemeten.
DISTILL_TIMEOUT_SEC = float(os.environ.get('DISTILL_TIMEOUT_SEC', 420))


def _pick_summary_route(raw: str, duration_seconds: int | None,
                        is_article: bool = False) -> dict:
    """Kies model + trim + prompt op basis van content-type en lengte.

    Tekstartikelen (type='rss') krijgen een eigen gestructureerde prompt los van
    de transcript-routing; voor lange artikelen (>20k chars) gaat het naar het
    cloud-model met groot context-window.

    Transcripties (podcast/video): lange transcripties (> 10 min, of >20k chars
    als duration onbekend) gaan naar een cloud-model met groot context-window
    i.p.v. de lokale 12k-trim. Geeft betere samenvattingen voor 3-uur Acquired e.d.
    """
    if is_article:
        is_long = len(raw) >= LONG_TRANSCRIPT_CHAR_FALLBACK
        return {
            "model": LONG_TRANSCRIPT_MODEL if is_long else "stroom-bulk",
            "cleaned": re.sub(r"\s+", " ", raw).strip()[
                :(LONG_TRANSCRIPT_MAX_CHARS if is_long else 12000)],
            "system_prompt": _ARTICLE_SUMMARY_SYSTEM,
            "timeout": LONG_TRANSCRIPT_TIMEOUT_SEC if is_long else 180.0,
            "is_long": is_long,
        }
    duration = duration_seconds or 0
    is_long = (duration >= LONG_TRANSCRIPT_DURATION_SECONDS
               or len(raw) >= LONG_TRANSCRIPT_CHAR_FALLBACK)
    if is_long:
        return {
            "model": LONG_TRANSCRIPT_MODEL,
            "cleaned": re.sub(r"\s+", " ", raw).strip()[:LONG_TRANSCRIPT_MAX_CHARS],
            "system_prompt": _LONG_SUMMARY_SYSTEM,
            "timeout": LONG_TRANSCRIPT_TIMEOUT_SEC,
            "is_long": True,
        }
    return {
        "model": "stroom-bulk",
        "cleaned": re.sub(r"\s+", " ", raw).strip()[:12000],
        "system_prompt": _SHORT_SUMMARY_SYSTEM,
        "timeout": 180.0,
        "is_long": False,
    }


async def _summarize_with_retry(llm_service, model: str, messages: list, *,
                                temperature: float, timeout: float,
                                attempts: int = SUMMARIZE_MAX_ATTEMPTS) -> str:
    """`call_llm` met retry+backoff op transiente fouten.

    Transient = HTTP 429 / 5xx (incl. de 502 die `call_llm` gooit bij lege
    content) en netwerk-/timeout-fouten. Niet-transiente 4xx (bv. 400 bad
    request) bubbelen direct, want die lossen niet op met opnieuw proberen.

    Stuurt geen denkstand mee: samenvattingen zijn Nederlands proza, dus die
    draaien op de standaard van de host.
    """
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await llm_service.call_llm(
                model, messages, temperature=temperature, timeout=timeout)
        except HTTPException as exc:
            transient = exc.status_code == 429 or exc.status_code >= 500
            if not transient or attempt == attempts:
                raise
            last_exc = exc
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            if attempt == attempts:
                raise
            last_exc = exc
        backoff = min(SUMMARIZE_RETRY_BASE_SEC * (2 ** (attempt - 1)), 30.0)
        print(f"[sum-retry] {model} poging {attempt}/{attempts} faalde "
              f"({last_exc}); retry over {backoff:.0f}s", flush=True)
        await asyncio.sleep(backoff)
    # Onbereikbaar (laatste poging raise't al), maar voor de typechecker:
    raise last_exc if last_exc else RuntimeError("summarize-retry zonder resultaat")


async def _summarize_single_item(item_id: str, llm_service, async_session_maker, http_client=None) -> bool:
    """Summarize a single item (article/podcast/video with transcript).

    Voor items uit de Inbox-bron wordt na summarize ook lesson-distill
    gedraaid (binnen dezelfde worker — telt mee voor concurrency-budget).

    Args:
        http_client: Optional httpx.AsyncClient for quality-scorer calls.
                    If not provided, quality scoring is skipped.
    """
    try:
        async with async_session_maker() as bg:
            r = await bg.exec(sa_text("""
                SELECT i.title, i.transcript, i.description, i.type::text, s.name,
                       i.duration_seconds
                FROM items i JOIN sources s ON s.id = i.source_id
                WHERE i.id = CAST(:i AS uuid)
            """).bindparams(i=item_id))
            row = r.first()
            if not row:
                return False
            title = row[0]
            raw = (row[1] or "").strip() or re.sub(r"<[^>]+>", " ", row[2] or "").strip()
            article_body = (row[1] or "").strip()
            kind = row[3]
            source_name = row[4]
            duration_seconds = row[5]
            is_article = kind == "rss"
            if not raw:
                await bg.exec(sa_text(
                    "UPDATE items SET processing_status='ready'::processing_status, queued_at=NULL "
                    "WHERE id = CAST(:i AS uuid)"
                ).bindparams(i=item_id))
                await bg.commit()
                return True

        route = _pick_summary_route(raw, duration_seconds, is_article=is_article)
        actual_model = route["model"]
        fallback_summary_prompt = _ARTICLE_SUMMARY_SYSTEM if is_article else _SHORT_SUMMARY_SYSTEM
        try:
            response = await _summarize_with_retry(llm_service, route["model"], [
                {"role": "system", "content": route["system_prompt"]},
                {"role": "user", "content": f"Titel: {title}\n\nTekst: {route['cleaned']}"},
            ], temperature=0.3, timeout=route["timeout"])
        except Exception as exc:
            if not route["is_long"]:
                raise
            print(f"[sum-worker] long-context model {route['model']} faalde voor "
                  f"{item_id}: {exc} — fallback naar stroom-bulk truncated", flush=True)
            fallback_cleaned = re.sub(r"\s+", " ", raw).strip()[:12000]
            response = await _summarize_with_retry(llm_service, "stroom-bulk", [
                {"role": "system", "content": fallback_summary_prompt},
                {"role": "user", "content": f"Titel: {title}\n\nTekst: {fallback_cleaned}"},
            ], temperature=0.3, timeout=180.0)
            actual_model = f"{route['model']}-fallback-bulk"

        summary = response.strip() if response else ""

        # Get quality score from dedicated service (fail open)
        quality_score = None
        if http_client and summary:
            quality_score = await _score_with_quality_scorer(http_client, summary, title)
            if quality_score:
                print(f"[sum-worker] scored {item_id}: {quality_score}/10")

        # Summary altijd, score alleen als de huidige score van het systeem is:
        # een handmatige PATCH tijdens summarize/scoring blijft staan. Eén
        # transactie, dus de score hoort altijd bij de summary van deze run.
        async with async_session_maker() as bg:
            await bg.exec(sa_text(
                "UPDATE items SET summary=:s, summary_model=:m, "
                "summary_generated_at=now(), processing_status='ready'::processing_status, "
                "queued_at=NULL WHERE id = CAST(:i AS uuid)"
            ).bindparams(s=summary, m=actual_model, i=item_id))
            await bg.exec(sa_text(
                "UPDATE items SET quality_score=:q, quality_score_reason='auto', "
                "quality_score_updated_at=now() "
                f"WHERE id = CAST(:i AS uuid) AND {_auto_score_guard()}"
            ).bindparams(q=quality_score, i=item_id))
            await bg.commit()

        # Lesson-distill voor tekstartikelen (en handmatige Inbox-items), mits de
        # full-text echt geëxtraheerd is — niet alleen een RSS-teaser, anders
        # krijg je oppervlakkige/verzonnen lessen. _distill_lessons_for_item slaat
        # zelf over als het item al lessen heeft (idempotent bij retry).
        # Best-effort en los van de worker: de summary staat al, en een trage
        # distill mag de queue (en de worker-heartbeat) niet ophouden.
        if ((is_article or source_name in (_INBOX_SOURCE_NAME, _PODCAST_PAGE_SOURCE))
                and len(article_body) >= ARTICLE_MIN_BODY_FOR_LESSONS):
            _spawn_distill(item_id, summary, article_body, llm_service, async_session_maker,
                           **(podcast_page.LESSONS if source_name == _PODCAST_PAGE_SOURCE else {}))

        return True
    except Exception as exc:
        try:
            async with async_session_maker() as bg:
                await bg.exec(sa_text(
                    "UPDATE items SET processing_status='failed'::processing_status, "
                    "processing_error=:e, queued_at=NULL WHERE id = CAST(:i AS uuid)"
                ).bindparams(e=f"summarize: {exc}"[:500], i=item_id))
                await bg.commit()
        except Exception:
            pass
        return False


_distill_tasks: set[asyncio.Task] = set()
# Max gelijktijdige distills richting de gedeelde host-Qwen.
_distill_sem = asyncio.Semaphore(2)


def _spawn_distill(item_id: str, summary: str, article_body: str,
                   llm_service, async_session_maker, **options) -> None:
    async def _run():
        try:
            async with _distill_sem:
                await _distill_lessons_for_item(item_id, summary, article_body,
                                                llm_service, async_session_maker, **options)
        except Exception as exc:
            print(f"[sum-worker] distill faalde voor {item_id}: {exc!r}", flush=True)

    task = asyncio.create_task(_run())
    _distill_tasks.add(task)  # referentie houden, anders kan GC de task opruimen
    task.add_done_callback(_distill_tasks.discard)


async def _distill_lessons_for_item(item_id: str, summary: str, article_body: str,
                                     llm_service, async_session_maker, *, system: str | None = None,
                                     model: str = "stroom-bulk", max_chars: int = 18000) -> int:
    """Genereer kernlessen via LLM en sla ze op. Returnt aantal inserted.

    `system`, `model` en `max_chars` zijn er voor bronnen met een eigen lessenopdracht.

    Idempotent: als het item al lessen heeft (bv. door een eerdere run) wordt
    niets gedaan — voorkomt duplicaten én behoudt eerder gegeven ratings.
    """
    body_text = article_body.strip()[:max_chars]
    if not body_text:
        return 0
    async with async_session_maker() as bg:
        existing = (await bg.exec(sa_text(
            "SELECT count(*) FROM lessons WHERE item_id = CAST(:i AS uuid)"
        ).bindparams(i=item_id))).first()
        if existing and existing[0]:
            return 0
    system = system or (
        "Je destilleert kernlessen uit een bron (artikel). "
        "Lever concrete, bruikbare lessen die de kern van het artikel vangen.\n\n"
        "Output: strikt JSON, vorm: {\"lessons\": [{\"title\": \"…\", \"body\": \"…\"}]}\n"
        "- title: korte kop (4-8 woorden)\n"
        "- body: 1-3 zinnen, concreet en bruikbaar\n"
        "Maximaal 5 lessen. Liever 0 dan oppervlakkig."
    )
    # Geen denkstand: JSON, maar de lessen zelf zijn Nederlands proza.
    raw = await llm_service.call_llm(
        model,
        [{"role": "system", "content": system},
         {"role": "user", "content": f"Samenvatting: {summary}\n\nArtikel tekst:\n{body_text}"}],
        temperature=0.4, response_format="json_object", timeout=DISTILL_TIMEOUT_SEC,
    )
    import json as _json
    from services.llm_service import parse_llm_json
    try:
        data = parse_llm_json(raw)
        new_lessons = data.get("lessons", []) or []
    except (_json.JSONDecodeError, AttributeError):
        return 0

    inserted = 0
    async with async_session_maker() as bg:
        for idx, entry in enumerate(new_lessons, start=1):
            t = (entry.get("title") or "").strip()
            b = (entry.get("body") or "").strip()
            if not t or not b:
                continue
            await bg.exec(sa_text(
                "INSERT INTO lessons (item_id, idx, title, body) "
                "VALUES (CAST(:i AS uuid), :idx, :t, :b)"
            ).bindparams(i=item_id, idx=idx, t=t, b=b))
            inserted += 1
        if inserted:
            await bg.commit()
    return inserted


async def _scrape_og_image(client: httpx.AsyncClient, url: str) -> Optional[str]:
    """Fetch URL, return og:image / twitter:image. Best-effort: returns None on any failure."""
    if not url:
        return None
    try:
        r = await _safe_get(
            client,
            url,
            headers={"User-Agent": "StroomBot/1.0 (+image-ingest)"},
            timeout=8.0,
        )
        if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
            return None
        head = r.text[:200_000]
        for pat in _OG_PATTERNS:
            m = pat.search(head)
            if m:
                img = m.group(1).strip()
                if img.startswith("//"):
                    return "https:" + img
                if img.startswith("/"):
                    from urllib.parse import urljoin
                    return urljoin(url, img)
                return img
    except Exception:
        return None
    return None


async def _refresh_one(session, src) -> dict:
    """Fetch src's feed, upsert items, return {inserted, checked, error?}."""
    import feedparser
    from datetime import datetime, timezone

    # SSRF-guard: safe_get hieronder valideert de URL én elke redirect-hop
    # tegen intern-adres-misbruik. De upfront assert_public_url is een vroege
    # short-circuit voordat we een connectie openen.
    try:
        await assert_public_url(src.url)
    except UnsafeURLError as exc:
        await session.exec(sa_text(
            "UPDATE sources SET last_polled_at = now(), last_poll_status = :st "
            "WHERE id = CAST(:i AS uuid)"
        ).bindparams(st=f"error: {str(exc)[:120]}", i=str(src.id)))
        return {"inserted": 0, "checked": 0, "error": str(exc)}

    # Fetch via httpx met harde timeout (30s). feedparser.parse(url) doet zelf
    # een synchrone urllib-fetch zonder timeout in de gedeelde default
    # ThreadPoolExecutor; een host die de connectie accepteert maar nooit
    # antwoordt wedged die thread permanent — asyncio.wait_for(90s) cancelt de
    # coroutine maar kan de OS-thread niet doden. Zodra de ~12 executor-threads
    # vol zitten met gewedgede fetches, blokkeert élke volgende refresh (ook
    # naar gezonde feeds) op een vrije thread → uniform 90s-stall. Bytes aan
    # feedparser.parse geven = geen ongetimede netwerk-call meer in de
    # executor; die parset enkel gedownloade bytes (snel, begrensd). Zelfde
    # patroon als _backfill_one (main.py:~2289).
    try:
        resp = await _safe_get(
            app.state.http_client,
            src.url,
            headers={"User-Agent": "StroomBot/1.0 (+refresh)"},
            timeout=30.0,
        )
        resp.raise_for_status()
        feed_bytes = resp.content
    except Exception as e:
        # repr(e) maakt het exceptie-type zichtbaar — str(e) is vaak leeg
        # (bijv. ConnectError/ReadError), net als bij quality_service.score_quality.
        await session.exec(sa_text(
            "UPDATE sources SET last_polled_at = now(), last_poll_status = :st "
            "WHERE id = CAST(:i AS uuid)"
        ).bindparams(st=f"error: fetch: {repr(e)[:200]}", i=str(src.id)))
        return {"inserted": 0, "checked": 0, "error": f"fetch: {repr(e)}"}

    feed = await asyncio.get_event_loop().run_in_executor(None, feedparser.parse, feed_bytes)
    if feed.bozo and not feed.entries:
        err = str(getattr(feed, "bozo_exception", "unknown"))
        await session.exec(sa_text(
            "UPDATE sources SET last_polled_at = now(), last_poll_status = :st "
            "WHERE id = CAST(:i AS uuid)"
        ).bindparams(st=f"error: {err[:120]}", i=str(src.id)))
        return {"inserted": 0, "checked": 0, "error": err}

    fmt = KIND_TO_FORMAT.get(src.kind, "article")
    inserted = 0
    for entry in feed.entries[:20]:
        ext_id = entry.get("id") or entry.get("link")
        if not ext_id:
            continue
        title = _feed_first_text(entry, "title") or "(untitled)"
        desc = _feed_first_text(entry, "summary", "description")
        author = _feed_first_text(entry, "author")
        published = None
        st = entry.get("published_parsed") or entry.get("updated_parsed")
        if st:
            published = datetime(*st[:6], tzinfo=timezone.utc)

        media = _feed_media_url(entry)
        thumb = _feed_thumb_url(entry)
        # Geen feed-thumbnail én een artikel-URL → og:image scrapen.
        # Skip podcasts (media_url is audio) en youtube (heeft eigen thumb pad).
        if not thumb and media and src.kind == "rss":
            thumb = await _scrape_og_image(app.state.http_client, media)

        r = await session.exec(sa_text(
            """
            INSERT INTO items
                (source_id, external_id, type, format, title, description,
                 author, media_url, thumbnail_url, published_at,
                 processing_status, status)
            VALUES (CAST(:s AS uuid), :e, CAST(:k AS content_kind), CAST(:f AS item_format),
                    :t, :d, :a, :m, :th, :p, 'ready', 'new')
            ON CONFLICT (source_id, external_id) DO NOTHING
            RETURNING id::text
            """
        ).bindparams(s=str(src.id), e=ext_id, k=src.kind, f=fmt, t=title, d=desc,
                     a=author, m=media, th=thumb, p=published))
        row = r.first()
        if not row:
            continue
        new_item_id = row[0]
        await session.exec(sa_text(
            """
            INSERT INTO item_topics (item_id, topic_id)
            SELECT CAST(:i AS uuid), st.topic_id
            FROM source_topics st WHERE st.source_id = CAST(:s AS uuid)
            """
        ).bindparams(i=new_item_id, s=str(src.id)))
        inserted += 1

        # Voor articles: full body via trafilatura, opslaan in transcript.
        # Best-effort: bij failure blijft description de fallback.
        if fmt == "article" and media:
            body = await _extract_article_body(app.state.http_client, media)
            if body:
                await session.exec(sa_text(
                    "UPDATE items SET transcript = :t WHERE id = CAST(:i AS uuid)"
                ).bindparams(t=body, i=new_item_id))

    await session.exec(sa_text(
        "UPDATE sources SET last_polled_at = now(), last_poll_status = :st "
        "WHERE id = CAST(:i AS uuid)"
    ).bindparams(st=f"refreshed: {inserted} new", i=str(src.id)))
    return {"inserted": inserted, "checked": len(feed.entries[:20])}


@app.post("/admin/sources/{source_id}/refresh")
async def admin_refresh_source(source_id: str,
                               session=Depends(get_async_session),
                               user=Depends(require_user)):
    """Pull latest items from this source's feed and insert new ones."""
    src = await _admin_source_row(session, source_id)
    result = await _refresh_one(session, src)
    if "error" in result:
        await session.commit()
        raise HTTPException(status_code=502, detail=f"Feed parse error: {result['error']}")
    await session.commit()
    return {"ok": True, **result}


async def _backfill_one(session, src, target_new: int) -> dict:
    """Parse the full feed and insert up to `target_new` items not yet in DB.

    Unlike _refresh_one which caps at the first 20 feed entries, this iterates
    every entry — so for feeds that ship the full archive (most podcasts) this
    pulls older episodes. Stops as soon as `target_new` new items have been
    inserted; relies on ON CONFLICT DO NOTHING to skip what's already stored.
    """
    import feedparser
    from datetime import datetime, timezone

    # Fetch via httpx so we get a hard timeout (feedparser's default urllib
    # call can hang on slow podcast hosts).
    try:
        resp = await _safe_get(
            app.state.http_client,
            src.url,
            headers={"User-Agent": "StroomBot/1.0 (+backfill)"},
            timeout=30.0,
        )
        resp.raise_for_status()
        feed_bytes = resp.content
    except Exception as e:
        return {"inserted": 0, "checked": 0, "feed_total": 0, "error": f"fetch: {e}"}

    feed = await asyncio.get_event_loop().run_in_executor(None, feedparser.parse, feed_bytes)
    if feed.bozo and not feed.entries:
        return {"inserted": 0, "checked": 0, "feed_total": 0,
                "error": str(getattr(feed, "bozo_exception", "unknown"))}

    fmt = KIND_TO_FORMAT.get(src.kind, "article")
    inserted = 0
    checked = 0
    for entry in feed.entries:
        if inserted >= target_new:
            break
        checked += 1
        ext_id = entry.get("id") or entry.get("link")
        if not ext_id:
            continue
        title = _feed_first_text(entry, "title") or "(untitled)"
        desc = _feed_first_text(entry, "summary", "description")
        author = _feed_first_text(entry, "author")
        published = None
        st = entry.get("published_parsed") or entry.get("updated_parsed")
        if st:
            published = datetime(*st[:6], tzinfo=timezone.utc)

        media = _feed_media_url(entry)
        thumb = _feed_thumb_url(entry)
        # Skip og:image scrape during backfill — synchronous and slow.

        r = await session.exec(sa_text(
            """
            INSERT INTO items
                (source_id, external_id, type, format, title, description,
                 author, media_url, thumbnail_url, published_at,
                 processing_status, status)
            VALUES (CAST(:s AS uuid), :e, CAST(:k AS content_kind), CAST(:f AS item_format),
                    :t, :d, :a, :m, :th, :p, 'ready', 'new')
            ON CONFLICT (source_id, external_id) DO NOTHING
            RETURNING id::text
            """
        ).bindparams(s=str(src.id), e=ext_id, k=src.kind, f=fmt, t=title, d=desc,
                     a=author, m=media, th=thumb, p=published))
        row = r.first()
        if not row:
            continue
        new_item_id = row[0]
        await session.exec(sa_text(
            """
            INSERT INTO item_topics (item_id, topic_id)
            SELECT CAST(:i AS uuid), st.topic_id
            FROM source_topics st WHERE st.source_id = CAST(:s AS uuid)
            """
        ).bindparams(i=new_item_id, s=str(src.id)))
        inserted += 1

    return {"inserted": inserted, "checked": checked, "feed_total": len(feed.entries)}


class BackfillResult(BaseModel):
    inserted: int
    checked: int
    feed_total: int


@app.post("/sources/{source_id}/backfill", response_model=BackfillResult)
async def backfill_source(source_id: UUID,
                          count: int = Query(20, ge=1, le=100),
                          session=Depends(get_async_session),
                          user=Depends(require_user)):
    """Fetch the source's feed and insert up to `count` older items not yet in DB.

    Useful for podcasts/feeds that publish their full archive: lets the UI
    page back beyond what nightly polling has captured.
    """
    src = await _admin_source_row(session, str(source_id))
    result = await _backfill_one(session, src, target_new=count)
    if "error" in result:
        # No partial state to commit — _backfill_one returns early on fetch/parse
        # failure, before any INSERTs run.
        raise HTTPException(status_code=502, detail=f"Feed error: {result['error']}")
    await session.commit()
    return BackfillResult(
        inserted=result["inserted"],
        checked=result["checked"],
        feed_total=result["feed_total"],
    )


REFRESH_THUMB_BACKFILL_LIMIT = 100


async def _backfill_missing_thumbnails(session, limit: int) -> int:
    """Scrape og:image voor RSS-items die nog geen thumbnail hebben. Returns count gevuld."""
    rows = (await session.exec(sa_text(
        """
        SELECT i.id::text, i.media_url
        FROM items i
        WHERE i.thumbnail_url IS NULL
          AND i.media_url IS NOT NULL
          AND i.type = 'rss'::content_kind
        ORDER BY i.published_at DESC NULLS LAST
        LIMIT :lim
        """
    ).bindparams(lim=limit))).all()
    filled = 0
    for iid, url in rows:
        img = await _scrape_og_image(app.state.http_client, url)
        if img:
            await session.exec(sa_text(
                "UPDATE items SET thumbnail_url=:t WHERE id = CAST(:i AS uuid)"
            ).bindparams(t=img, i=iid))
            filled += 1
    if filled:
        await session.commit()
    return filled


async def _bg_backfill_thumbnails(limit: int):
    """Achter de response: nieuwe DB-sessie, scrape, commit. Best-effort, logged."""
    from core.db import async_session_maker
    try:
        async with async_session_maker() as bg_session:
            n = await _backfill_missing_thumbnails(bg_session, limit)
            print(f"[refresh-all bg] {n} thumbnails gevuld")
    except Exception as exc:
        print(f"[refresh-all bg] thumbnail backfill faalde: {exc}")


@app.post("/admin/sources/refresh-all")
async def admin_refresh_all(background_tasks: BackgroundTasks,
                            session=Depends(get_async_session),
                            user=Depends(require_user)):
    """Refresh every active source. Schedules thumbnail-backfill als achtergrondtaak.

    Zelfde watchdogs als /admin/cron/nightly: per-bron 90s + globale 1800s.
    Voorkomt dat één hangende feed de hele admin-actie bevriest (wat eerder
    gebeurde en de DB-pool liet vollopen met idle-in-transaction zombies).
    """
    async def _run() -> dict:
        r = await session.exec(sa_text(
            "SELECT id, name, kind::text, url FROM sources WHERE active ORDER BY name"
        ))
        rows = r.all()
        total_inserted = 0
        total_checked = 0
        errors = 0
        per_source = []
        for row in rows:
            src = type("S", (), {"id": row[0], "name": row[1], "kind": row[2], "url": row[3]})
            try:
                res = await asyncio.wait_for(_refresh_one(session, src), timeout=90.0)
                await session.commit()
            except asyncio.TimeoutError:
                await session.rollback()
                res = {"inserted": 0, "checked": 0, "error": "timeout na 90s"}
                print(f"[refresh-all] {row[1]} timeout na 90s — overgeslagen", flush=True)
            except Exception as e:
                await session.rollback()
                res = {"inserted": 0, "checked": 0, "error": str(e)[:200]}
            if "error" in res:
                errors += 1
            total_inserted += res.get("inserted", 0)
            total_checked += res.get("checked", 0)
            per_source.append({"name": row[1], **res})

        background_tasks.add_task(_bg_backfill_thumbnails, REFRESH_THUMB_BACKFILL_LIMIT)

        return {
            "ok": True,
            "sources": len(rows),
            "errors": errors,
            "inserted": total_inserted,
            "checked": total_checked,
            "thumbnails_scheduled": REFRESH_THUMB_BACKFILL_LIMIT,
            "per_source": per_source,
        }

    try:
        return await asyncio.wait_for(_run(), timeout=1800.0)
    except asyncio.TimeoutError:
        try:
            await session.rollback()
        except Exception:
            pass
        print("[refresh-all] timeout na 1800s — afgekapt", flush=True)
        return {
            "ok": False,
            "error": "timeout: refresh-all exceeded 1800 seconds",
        }


@app.post("/admin/sources/backfill-stale")
async def admin_sources_backfill_stale(stale_days: int = Query(5, ge=1, le=90),
                                       session=Depends(get_async_session)):
    """Ververs álle actieve bronnen waarvan last_polled_at ouder is dan
    `stale_days` dagen (of NULL — nog nooit gepolld). Bedoeld als
    'inhaalronde' nadat de nightly een tijd niet heeft gedraaid (zoals
    het 2026-06-20 incident). Per-bron 90s watchdog + globale 1800s —
    dezelfde bescherming als /admin/cron/nightly.

    In tegenstelling tot /admin/cron/nightly doet deze endpoint géén
    transcribe/summarize/digest-stappen: alleen feed-pull, items
    invoegen, last_polled_at bijwerken. De workers pikken de nieuwe
    'ready'/'new' items vanzelf op bij de volgende nightly-kick, of je
    draait daarna apart /admin/cron/summarize-articles etc.

    Auth: internal token (zelfde als nightly).
    """
    threshold_days = stale_days

    async def _run() -> dict:
        rows = (await session.exec(sa_text(f"""
            SELECT id, name, kind::text, url,
                   EXTRACT(EPOCH FROM (now() - last_polled_at))::int AS age_s
            FROM sources
            WHERE active
              AND (last_polled_at IS NULL
                   OR last_polled_at < now() - interval '{threshold_days} days')
            ORDER BY last_polled_at NULLS FIRST, name
        """))).all()
        refreshed = 0
        errors = 0
        inserted_total = 0
        skipped_recent = 0
        per_source = []
        for row in rows:
            src = type("S", (), {"id": row[0], "name": row[1], "kind": row[2], "url": row[3]})
            try:
                res = await asyncio.wait_for(_refresh_one(session, src), timeout=90.0)
                await session.commit()
                refreshed += 1
                inserted_total += res.get("inserted", 0)
                if "error" in res:
                    errors += 1
            except asyncio.TimeoutError:
                await session.rollback()
                errors += 1
                print(f"[backfill-stale] {row[1]} timeout na 90s — overgeslagen", flush=True)
            except Exception as exc:
                await session.rollback()
                errors += 1
                print(f"[backfill-stale] {row[1]} faalde: {exc}", flush=True)
            per_source.append({
                "name": row[1],
                "kind": row[2],
                "age_seconds_before": row[4],
                **({"inserted": res.get("inserted", 0)} if "res" in locals() else {"error": "timeout"}),
            })

        return {
            "ok": True,
            "stale_days": threshold_days,
            "candidates": len(rows),
            "sources_refreshed": refreshed,
            "refresh_errors": errors,
            "new_items_inserted": inserted_total,
            "per_source": per_source,
        }

    try:
        return await asyncio.wait_for(_run(), timeout=1800.0)
    except asyncio.TimeoutError:
        try:
            await session.rollback()
        except Exception:
            pass
        print("[backfill-stale] timeout na 1800s — afgekapt", flush=True)
        return {
            "ok": False,
            "error": "timeout: backfill-stale exceeded 1800 seconds",
        }


CRON_WEIGHT_MIN = 5
CRON_MAX_TRANSCRIBE_ATTEMPTS = 3
CRON_SKIP_ATTEMPTS = 99  # sentinel: items met deze waarde worden nooit meer geprobeerd
CRON_STUCK_ACTIVE_MIN = 5  # heartbeat-timeout: actief item zonder ping voor N min = écht hangend.
                           # Hergebruikt als minimum-leeftijd voor queue-items vóór ze als 'stalled'
                           # kunnen tellen (anders zou net-binnen-gequeued tijdens een API-restart-blip
                           # direct gefaald worden).
CRON_NIGHTLY_HOURS = 24 * 7  # nightly kijkt 7 dagen terug — vangnet voor items die door piek/restart gemist zijn


async def _cron_unstuck(session) -> int:
    """Reset items stuck in queues/processing.

    Strategie:
    - Actief-bezig items (transcribing/summarizing): meet liveness via heartbeat.
      Geen ping voor N min = hangend.
    - In-queue items: wachten is OK zolang er ergens een actief item is met
      verse heartbeat. Pas als de pipeline werkelijk stil staat (geen enkele
      heartbeat in N min) gelden queue-items als 'stalled'. Dit voorkomt
      false-positives bij grote batches/lange podcasts waar semaphore=1 een
      uur queue-wachttijd makkelijk legitiem maakt.

    Self-clean: aan het begin terminaten we andere stroom-api connecties die
    langer dan 5 min in 'idle in transaction' zitten. Dat zijn zombies van
    vorige cron-runs die ergens halverwege _refresh_one zijn blijven hangen
    (bv. door een langzame feed-HTTP-call of een crash mid-request). Zonder
    deze stap lekken ze elke nacht opnieuw een connectie en na een paar dagen
    zit de pool vol — exact het probleem dat 2026-06-20 tot een vastgelopen
    nightly leidde. De eigen connectie wordt expliciet uitgesloten.
    """
    try:
        r_zombies = await session.exec(sa_text("""
            SELECT count(*) FROM pg_stat_activity
            WHERE datname = current_database()
              AND pid <> pg_backend_pid()
              AND state = 'idle in transaction'
              AND query_start < now() - interval '5 minutes'
        """))
        n_zombies = r_zombies.scalar() or 0
        if n_zombies:
            print(f"[cron-unstuck] terminating {n_zombies} zombie "
                  f"idle-in-transaction sessie(s) ouder dan 5 min", flush=True)
            await session.exec(sa_text("""
                SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                WHERE datname = current_database()
                  AND pid <> pg_backend_pid()
                  AND state = 'idle in transaction'
                  AND query_start < now() - interval '5 minutes'
            """))
            await session.commit()
    except Exception as exc:
        # pg_terminate mag de rest van _cron_unstuck nooit breken — als de
        # postgres-versie geen current_database() kent of perms ontbreken,
        # log het en ga door met de echte unstuck-stappen.
        print(f"[cron-unstuck] zombie-clean faalde (genegeerd): {exc}", flush=True)
        try:
            await session.rollback()
        except Exception:
            pass

    # Actief-bezig items: liveness-check via heartbeat
    r_active = await session.exec(sa_text(f"""
        UPDATE items SET
          processing_status = 'failed'::processing_status,
          processing_error = 'no heartbeat > {CRON_STUCK_ACTIVE_MIN} min — auto-reset by cron'
        WHERE processing_status IN
              ('transcribing'::processing_status, 'summarizing'::processing_status)
          AND queued_at IS NOT NULL
          AND COALESCE(last_progress_at, queued_at) < now() - interval '{CRON_STUCK_ACTIVE_MIN} minutes'
    """))
    n_active = r_active.rowcount or 0

    # In-queue items: alleen 'stalled' als de pipeline werkelijk stil staat.
    # Twee onafhankelijke liveness-signalen moeten BEIDE dood zijn:
    #  1. geen actief item met verse last_progress_at (SQL, hieronder), én
    #  2. geen worker-loop-heartbeat in de laatste N min (Python-global).
    # Signaal 2 is cruciaal bij mem-gate-druk: dan claimt niemand iets (dus geen
    # actief item), maar de workers LEVEN — ze pollen alleen en wachten op RAM.
    # Zonder deze check faalde de watchdog elke ronde de hele getemperde wachtrij.
    workers_alive = (time.time() - _worker_heartbeat_at) < CRON_STUCK_ACTIVE_MIN * 60
    n_queued_stalled = 0
    if workers_alive:
        print(f"[cron-unstuck] queue-stall-check overgeslagen — workers leven "
              f"(heartbeat {time.time() - _worker_heartbeat_at:.0f}s geleden, "
              f"waarschijnlijk mem-gated)", flush=True)
    else:
        r_queued = await session.exec(sa_text(f"""
            UPDATE items SET
              processing_status = 'failed'::processing_status,
              processing_error = 'queue stalled (no active workers) — auto-reset by cron'
            WHERE processing_status IN
                  ('queued'::processing_status, 'transcribe_queued'::processing_status,
                   'summarize_queued'::processing_status)
              AND queued_at IS NOT NULL
              AND queued_at < now() - interval '{CRON_STUCK_ACTIVE_MIN} minutes'
              AND NOT EXISTS (
                SELECT 1 FROM items active
                WHERE active.processing_status IN
                      ('transcribing'::processing_status, 'summarizing'::processing_status)
                  AND active.last_progress_at IS NOT NULL
                  AND active.last_progress_at > now() - interval '{CRON_STUCK_ACTIVE_MIN} minutes'
              )
        """))
        n_queued_stalled = r_queued.rowcount or 0
    n = n_active + n_queued_stalled

    # Reset topic digests stuck in queue (worker crasht voordat generatie begint)
    # Dit kan gebeuren als de API herstart terwijl een digest in de wachtrij staat
    r2 = await session.exec(sa_text("""
        UPDATE topic_digests SET is_generating=false, error='wachtrij timeout — worker crashed?'
        WHERE is_generating=true AND generation_started_at IS NULL
          AND queued_at < now() - interval '4 hours'
    """))
    n += r2.rowcount or 0

    # Reset lessons digests stuck in queue
    r3 = await session.exec(sa_text("""
        UPDATE lessons_digests SET is_generating=false, error='wachtrij timeout — worker crashed?'
        WHERE is_generating=true AND generation_started_at IS NULL
          AND queued_at < now() - interval '4 hours'
    """))
    n += r3.rowcount or 0

    await session.commit()
    return n


async def _cron_queue_transcribes(session, *, content_kind: str,
                                  hours: Optional[int] = None,
                                  weight_min: int = CRON_WEIGHT_MIN,
                                  limit: Optional[int] = None) -> int:
    """Mark items as queued for transcription (A2 GPU). Increments transcribe_attempts.

    `content_kind`: 'podcast' or 'youtube'.
    `hours`: only items published in last N hours, or None for all-time backlog.

    Hard cap: nooit meer dan TRANSCRIBE_QUEUE_MAX_DEPTH items totaal in
    de pipeline (queued + transcribing). Bij volle queue: 0.
    """
    r = await session.exec(sa_text(
        "SELECT COUNT(*) FROM items WHERE processing_status IN "
        "('transcribe_queued'::processing_status, 'transcribing'::processing_status)"
    ))
    in_flight = r.first()[0] or 0
    available = max(0, TRANSCRIBE_QUEUE_MAX_DEPTH - in_flight)
    if available == 0:
        print(f"[cron] transcribe-queue vol ({in_flight}/{TRANSCRIBE_QUEUE_MAX_DEPTH}), "
              f"niets gequeued voor {content_kind}", flush=True)
        return 0
    effective_limit = min(limit, available) if limit else available

    where_age = "AND i.published_at >= now() - (:hrs * interval '1 hour')" if hours is not None else ""
    sql = """
        WITH picks AS (
          SELECT i.id
          FROM items i
          JOIN sources s ON s.id = i.source_id
          WHERE i.type = CAST(:kind AS content_kind)
            AND s.weight >= :wmin
            AND s.active
            AND (i.transcript IS NULL OR i.transcript = '')
            AND i.media_url IS NOT NULL AND i.media_url <> ''
            AND i.processing_status NOT IN
                ('transcribe_queued'::processing_status, 'transcribing'::processing_status,
                 'queued'::processing_status, 'summarizing'::processing_status)
            AND i.transcribe_attempts < :max_att
            """ + where_age + """
          ORDER BY s.weight DESC, i.published_at DESC
          LIMIT :lim
        )
        UPDATE items SET
          processing_status = 'transcribe_queued'::processing_status,
          queued_at = now(),
          processing_error = NULL,
          transcribe_attempts = transcribe_attempts + 1
        WHERE id IN (SELECT id FROM picks)
        RETURNING id
    """
    params: dict = {"kind": content_kind, "wmin": weight_min,
                    "max_att": CRON_MAX_TRANSCRIBE_ATTEMPTS, "lim": effective_limit}
    if hours is not None:
        params["hrs"] = hours
    r = await session.exec(sa_text(sql).bindparams(**params))
    n = len(r.all())
    await session.commit()
    return n


async def _cron_pick_articles_for_summary(session, *,
                                          hours: Optional[int] = None,
                                          weight_min: int = CRON_WEIGHT_MIN,
                                          limit: int = 200) -> list[str]:
    """Pick articles needing summary, pre-mark als 'summarize_queued'.

    Workers (zie _summarize_worker) draineren de queue. Cron flipt alleen
    statussen — geen background-task spawn.

    Hard cap: nooit meer dan SUMMARIZE_QUEUE_MAX_DEPTH items totaal in
    de pipeline (queued + summarizing). Bij volle queue: lege list.
    """
    r = await session.exec(sa_text(
        "SELECT COUNT(*) FROM items WHERE processing_status IN "
        "('summarize_queued'::processing_status, 'summarizing'::processing_status)"
    ))
    in_flight = r.first()[0] or 0
    available = max(0, SUMMARIZE_QUEUE_MAX_DEPTH - in_flight)
    if available == 0:
        print(f"[cron] summarize-queue vol ({in_flight}/{SUMMARIZE_QUEUE_MAX_DEPTH}), "
              f"niets gequeued", flush=True)
        return []
    effective_limit = min(limit, available)

    where_age = "AND i.published_at >= now() - (:hrs * interval '1 hour')" if hours is not None else ""
    sql = """
        WITH picks AS (
          SELECT i.id
          FROM items i
          JOIN sources s ON s.id = i.source_id
          WHERE i.format = 'article'::item_format
            AND s.weight >= :wmin
            AND s.active
            AND COALESCE(NULLIF(i.transcript, ''), NULLIF(i.description, '')) IS NOT NULL
            AND length(COALESCE(NULLIF(i.transcript, ''), NULLIF(i.description, ''))) >= 200
            AND (i.summary IS NULL OR i.summary = '')
            AND i.processing_status NOT IN
                ('summarize_queued'::processing_status, 'summarizing'::processing_status,
                 'queued'::processing_status, 'transcribing'::processing_status)
            """ + where_age + """
          ORDER BY s.weight DESC, i.published_at DESC
          LIMIT :lim
        )
        UPDATE items SET
          processing_status = 'summarize_queued'::processing_status,
          queued_at = now(),
          processing_error = NULL
        WHERE id IN (SELECT id FROM picks)
        RETURNING id::text
    """
    params: dict = {"wmin": weight_min, "lim": effective_limit}
    if hours is not None:
        params["hrs"] = hours
    r = await session.exec(sa_text(sql).bindparams(**params))
    ids = [row[0] for row in r.all()]
    await session.commit()
    return ids


async def _cron_kick_topic_digests(session, *, model: "DigestModel" = "cloud-kimi",
                                   window: str = "daily",
                                   min_age_hours: Optional[float] = None) -> int:
    """For every topic, mark its digest as is_generating and kick a bg task.

    Note: generation_started_at wordt pas gezet wanneer de task daadwerkelijk
    begint (binnen de semaphore), niet hier. Dit voorkomt false-positive stale
    detectie wanneer veel topics in de wachtrij staan.

    min_age_hours: sla een topic over als z'n digest recenter dan dit is. Zo
    draait de weekdigest ~wekelijks ondanks de dagelijkse cron (zelfherstellend)."""
    resolve_model(model)  # uitgefaseerd → fout vóór er digests in de wachtrij gaan
    window_hours = DIGEST_WINDOWS[window]
    rows = (await session.exec(sa_text(
        "SELECT id::text, slug, name FROM topics ORDER BY sort_order, name"
    ))).all()
    started = 0
    for tid, slug, name in rows:
        existing = (await session.exec(sa_text(
            "SELECT is_generating, generation_started_at, generated_at FROM topic_digests "
            "WHERE topic_id = CAST(:tid AS uuid) AND window_hours = :w"
        ).bindparams(tid=tid, w=window_hours))).first()
        # Skip als er al een digest bezig is of in de wachtrij staat:
        # - is_generating=true EN generation_started_at=NULL → in wachtrij, skip
        # - is_generating=true EN generation_started_at < 30 min geleden → actief bezig, skip
        # - is_generating=true EN generation_started_at > 30 min geleden → echte stale, mag opnieuw
        if existing and existing[0]:
            started_at = existing[1]
            if started_at is None:
                continue  # In wachtrij, andere worker pakt 'm
            if (datetime.now(started_at.tzinfo) - started_at).total_seconds() < DIGEST_GENERATION_STALE_MIN * 60:
                continue  # Actief bezig
        # Nog vers genoeg? Sla over (gebruikt voor de ~wekelijkse weekdigest).
        elif existing and min_age_hours is not None and existing[2] is not None:
            age_s = (datetime.now(existing[2].tzinfo) - existing[2]).total_seconds()
            if age_s < min_age_hours * 3600:
                continue
        if existing:
            # is_generating=true zetten, maar generation_started_at pas in de worker
            await session.exec(sa_text(
                "UPDATE topic_digests SET is_generating=true, generation_started_at=NULL, "
                "queued_at=now(), error=NULL "
                "WHERE topic_id = CAST(:tid AS uuid) AND window_hours = :w"
            ).bindparams(tid=tid, w=window_hours))
        else:
            # Insert zonder generation_started_at - die komt pas in de worker
            await session.exec(sa_text(
                "INSERT INTO topic_digests (topic_id, window_hours, is_generating, generation_started_at, queued_at) "
                "VALUES (CAST(:tid AS uuid), :w, true, NULL, now())"
            ).bindparams(tid=tid, w=window_hours))
        await session.commit()
        asyncio.create_task(_run_digest_generation(tid, name, slug, model, window_hours))
        started += 1
    return started


# Run-lock: voorkomt dat overlappende cron-aanroepen (de uurlijkse light-pas, de
# nachtelijke full, en handmatige triggers) tegelijk dezelfde refresh-loop draaien
# en de gedeelde httpx-pool leegtrekken — de contentie-spiraal die de transcribe-
# stap deed verhongeren. Eén actieve run tegelijk; een tweede aanroep no-opt direct.
# Single uvicorn-proces, dus een module-flag volstaat: er zit geen await tussen de
# check en de set, dus het is race-vrij in asyncio (geen DB-advisory-lock nodig).
_nightly_running = False


@app.post("/admin/cron/nightly")
async def admin_cron_nightly(light: bool = Query(False),
                             digests: bool = Query(True),
                             session=Depends(get_async_session)):
    """Nightly job: reset stuck → refresh sources → queue items.

    `light=true` (daytime-pas): alleen feeds verversen + artikelen samenvatten
    (cloud-vriendelijk). Slaat transcriptie (GPU/lokaal) én digests over — die
    blijven nachtwerk. Bedoeld om overdag uurlijks te draaien zodat summaries
    niet tot de volgende ochtend wachten, zonder de A2-GPU overdag te belasten.

    `digests=false`: wél transcripties queueen (full queue-vulling) maar de
    dag/week-digests overslaan — voor een hourly test-cron die de pipeline vaak
    draait zonder elke keer nieuwe digests te genereren. Digests lopen dan via
    een aparte dagelijkse full-run (zonder dit flag).

    Cron flipt alleen statussen naar *_queued. De worker pool draineert
    de queues vanzelf (bounded door SUMMARIZE_WORKERS + hard cap op
    queue-depth). Geen background-task spawn meer hier.

    Twee watchdogs beschermen tegen een hang-request:
    - Per-bron asyncio.wait_for(90s): één langzame feed kan niet de hele loop
      gijzelen. Bij timeout: rollback + refresh_errors++ + doorgaan.
    - Globale asyncio.wait_for(1800s): harde bovengrens voor de hele run. Bij
      timeout returnen we een JSON-error en laat de AsyncSession contextmanager
      een rollback doen — geen open transactie, geen pool-lek.

    Auth: internal token or admin session cookie.
    """
    global _nightly_running
    if _nightly_running:
        # Er draait al een run; niet nóg een concurrente refresh-loop starten.
        print(f"[cron] nightly al bezig — aanroep overgeslagen (light={light}, digests={digests})", flush=True)
        return {"ok": False, "skipped": "already_running", "light": light, "digests": digests}
    _nightly_running = True

    async def _run() -> dict:
        unstuck = await _cron_unstuck(session)

        # Refresh sources
        rows = (await session.exec(sa_text(
            "SELECT id, name, kind::text, url FROM sources WHERE active ORDER BY name"
        ))).all()
        refreshed = 0; refresh_errors = 0; inserted_total = 0
        for row in rows:
            src = type("S", (), {"id": row[0], "name": row[1], "kind": row[2], "url": row[3]})
            try:
                res = await asyncio.wait_for(_refresh_one(session, src), timeout=90.0)
                await session.commit()
                refreshed += 1
                inserted_total += res.get("inserted", 0)
                if "error" in res:
                    refresh_errors += 1
            except asyncio.TimeoutError:
                await session.rollback()
                refresh_errors += 1
                print(f"[cron] refresh {row[1]} timeout na 90s — overgeslagen", flush=True)
            except Exception as exc:
                await session.rollback()
                refresh_errors += 1
                print(f"[cron] refresh {row[1]} faalde: {exc}", flush=True)

        article_ids = await _cron_pick_articles_for_summary(session, hours=CRON_NIGHTLY_HOURS)

        # Tips-mining op nieuw getranscribeerde items: cloud-werk, dus ook in de
        # light-pas. Achtergrondtaak met eigen lock; telt niet mee in de 1800s-watchdog.
        tips_started = tips_service.spawn_tips_job(async_session_maker, LLMService(app.state.llm_client))

        # Lenzen ook in de light-pas: goedkoop (één query-embedding per lens) en
        # zo staan nieuwe items binnen het uur op inhoud in hun topic. Vóór de
        # digests, zodat die de verse lens-treffers meenemen.
        await session.commit()  # refresh_all rolt per mislukte lens terug
        lenses = await topic_lenses.refresh_all(session, app.state.http_client)

        if light:
            # Daytime-pas: GEEN transcriptie (GPU/lokaal) en GEEN digests — nachtwerk.
            podcasts_queued = videos_queued = digests_started = weekly_started = 0
        else:
            podcasts_queued = await _cron_queue_transcribes(session, content_kind="podcast", hours=CRON_NIGHTLY_HOURS)
            videos_queued = await _cron_queue_transcribes(session, content_kind="youtube", hours=CRON_NIGHTLY_HOURS)

            if digests:
                from routers.settings import _load as _load_settings
                _settings = await _load_settings(session)
                digests_started = await _cron_kick_topic_digests(session, model=_settings.digest, window="daily")
                # Weekdigest hoeft maar ~wekelijks: alleen (re)genereren als de bestaande
                # ouder is dan WEEKLY_MIN_AGE_HOURS. Componeert uit de dag-digests (goedkoop),
                # dus dit kan veilig elke nacht meeliften zonder de oude 19u-hang.
                weekly_model = _settings.digest_weekly or _settings.digest
                weekly_started = await _cron_kick_topic_digests(
                    session, model=weekly_model, window="weekly", min_age_hours=WEEKLY_MIN_AGE_HOURS,
                )
            else:
                # digests=false: queue wel, digests niet (hourly test-cron).
                digests_started = weekly_started = 0

        return {
            "ok": True,
            "light": light,
            "stuck_reset": unstuck,
            "sources_refreshed": refreshed,
            "refresh_errors": refresh_errors,
            "new_items_inserted": inserted_total,
            "podcasts_queued": podcasts_queued,
            "videos_queued": videos_queued,
            "articles_summarize_kicked": len(article_ids),
            "digests_started": digests_started,
            "weekly_started": weekly_started,
            "tips_started": tips_started,
            "lenses_refreshed": lenses["refreshed"],
            "lenses_failed": lenses["failed"],
        }

    try:
        return await asyncio.wait_for(_run(), timeout=1800.0)
    except asyncio.TimeoutError:
        # Harde watchdog. _run is geannuleerd; AsyncSession __aexit__ zal
        # een rollback doen zodat er geen open transactie achterblijft en
        # de connectie terugkeert in de pool.
        try:
            await session.rollback()
        except Exception:
            pass
        print("[cron] nightly timeout na 1800s — afgekapt", flush=True)
        return {
            "ok": False,
            "error": "timeout: nightly exceeded 1800 seconds",
        }
    finally:
        _nightly_running = False


@app.post("/admin/cron/transcribe-podcasts")
async def admin_cron_transcribe_podcasts(hours: int = Query(CRON_NIGHTLY_HOURS, ge=1, le=720),
                                         session=Depends(get_async_session)):
    await _cron_unstuck(session)
    n = await _cron_queue_transcribes(session, content_kind="podcast", hours=hours)
    return {"ok": True, "queued": n, "hours": hours}


@app.post("/admin/cron/transcribe-videos")
async def admin_cron_transcribe_videos(hours: int = Query(CRON_NIGHTLY_HOURS, ge=1, le=720),
                                       session=Depends(get_async_session)):
    await _cron_unstuck(session)
    n = await _cron_queue_transcribes(session, content_kind="youtube", hours=hours)
    return {"ok": True, "queued": n, "hours": hours}


@app.post("/admin/cron/summarize-articles")
async def admin_cron_summarize_articles(hours: int = Query(CRON_NIGHTLY_HOURS, ge=1, le=720),
                                        session=Depends(get_async_session)):
    await _cron_unstuck(session)
    article_ids = await _cron_pick_articles_for_summary(session, hours=hours)
    return {"ok": True, "articles_kicked": len(article_ids), "hours": hours}


@app.delete("/admin/queue/{item_id}")
async def admin_queue_remove(item_id: str, session=Depends(get_async_session),
                             user=Depends(require_user)):
    """Haal een item uit de queue: reset processing_status naar 'ready'."""
    r = await session.exec(sa_text(
        "UPDATE items SET processing_status='ready'::processing_status, queued_at=NULL, "
        "processing_error='handmatig uit queue gehaald' "
        "WHERE id = CAST(:i AS uuid) "
        "AND processing_status IN ('queued'::processing_status, 'transcribe_queued'::processing_status, "
        "'summarize_queued'::processing_status, 'transcribing'::processing_status, 'summarizing'::processing_status) "
        "RETURNING id"
    ).bindparams(i=item_id))
    found = bool(r.first())
    await session.commit()
    if not found:
        raise HTTPException(status_code=404, detail="Item niet in queue")
    return {"ok": True, "id": item_id}


@app.post("/admin/queue/restart")
async def admin_queue_restart(session=Depends(get_async_session), user=Depends(require_user)):
    """Onstuck-pas. Workers pakken vanzelf de volgende items op."""
    unstuck = await _cron_unstuck(session)
    return {"ok": True, "stuck_reset": unstuck}


@app.post("/admin/cron/digest-topics")
async def admin_cron_digest_topics(window: DigestWindow = Query("daily"),
                                   model: DigestModel = Query("cloud-kimi"),
                                   session=Depends(get_async_session)):
    started = await _cron_kick_topic_digests(session, model=model, window=window)
    return {"ok": True, "digests_started": started, "window": window, "model": model}


@app.post("/admin/cron/tips")
async def admin_cron_tips(max_items: int = Query(40, ge=1, le=500)):
    """Start tips-mining (aanbevelingen uit transcripten) als achtergrondjob.

    Zie docs/tips-mining.md. Draait ook mee met elke nightly-aanroep.
    Auth: internal token or admin session cookie.
    """
    started = tips_service.spawn_tips_job(async_session_maker, LLMService(app.state.llm_client),
                                          max_items=max_items)
    return {"started": started, "last_result": tips_service.last_result}


@app.get("/admin/cron/tips")
async def admin_cron_tips_status():
    """Status van de laatste tips-run."""
    return {"running": tips_service._job_lock.locked(), "last_result": tips_service.last_result}


@app.get("/admin/cron/last-result")
async def admin_cron_last_result(session=Depends(get_async_session)):
    """Monitoring-snap shot van de cron/feed-poll gezondheid.

    Geeft per actieve bron de leeftijd van de laatste poll, aggregaten
    (hoeveel bronnen ouder dan 24 uur, oudste poll ooit), en de huidige
    DB-pool-staat (idle / idle-in-transaction / active). Bedoeld voor
    Netdata of een andere externe monitor: simpele drempel op
    `oldest_last_polled_seconds > 90000` page't je als cron >25 uur
    niet heeft gedraaid. Auth: internal token (zelfde als andere
    /admin/cron/* endpoints — bewust zonder user-cookie zodat externe
    monitors met één token kunnen pollen).
    """
    # Per-source ouderdom
    from datetime import datetime, timezone
    rows = (await session.exec(sa_text("""
        SELECT name, kind::text, last_polled_at, last_poll_status,
               EXTRACT(EPOCH FROM (now() - last_polled_at))::int AS age_sec
        FROM sources
        WHERE active
        ORDER BY last_polled_at NULLS FIRST
    """))).all()
    sources = [
        {
            "name": r[0],
            "kind": r[1],
            "last_polled_at": r[2].isoformat() if r[2] else None,
            "last_poll_status": r[3],
            "age_seconds": r[4],
        }
        for r in rows
    ]

    over_24h = sum(1 for s in sources
                   if s["age_seconds"] is None or s["age_seconds"] > 24 * 3600)
    oldest = max((s["age_seconds"] for s in sources if s["age_seconds"] is not None),
                 default=None)

    # DB-pool-staat. Zelfde SQL als _cron_unstuck gebruikt voor de cleanup,
    # maar nu read-only. Handig om te zien of er weer zombies opbouwen.
    pool_rows = (await session.exec(sa_text("""
        SELECT state, count(*)::int FROM pg_stat_activity
        WHERE datname = current_database()
        GROUP BY state
    """))).all()
    pool = {state: count for state, count in pool_rows}

    # Items per processing-status, om te zien of de queue leeg-loopt
    proc_rows = (await session.exec(sa_text("""
        SELECT processing_status::text, count(*)::int FROM items
        GROUP BY processing_status
    """))).all()
    processing = {status: count for status, count in proc_rows}

    return {
        "ok": True,
        "now": datetime.now(timezone.utc).isoformat(),
        "sources_total": len(sources),
        "sources_over_24h": over_24h,
        "oldest_last_polled_seconds": oldest,
        "pool": pool,
        "processing": processing,
        "sources": sources,
    }


@app.post("/admin/articles/backfill")
async def admin_articles_backfill(background_tasks: BackgroundTasks,
                                  days: int = Query(14, le=90),
                                  limit: int = Query(500, le=2000),
                                  user=Depends(require_user)):
    """Trigger background trafilatura-extractie voor articles zonder transcript."""
    from core.db import async_session_maker
    background_tasks.add_task(_pipeline_backfill_articles,
                              app.state.http_client, async_session_maker, days, limit)
    return {"ok": True, "started": True, "days": days, "limit": limit}


class QueueItem(BaseModel):
    id: str
    title: str
    source_name: str
    format: str
    processing_status: str
    queued_at: Optional[str]
    queue_position: Optional[int]


@app.get("/admin/queue", response_model=List[QueueItem])
async def admin_queue(session=Depends(get_async_session),
                      user=Depends(require_user)):
    r = await session.exec(sa_text(
        """
        SELECT i.id::text, i.title, s.name, i.format::text,
               i.processing_status::text, i.queued_at
        FROM items i
        JOIN sources s ON s.id = i.source_id
        WHERE i.processing_status IN (
            'transcribe_queued', 'transcribing',
            'summarize_queued', 'summarizing'
        )
        ORDER BY
          CASE i.processing_status::text
            WHEN 'transcribing' THEN 1
            WHEN 'summarizing' THEN 2
            WHEN 'transcribe_queued' THEN 3
            WHEN 'summarize_queued' THEN 4
            ELSE 5
          END,
          i.queued_at ASC NULLS LAST
        """
    ))
    rows = r.all()
    out = []
    pos = 0
    for row in rows:
        if row[4] in ("transcribe_queued", "summarize_queued"):
            pos += 1
        out.append(QueueItem(
            id=row[0], title=row[1], source_name=row[2], format=row[3],
            processing_status=row[4],
            queued_at=str(row[5]) if row[5] else None,
            queue_position=pos if row[4] == "queued" else None,
        ))
    return out


@app.delete("/admin/sources/{source_id}")
async def admin_delete_source(source_id: str,
                              session=Depends(get_async_session),
                              user=Depends(require_user)):
    """Hard delete; cascades to items, item_topics, source_topics."""
    r = await session.exec(sa_text(
        "DELETE FROM sources WHERE id = CAST(:i AS uuid) RETURNING id"
    ).bindparams(i=source_id))
    if not r.first():
        raise HTTPException(status_code=404, detail="Source not found")
    await session.commit()
    return {"ok": True}


class BulkArchiveRequest(BaseModel):
    topic_slugs: List[str]
    older_than_days: int
    weight_max: int = 10
    formats: List[str]  # article, podcast, video, short


class BulkArchiveResponse(BaseModel):
    archived: int


@app.post("/admin/items/bulk-archive", response_model=BulkArchiveResponse)
async def admin_bulk_archive(body: BulkArchiveRequest,
                              session=Depends(get_async_session),
                              user=Depends(require_user)):
    """Archiveer items in bulk op basis van filters (topic, datum, weight, format)."""
    if not body.topic_slugs:
        raise HTTPException(status_code=400, detail="Minstens 1 topic vereist")
    if not body.formats:
        raise HTTPException(status_code=400, detail="Minstens 1 format vereist")
    if body.older_than_days < 1:
        raise HTTPException(status_code=400, detail="older_than_days moet >= 1 zijn")
    if not (1 <= body.weight_max <= 10):
        raise HTTPException(status_code=400, detail="weight_max moet 1-10 zijn")
    # "short" is uitgecommentarieerd in ItemFormat (zie models/base.py
    # TODO 2026-06-20). Archive-allowlist gespiegeld.
    _ALLOWED_FORMATS = {"article", "podcast", "video"}
    if any(f not in _ALLOWED_FORMATS for f in body.formats):
        raise HTTPException(status_code=400, detail=f"format moet een van {_ALLOWED_FORMATS}")

    result = await session.exec(sa_text("""
        UPDATE items i
        SET status = 'archived'::item_status
        FROM sources s
        JOIN source_topics st ON st.source_id = s.id
        JOIN topics t ON t.id = st.topic_id
        WHERE i.source_id = s.id
          AND t.slug = ANY(:topic_slugs)
          AND i.format::text = ANY(:formats)
          AND i.status != 'archived'::item_status
          AND i.created_at < now() - (:older_days * interval '1 day')
          AND s.weight <= :weight_max
        RETURNING i.id
    """).bindparams(
        topic_slugs=list(body.topic_slugs),
        formats=list(body.formats),
        older_days=body.older_than_days,
        weight_max=body.weight_max,
    ))
    archived_ids = result.all()
    await session.commit()
    return BulkArchiveResponse(archived=len(archived_ids))


@app.get("/topics", response_model=List[TopicRead])
async def list_topics(session=Depends(get_async_session)):
    result = await session.exec(
        sa_text(
            """
            SELECT t.slug, t.name, COUNT(it.item_id) AS item_count
            FROM topics t
            LEFT JOIN item_topics it ON it.topic_id = t.id
            GROUP BY t.id, t.slug, t.name, t.sort_order
            ORDER BY t.sort_order, t.name
            """
        )
    )
    return [TopicRead(slug=r[0], name=r[1], item_count=r[2]) for r in result.all()]


@app.get("/huygens/{slug}", response_model=HuygensTopic)
async def huygens_topic(slug: str, per_rail: int = Query(20, le=50),
                         session=Depends(get_async_session)):
    topic = (await session.exec(select(Topic).where(Topic.slug == slug))).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")

    # Ranking: score = epoch(published_at) + weight * 7d + quality_boost
    # → weight=10 boost ~70 dagen, weight=1 ~7 dagen. Quality boost: +2d per punt boven 6.
    # Per-source cap via ROW_NUMBER() per source × format.
    quality_boost_seconds = _QUALITY_BOOST_SECONDS
    result = await session.exec(
        sa_text(
            """
            WITH ranked AS (
              SELECT i.format::text AS fmt, i.id::text AS id, i.title, i.description, i.author,
                     i.thumbnail_url, i.media_url, s.id::text AS sid, s.name AS sname, s.image_url AS simg,
                     i.published_at, i.scheduled_for,
                     i.status::text AS istatus, i.processing_status::text AS pstatus,
                     (i.summary IS NOT NULL AND i.summary <> '') AS has_summary,
                     (i.transcript IS NOT NULL AND i.transcript <> '') AS has_transcript,
                     i.quality_score,
                     s.max_per_rail,
                     ROW_NUMBER() OVER (
                       PARTITION BY i.source_id, i.format
                       ORDER BY (
                         EXTRACT(EPOCH FROM i.published_at)
                         + s.weight * 172800
                         + GREATEST(0, COALESCE(i.quality_score, 5) - 6) * :qboost
                       ) DESC NULLS LAST
                     ) AS rn,
                     (
                       EXTRACT(EPOCH FROM i.published_at)
                       + s.weight * 172800
                       + GREATEST(0, COALESCE(i.quality_score, 5) - 6) * :qboost
                     ) AS score
              FROM items i
              JOIN item_topics it ON it.item_id = i.id
              JOIN sources s ON s.id = i.source_id
              WHERE it.topic_id = :tid
                AND i.format IS NOT NULL
                AND s.active = true
                AND i.status <> 'archived'::item_status
            )
            SELECT fmt, id, title, description, author, thumbnail_url, media_url,
                   sid, sname, simg, published_at, scheduled_for,
                   istatus, pstatus, has_summary, has_transcript, quality_score
            FROM ranked
            WHERE max_per_rail IS NULL OR rn <= max_per_rail
            ORDER BY score DESC NULLS LAST
"""
        ).bindparams(tid=topic.id, qboost=quality_boost_seconds)
    )
    rows = result.all()

    rails: dict[str, List[HuygensItem]] = {f.value: [] for f in ItemFormat}
    for (fmt, iid, title, desc, author, thumb, media, sid, sname, simg, pub, sched,
         istatus, pstatus, has_summary, has_transcript, quality_score) in rows:
        if len(rails[fmt]) >= per_rail:
            continue
        rails[fmt].append(HuygensItem(
            id=iid, title=title, description=desc, author=author,
            thumbnail_url=thumb, media_url=media,
            source_id=sid, source_name=sname,
            source_image_url=simg,
            published_at=str(pub) if pub else None,
            scheduled_for=str(sched) if sched else None,
            format=fmt, status=istatus, processing_status=pstatus,
            has_summary=bool(has_summary), has_transcript=bool(has_transcript),
            quality_score=quality_score,
        ))

    return HuygensTopic(
        slug=topic.slug,
        name=topic.name,
        rails=[HuygensRail(format=ItemFormat(f), items=items) for f, items in rails.items()],
    )


# --- Admin: Quality Score Backfill ---


class QualityBackfillRequest(BaseModel):
    limit: int = 100
    only_null: bool = True


class QualityBackfillResponse(BaseModel):
    processed: int
    updated: int
    avg_score: Optional[float] = None
    error: Optional[str] = None


async def _run_quality_backfill(items_for_scoring: list[dict], http_client,
                                only_null: bool = False) -> None:
    """Background worker: score items en sla op. Eigen session per run.

    Tussen selectie en write zit de sequentiële scoring van de hele batch.
    De UPDATE vereist daarom dat de summary nog dezelfde is als bij selectie
    (anders hoort de score bij een oudere summary), en herhaalt bij only_null
    de selectievoorwaarde atomair: een score die intussen handmatig is gezet
    (of al via een ander pad geschreven) blijft staan."""
    from core.db import async_session_maker
    scores_by_id = await _score_batch_with_quality_scorer(http_client, items_for_scoring)
    if not scores_by_id:
        print("[quality-backfill] scorer gaf geen resultaten terug", flush=True)
        return
    summary_by_id = {it["id"]: it.get("summary") for it in items_for_scoring}
    guard = f"AND quality_score IS NULL AND {_auto_score_guard()}" if only_null else ""
    updated = 0
    async with async_session_maker() as session:
        for item_id, score in scores_by_id.items():
            res = await session.exec(sa_text(f"""
                UPDATE items
                SET quality_score = :score,
                    quality_score_reason = 'auto',
                    quality_score_updated_at = NOW()
                WHERE id = CAST(:id AS uuid)
                AND summary IS NOT DISTINCT FROM :summary
                {guard}
            """).bindparams(score=score, id=item_id, summary=summary_by_id.get(item_id)))
            updated += res.rowcount
        await session.commit()
    print(f"[quality-backfill] klaar: {updated}/{len(items_for_scoring)} gescored "
          f"({len(scores_by_id) - updated} overgeslagen: intussen gescoord of nieuwe summary)",
          flush=True)


@app.post("/admin/quality-backfill", response_model=QualityBackfillResponse)
async def admin_quality_backfill(
    request: Request,
    body: QualityBackfillRequest,
    background_tasks: BackgroundTasks,
    session=Depends(get_async_session)
):
    """Batch score items using quality-scorer service. Retourneert direct;
    scoring en DB-updates lopen als background task."""
    if not (1 <= body.limit <= 10000):
        raise HTTPException(status_code=400, detail="limit moet 1-10000 zijn")
    if decision_scorer.ENABLED:
        return QualityBackfillResponse(
            processed=0, updated=0,
            error="SCORER_MODE=decision: scoring loopt via de decision-batch "
                  "(POST /admin/decision-score/run), niet via deze backfill")
    # only_null slaat handmatig op NULL ("neutraal") gezette items over.
    where_clause = (
        f"i.quality_score IS NULL AND {_auto_score_guard('i')}"
    ) if body.only_null else "TRUE"
    r = await session.exec(sa_text(f"""
        SELECT i.id::text, i.title, i.summary, i.transcript, i.description
        FROM items i
        WHERE {where_clause}
        AND (i.summary IS NOT NULL OR i.transcript IS NOT NULL)
        AND i.summary <> ''
        ORDER BY i.created_at DESC
        LIMIT :lim
    """).bindparams(lim=body.limit))
    items = r.all()

    if not items:
        return QualityBackfillResponse(processed=0, updated=0)

    items_for_scoring = []
    for row in items:
        item_id, title, summary, transcript, description = row
        text = summary or transcript or description or ""
        if text:
            items_for_scoring.append({"id": item_id, "text": text[:8000], "title": title,
                                      "summary": summary})

    if not items_for_scoring:
        return QualityBackfillResponse(processed=len(items), updated=0)

    background_tasks.add_task(_run_quality_backfill, items_for_scoring,
                              request.app.state.http_client, body.only_null)
    print(f"[quality-backfill] gestart voor {len(items_for_scoring)} items", flush=True)

    return QualityBackfillResponse(
        processed=len(items),
        updated=0,
        avg_score=None
    )


@app.get("/admin/quality-status")
async def admin_quality_status(
    session=Depends(get_async_session),
    user=Depends(require_user)
):
    """Get quality score statistics."""
    r = await session.exec(sa_text("""
        SELECT
            COUNT(*) FILTER (WHERE quality_score IS NOT NULL) as has_score,
            COUNT(*) FILTER (WHERE quality_score IS NULL) as no_score,
            AVG(quality_score) as avg_score,
            quality_score as score,
            COUNT(*) as count
        FROM items
        GROUP BY quality_score
        ORDER BY quality_score
    """))
    rows = r.all()

    distribution = {}
    for row in rows:
        if row[3] is not None:
            distribution[row[3]] = row[4]

    return {
        "has_score": sum(r[0] for r in rows) if rows else 0,
        "no_score": sum(r[1] for r in rows) if rows else 0,
        "avg_score": round(rows[0][2], 2) if rows and rows[0][2] else None,
        "distribution": distribution
    }


# --- Quality Scorer Admin (lokaal via topics_service, geen externe container) ---

from pydantic import BaseModel

class QualityScorerTopic(BaseModel):
    name: str
    keywords: list[str]

class QualityScorerPerson(BaseModel):
    name: str
    keywords: list[str]


@app.get("/admin/quality-scorer/topics")
async def admin_quality_scorer_topics(request: Request, user=Depends(require_user)):
    return {"topics": await request.app.state.topics_service.list_topics()}

@app.get("/admin/quality-scorer/persons")
async def admin_quality_scorer_persons(request: Request, user=Depends(require_user)):
    return {"persons": await request.app.state.topics_service.list_persons()}

@app.post("/admin/quality-scorer/topics")
async def admin_quality_scorer_topics_create(topic: QualityScorerTopic, request: Request, user=Depends(require_user)):
    return await request.app.state.topics_service.create_topic(topic.name, topic.keywords)

@app.put("/admin/quality-scorer/topics/{topic_name}")
async def admin_quality_scorer_topics_update(topic_name: str, update: dict, request: Request, user=Depends(require_user)):
    keywords = update.get("keywords", [])
    return await request.app.state.topics_service.update_topic(topic_name, keywords)

@app.delete("/admin/quality-scorer/topics/{topic_name}")
async def admin_quality_scorer_topics_delete(topic_name: str, request: Request, user=Depends(require_user)):
    return await request.app.state.topics_service.delete_topic(topic_name)

@app.post("/admin/quality-scorer/persons")
async def admin_quality_scorer_persons_create(person: QualityScorerPerson, request: Request, user=Depends(require_user)):
    return await request.app.state.topics_service.create_person(person.name, person.keywords)

@app.put("/admin/quality-scorer/persons/{person_name}")
async def admin_quality_scorer_persons_update(person_name: str, update: dict, request: Request, user=Depends(require_user)):
    keywords = update.get("keywords", [])
    return await request.app.state.topics_service.update_person(person_name, keywords)

@app.delete("/admin/quality-scorer/persons/{person_name}")
async def admin_quality_scorer_persons_delete(person_name: str, request: Request, user=Depends(require_user)):
    return await request.app.state.topics_service.delete_person(person_name)

@app.post("/admin/quality-scorer/reload")
async def admin_quality_scorer_reload(request: Request, user=Depends(require_user)):
    """Herlaad de centroid uit /data/centroid.npz (na rebuild_centroid.py)."""
    request.app.state.quality_service.reload_centroid()
    return {"status": "reloaded"}


class ExtractKeywordsRequest(BaseModel):
    text: str
    title: Optional[str] = None
    max_keywords: int = 20


@app.post("/admin/quality-scorer/extract-keywords")
async def admin_quality_scorer_extract_keywords(
    req: ExtractKeywordsRequest,
    request: Request,
    user=Depends(require_user)
):
    """Extract keywords from text (eenvoudige TF-fallback na quality-scorer-eliminatie).

    Quality-scorer had een TF-IDF + stopwords keyword-extractor. Voor nu een
    light versie: meest-frequente lowercase woorden, exclusief korte/cijfers.
    Voldoende voor admin-UI hint-doeleinden; kan later verfijnd worden.
    """
    import re as _re
    from collections import Counter as _Counter
    blob = f"{req.title or ''} {req.text}".lower()
    tokens = _re.findall(r"[a-zàâäãåèéêëìíîïòóôöùúûüñç]{4,}", blob)
    stop = {"deze", "voor", "naar", "over", "maar", "door", "ook", "wel", "kan",
            "het", "een", "van", "met", "dat", "die", "als", "zijn", "worden",
            "this", "that", "with", "from", "have", "been", "they", "their",
            "the", "and", "for", "are", "but", "not", "you", "all", "can",
            "will", "your", "more", "than", "into", "what", "when", "which"}
    tokens = [t for t in tokens if t not in stop]
    top = _Counter(tokens).most_common(req.max_keywords)
    return {"keywords": [{"keyword": k, "score": float(c)} for k, c in top]}


# --- TEST: Quality Boost Scoring ---

from pydantic import BaseModel

class QualityBoostTestResponse(BaseModel):
    topic_slug: str
    quality_boost_factor: float
    per_rail: int
    old_top_items: list[dict]
    new_top_items: list[dict]
    quality_distribution: dict[str, int]
    new_quality_distribution: dict[str, int]


@app.get("/admin/test/quality-boost-scoring", response_model=QualityBoostTestResponse)
async def test_quality_boost_scoring(
    topic_slug: str = Query(..., description="Topic slug om te testen"),
    quality_boost_factor: float = Query(2.0, description="Dagen boost per quality punt boven 6"),
    per_rail: int = Query(20, le=50),
    session=Depends(get_async_session),
    user=Depends(require_user)
):
    """Vergelijk oude vs nieuwe scoring formule.

    Oude formule: epoch(published_at) + weight * 172800
    Nieuwe formule: epoch(published_at) + weight * 172800 + max(0, quality-6) * 86400 * boost_factor

    quality_boost_factor bepaalt hoeveel dagen er bij komt per quality punt boven 6.
    Bij factor=2.0: quality 7 = +2 dagen, quality 8 = +4 dagen, etc.
    """
    topic = (await session.exec(select(Topic).where(Topic.slug == topic_slug))).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")

    seconds_per_quality_point = 86400 * quality_boost_factor  # dagen -> seconden

    # OUDE SCORING (huidige)
    old_result = await session.exec(
        sa_text("""
            WITH ranked AS (
              SELECT i.id::text AS id, i.title, s.name AS sname, i.quality_score,
                     i.published_at, s.weight,
                     (EXTRACT(EPOCH FROM i.published_at) + s.weight * 172800) AS score
              FROM items i
              JOIN item_topics it ON it.item_id = i.id
              JOIN sources s ON s.id = i.source_id
              WHERE it.topic_id = :tid
                AND i.format IS NOT NULL
                AND s.active = true
                AND i.status <> 'archived'::item_status
            )
            SELECT id, title, sname, quality_score, weight, score, published_at
            FROM ranked
            ORDER BY score DESC NULLS LAST
            LIMIT :limit
        """).bindparams(tid=topic.id, limit=per_rail * 3)
    )
    old_rows = old_result.all()

    # NIEUWE SCORING (met quality boost)
    new_result = await session.exec(
        sa_text("""
            WITH ranked AS (
              SELECT i.id::text AS id, i.title, s.name AS sname, i.quality_score,
                     i.published_at, s.weight,
                     (EXTRACT(EPOCH FROM i.published_at)
                      + s.weight * 172800
                      + GREATEST(0, COALESCE(i.quality_score, 5) - 6) * :boost) AS score
              FROM items i
              JOIN item_topics it ON it.item_id = i.id
              JOIN sources s ON s.id = i.source_id
              WHERE it.topic_id = :tid
                AND i.format IS NOT NULL
                AND s.active = true
                AND i.status <> 'archived'::item_status
            )
            SELECT id, title, sname, quality_score, weight, score, published_at
            FROM ranked
            ORDER BY score DESC NULLS LAST
            LIMIT :limit
        """).bindparams(tid=topic.id, boost=seconds_per_quality_point, limit=per_rail * 3)
    )
    new_rows = new_result.all()

    # Formatteer resultaten
    def format_rows(rows, top_n=per_rail):
        return [
            {
                "rank": idx + 1,
                "id": r[0],
                "title": r[1][:60] if r[1] else "",
                "source": r[2],
                "quality": r[3],
                "weight": r[4],
                "score": round(r[5], 0),
                "published": str(r[6])[:10] if r[6] else None
            }
            for idx, r in enumerate(rows[:top_n])
        ]

    def count_quality_distribution(rows, top_n=per_rail):
        dist = {"q5": 0, "q6": 0, "q7": 0, "q8": 0, "q9": 0, "q10": 0, "null": 0}
        for r in rows[:top_n]:
            q = r[3]
            if q is None:
                dist["null"] += 1
            elif q <= 5:
                dist["q5"] += 1
            elif q == 6:
                dist["q6"] += 1
            elif q == 7:
                dist["q7"] += 1
            elif q == 8:
                dist["q8"] += 1
            elif q == 9:
                dist["q9"] += 1
            elif q >= 10:
                dist["q10"] += 1
        return dist

    return QualityBoostTestResponse(
        topic_slug=topic_slug,
        quality_boost_factor=quality_boost_factor,
        per_rail=per_rail,
        old_top_items=format_rows(old_rows),
        new_top_items=format_rows(new_rows),
        quality_distribution=count_quality_distribution(old_rows),
        new_quality_distribution=count_quality_distribution(new_rows)
    )
