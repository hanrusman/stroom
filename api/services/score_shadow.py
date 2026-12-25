"""Schaduwmeting: een tweede model scoort mee naast de decision-scorer.

De zichtbare quality_score blijft van nimble (services/decision_scorer.py). Dit
bestand laat een chatmodel achter een OpenAI-compatibele gate (Qwen op de host
van Strongbad) dezelfde stukken beoordelen en bewaart de uitkomst apart in
`score_shadow`. De app leest die tabel nergens; alleen het rapport hieronder
doet dat.

Waarom: in de proef van 25 december 2026 scoorde Qwen met de vraag van nimble
niet beter (AUC 0,76 tegen 0,82 in oktober), en volgden beide vooral de lengte
van de samenvatting. Er waren te weinig oordelen om meer te zeggen. Daarom
lopen ze een paar weken naast elkaar en meten we tegen wat Han doet: duimen op
lessen, bewaren voor later, handmatige scores.

Twee varianten:
- `kwaliteit`: woordelijk de kwaliteitsvraag van nimble, vijf niveaus.
- `persoonlijk`: tien niveaus, met het interesseprofiel en de soort stuk erbij,
  en de vraag om binnen die soort te vergelijken.

Het model antwoordt met één cijfer. De score is de verwachte waarde over de
kansen op de cijfers in het eerste token (logprobs), zodat er ook tussen twee
niveaus onderscheid is. Denken staat uit: dan komt het cijfer als eerste token.

Wie een vraag aanpast, geeft de variant een nieuwe naam. Anders staan twee
verschillende vragen onder één naam in de tabel.
"""
import asyncio
import json
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

import httpx
import numpy as np
from sqlalchemy import text as sa_text

from services import decision_scorer
from services.score_guards import auto_score_guard

SHADOW_URL = os.environ.get("SHADOW_SCORER_URL", "").rstrip("/")
SHADOW_MODEL = os.environ.get("SHADOW_SCORER_MODEL", "qwen")
API_KEY = os.environ.get("SHADOW_SCORER_API_KEY", "")
ENABLED = bool(SHADOW_URL)

REQUEST_TIMEOUT_SEC = float(os.environ.get("SHADOW_SCORER_TIMEOUT_SEC", "300"))
BATCH_SIZE = int(os.environ.get("SHADOW_SCORER_BATCH_SIZE", "50"))
INTERVAL_SEC = float(os.environ.get("SHADOW_SCORER_INTERVAL_SEC", "900"))
# Gelijk aan de decision-scorer: ouder werk krijgt daar ook geen score meer.
MAX_AGE_DAYS = int(os.environ.get("SHADOW_SCORER_MAX_AGE_DAYS", "3"))
TOP_LOGPROBS = int(os.environ.get("SHADOW_SCORER_TOP_LOGPROBS", "20"))
SUMMARY_CHARS = decision_scorer.SUMMARY_CHARS

# Onder deze kans op een geldig cijfer in het eerste token is het antwoord
# geen beoordeling maar iets anders (een zin, een weigering).
MIN_DIGIT_MASS = 0.5
MAX_ATTEMPTS = 3
RETRY_AFTER_HOURS = 6
# Zoveel stukken op rij mislukt: dan ligt het aan het model en niet aan de
# stukken. De ronde stopt en er wordt geen fout bij de stukken gezet.
MAX_CONSECUTIVE_ERRORS = 3
RETRY_DELAY_SEC = 2.0

# Rapport.
REPORT_DAYS = 28
SETTLE_DAYS = 2      # zo lang krijgt Han de tijd om een stuk te zien
MANUAL_POSITIVE = 7  # handmatige score vanaf hier telt als gewaardeerd
MIN_POSITIVES = 40   # daaronder is het verschil tussen scorers ruis
BOOTSTRAP_N = 300
BASELINE = "nimble"
LENGTH = "lengte"


class ShadowUnavailable(Exception):
    """Gate of model niet bruikbaar: de ronde stopt."""


class ShadowItemError(Exception):
    """Dit stuk gaf geen bruikbaar antwoord."""


# --- Vragen ---------------------------------------------------------------

@dataclass(frozen=True)
class Item:
    id: str
    title: str
    summary: str
    kind: str
    source: str


@dataclass(frozen=True)
class Variant:
    name: str
    levels: int
    needs_profile: bool
    messages: Callable[[Item, Optional[str]], list]

    @property
    def key(self) -> str:
        return f"{SHADOW_MODEL}-{self.name}"


QUALITY_QUESTION = (
    "How high is the intellectual quality of this item: depth, specificity and original "
    "analysis, regardless of topic?\n"
    + "\n".join(f"{i} = {c}" for i, c in enumerate(decision_scorer.QUALITY_CRITERIA))
    + "\nReply with one digit (0-4) only."
)

PERSONAL_ANCHORS = (
    "0 = would skip it without a second thought",
    "3 = would probably skip it",
    "5 = might open it on a quiet day",
    "7 = would read or listen and be glad they did",
    "9 = among the few best items this reader gets in a month",
)

KIND_WORDS = {"article": "articles", "podcast": "podcast episodes", "video": "videos",
              "short": "short videos", "rss": "articles", "youtube": "videos"}


def quality_messages(item: Item, profile: Optional[str] = None) -> list:
    return [
        {"role": "system", "content": "You rate the quality of content items for a reader. "
                                      "Reply with one digit only."},
        {"role": "user", "content": f"Title: {item.title or ''}\n\nSummary:\n"
                                    f"{item.summary[:SUMMARY_CHARS]}\n\n{QUALITY_QUESTION}"},
    ]


def personal_messages(item: Item, profile: Optional[str]) -> list:
    kinds = KIND_WORDS.get(item.kind, "items")
    question = (
        f"Compare this item with the other {kinds} this reader receives. How much would this "
        "reader value the time spent on it? A long summary does not make a better item: judge "
        "what the item says, not how much text there is.\n"
        + "\n".join(PERSONAL_ANCHORS)
        + "\nUse the digits in between as well. Reply with one digit (0-9) only."
    )
    return [
        {"role": "system", "content": "You predict how much one specific reader will value a "
                                      "content item. Reply with one digit only."},
        {"role": "user", "content": f"Reader profile:\n{profile or ''}\n\n"
                                    f"Kind of item: {item.kind or 'unknown'}\n"
                                    f"Source: {item.source or 'unknown'}\n"
                                    f"Title: {item.title or ''}\n\nSummary:\n"
                                    f"{item.summary[:SUMMARY_CHARS]}\n\n{question}"},
    ]


VARIANTS = (
    Variant("kwaliteit", 5, False, quality_messages),
    Variant("persoonlijk", 10, True, personal_messages),
)


def active_variants() -> list:
    wanted = [v.strip() for v in os.environ.get("SHADOW_SCORER_VARIANTS", "").split(",") if v.strip()]
    return [v for v in VARIANTS if not wanted or v.name in wanted]


# --- Antwoord lezen -------------------------------------------------------

def read_logprobs(data: dict, levels: int) -> tuple[float, dict, float]:
    """Antwoord van /chat/completions -> (fractie 0-1, kans per cijfer, kansmassa).

    De kansmassa is het deel van de kans in het eerste token dat op een geldig
    cijfer valt. De kansen per cijfer zijn daarop genormaliseerd."""
    first = data["choices"][0]["logprobs"]["content"][0]
    mass: dict = {}
    for tok in first.get("top_logprobs") or []:
        key = str(tok.get("token", "")).strip()
        if len(key) == 1 and key in "0123456789" and int(key) < levels:
            mass[key] = mass.get(key, 0.0) + math.exp(float(tok["logprob"]))
    total = sum(mass.values())
    if total < MIN_DIGIT_MASS:
        raise ValueError(f"te weinig kans op een cijfer in het eerste token ({total:.3f})")
    probs = {k: mass[k] / total for k in sorted(mass)}
    fraction = sum(int(k) * p for k, p in probs.items()) / (levels - 1)
    return min(max(fraction, 0.0), 1.0), {k: round(p, 4) for k, p in probs.items()}, round(total, 4)


_client: Optional[httpx.AsyncClient] = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SEC)
    return _client


async def score_one(client: httpx.AsyncClient, variant: Variant, item: Item,
                    profile: Optional[str]) -> dict:
    body = {
        "model": SHADOW_MODEL, "temperature": 0, "max_tokens": 2,
        "logprobs": True, "top_logprobs": TOP_LOGPROBS,
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": variant.messages(item, profile),
    }
    headers = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}
    retried = False
    while True:
        t0 = time.monotonic()
        try:
            r = await client.post(f"{SHADOW_URL}/chat/completions", json=body, headers=headers)
        except httpx.HTTPError as e:
            raise ShadowUnavailable(f"{type(e).__name__}: {e}") from e
        if r.status_code >= 500 and not retried:
            # De gate wisselt soms van model; één keer opnieuw proberen.
            retried = True
            await asyncio.sleep(RETRY_DELAY_SEC)
            continue
        if r.status_code >= 500 or r.status_code in (401, 403, 404, 429):
            raise ShadowUnavailable(f"{r.status_code}: {r.text[:200]}")
        if r.status_code != 200:
            raise ShadowItemError(f"{r.status_code}: {r.text[:300]}")
        try:
            data = r.json()
            fraction, probs, mass = read_logprobs(data, variant.levels)
        except (KeyError, IndexError, TypeError, ValueError) as e:
            raise ShadowItemError(f"onleesbaar antwoord: {e}: {r.text[:200]}") from e
        return {
            "fraction": round(fraction, 4),
            "probabilities": probs,
            "detail": {"model": data.get("model") or SHADOW_MODEL, "levels": variant.levels,
                       "digit_mass": mass, "latency_sec": round(time.monotonic() - t0, 2),
                       "prompt_tokens": (data.get("usage") or {}).get("prompt_tokens")},
        }


# --- Ronde ----------------------------------------------------------------

_lock = asyncio.Lock()
state: dict = {"last_run_at": None, "last_result": None, "outage_since": None}


async def _select(session, variant_key: str) -> list:
    """Recente stukken zonder schaduwscore voor deze variant. Een stuk met een
    fout komt na RETRY_AFTER_HOURS terug, hooguit MAX_ATTEMPTS keer."""
    r = await session.exec(sa_text("""
        SELECT i.id::text, i.title, i.summary, coalesce(i.format::text, i.type::text), s.name
        FROM items i
        LEFT JOIN sources s ON s.id = i.source_id
        LEFT JOIN score_shadow x ON x.item_id = i.id AND x.variant = :v
        WHERE coalesce(i.summary, '') <> ''
          AND i.summary_generated_at > now() - make_interval(days => :days)
          AND (x.item_id IS NULL
               OR (x.error IS NOT NULL AND x.attempts < :max
                   AND x.scored_at < now() - make_interval(hours => :retry)))
        ORDER BY i.summary_generated_at DESC
        LIMIT :n
    """).bindparams(v=variant_key, days=MAX_AGE_DAYS, max=MAX_ATTEMPTS,
                    retry=RETRY_AFTER_HOURS, n=BATCH_SIZE))
    return [Item(id=row[0], title=row[1] or "", summary=row[2], kind=row[3] or "", source=row[4] or "")
            for row in r.all()]


async def _write(session_maker, item_id: str, variant_key: str, *, fraction=None,
                 probabilities=None, detail=None, error=None) -> bool:
    try:
        async with session_maker() as session:
            await session.exec(sa_text("""
                INSERT INTO score_shadow (item_id, variant, fraction, probabilities, detail, error)
                VALUES (CAST(:i AS uuid), :v, :f, CAST(:p AS jsonb), CAST(:d AS jsonb), :e)
                ON CONFLICT (item_id, variant) DO UPDATE SET
                    fraction = EXCLUDED.fraction, probabilities = EXCLUDED.probabilities,
                    detail = EXCLUDED.detail, error = EXCLUDED.error,
                    attempts = score_shadow.attempts + 1, scored_at = now()
            """).bindparams(i=item_id, v=variant_key, f=fraction,
                            p=json.dumps(probabilities) if probabilities is not None else None,
                            d=json.dumps(detail) if detail is not None else None,
                            e=error[:300] if error else None))
            await session.commit()
        return True
    except Exception as e:
        # Bijvoorbeeld: het stuk is intussen verwijderd. Niet de ronde laten vallen.
        print(f"[schaduw] wegschrijven faalde voor {item_id}: {e!r:.200}", flush=True)
        return False


async def _run_variant(session_maker, client, variant: Variant, profile: Optional[dict]) -> dict:
    async with session_maker() as session:
        items = await _select(session, variant.key)
    result = {"selected": len(items), "scored": 0, "item_errors": 0, "error": None}
    profile_text = profile.get("text") if profile else None
    # Fouten tellen pas als een later stuk wel lukt. Zo zet een kapot model geen
    # foutmarkering bij elk stuk, zoals bij nimble in december 2026 gebeurde.
    pending: list = []
    for item in items:
        try:
            out = await score_one(client, variant, item, profile_text)
        except ShadowItemError as e:
            pending.append((item.id, str(e)))
            if len(pending) >= MAX_CONSECUTIVE_ERRORS:
                raise ShadowUnavailable(f"{len(pending)} stukken op rij mislukt: {e}") from e
            continue
        for failed_id, message in pending:
            if await _write(session_maker, failed_id, variant.key, error=message):
                result["item_errors"] += 1
        pending = []
        out["detail"].update(profile_version=profile.get("version") if profile and variant.needs_profile else None)
        if await _write(session_maker, item.id, variant.key, fraction=out["fraction"],
                        probabilities=out["probabilities"], detail=out["detail"]):
            result["scored"] += 1
    return result


async def run_batch(session_maker, client: Optional[httpx.AsyncClient] = None) -> dict:
    if not ENABLED:
        return {"skipped": "disabled"}
    if _lock.locked():
        return {"skipped": "already_running"}
    async with _lock:
        client = client or _get_client()
        async with session_maker() as session:
            profile = await decision_scorer.load_profile(session)
        if not (profile and profile.get("text")):
            profile = None
        result: dict = {"variants": {}, "error": None}
        for variant in active_variants():
            if variant.needs_profile and profile is None:
                result["variants"][variant.key] = {"skipped": "geen interesseprofiel"}
                continue
            try:
                result["variants"][variant.key] = await _run_variant(session_maker, client, variant, profile)
            except ShadowUnavailable as e:
                result["error"] = f"{variant.key}: {str(e)[:300]}"
                print(f"[schaduw] storing: {result['error']}", flush=True)
                break
        if result["error"]:
            state["outage_since"] = state["outage_since"] or datetime.now(timezone.utc).isoformat()
        elif any(v.get("scored") for v in result["variants"].values()):
            state["outage_since"] = None
        state["last_run_at"] = datetime.now(timezone.utc).isoformat()
        state["last_result"] = result
        if result["error"] or any(v.get("selected") for v in result["variants"].values()):
            print(f"[schaduw] ronde: {result}", flush=True)
        return result


async def worker(session_maker) -> None:
    await asyncio.sleep(90)  # eerst de API en de andere workers laten opstarten
    while True:
        try:
            await run_batch(session_maker)
        except Exception as e:
            print(f"[schaduw] ronde faalde onverwacht: {e!r:.300}", flush=True)
        await asyncio.sleep(INTERVAL_SEC)


async def counts(session) -> list:
    r = await session.exec(sa_text("""
        SELECT variant, count(*) FILTER (WHERE fraction IS NOT NULL),
               count(*) FILTER (WHERE error IS NOT NULL),
               min(scored_at), max(scored_at),
               avg(fraction) FILTER (WHERE fraction IS NOT NULL)
        FROM score_shadow GROUP BY variant ORDER BY variant
    """))
    return [{"variant": v, "scored": int(n), "errors": int(e),
             "first_at": a.isoformat() if a else None, "last_at": b.isoformat() if b else None,
             "mean_fraction": round(float(m), 4) if m is not None else None}
            for v, n, e, a, b, m in r.all()]


# --- Rapport: wie voorspelt het best wat Han waardeert --------------------

def _ranks(values: np.ndarray) -> np.ndarray:
    """Rangnummers vanaf 1; gelijke waarden krijgen hun gemiddelde rang."""
    order = np.argsort(values, kind="mergesort")
    _, inverse, group_sizes = np.unique(values[order], return_inverse=True, return_counts=True)
    ends = np.cumsum(group_sizes)
    average = ends - (group_sizes - 1) / 2.0
    ranks = np.empty(len(values), dtype=float)
    ranks[order] = average[inverse]
    return ranks


def _u(scores: np.ndarray, labels: np.ndarray) -> tuple[float, int]:
    pos = int(labels.sum())
    neg = len(labels) - pos
    if pos == 0 or neg == 0:
        return 0.0, 0
    return float(_ranks(scores)[labels].sum() - pos * (pos + 1) / 2.0), pos * neg


def auc(scores: np.ndarray, labels: np.ndarray, strata: Optional[np.ndarray] = None) -> Optional[float]:
    """Kans dat een gewaardeerd stuk hoger scoort dan een ander stuk (0,5 = gokken).

    Met `strata` tellen alleen paren binnen dezelfde soort: podcast tegen
    podcast, artikel tegen artikel. Dan helpt het een scorer niet meer dat
    podcasts lange samenvattingen hebben en vaker gewaardeerd worden."""
    if strata is None:
        u, pairs = _u(scores, labels)
    else:
        u, pairs = 0.0, 0
        for value in np.unique(strata):
            mask = strata == value
            du, dp = _u(scores[mask], labels[mask])
            u, pairs = u + du, pairs + dp
    return u / pairs if pairs else None


def spearman(a: np.ndarray, b: np.ndarray) -> Optional[float]:
    if len(a) < 3:
        return None
    ra, rb = _ranks(a), _ranks(b)
    if ra.std() == 0 or rb.std() == 0:
        return None
    return float(np.corrcoef(ra, rb)[0, 1])


def _bootstrap(scores: dict, labels: np.ndarray, strata: Optional[np.ndarray],
               n: int = BOOTSTRAP_N, seed: int = 1) -> dict:
    """95%-interval per scorer en voor het verschil met nimble, op dezelfde
    trekkingen (gepaard): dan valt de ruis die ze delen tegen elkaar weg."""
    rng = np.random.default_rng(seed)
    values: dict = {k: [] for k in scores}
    for _ in range(n):
        idx = rng.integers(0, len(labels), len(labels))
        sample_strata = strata[idx] if strata is not None else None
        draw = {k: auc(v[idx], labels[idx], sample_strata) for k, v in scores.items()}
        if any(v is None for v in draw.values()):
            continue
        for k, v in draw.items():
            values[k].append(v)
    out: dict = {}
    for k, vals in values.items():
        if len(vals) < n // 2:
            out[k] = None
            continue
        arr = np.array(vals)
        entry = {"lo": round(float(np.percentile(arr, 2.5)), 3),
                 "hi": round(float(np.percentile(arr, 97.5)), 3)}
        if k != BASELINE and BASELINE in values and len(values[BASELINE]) == len(vals):
            diff = arr - np.array(values[BASELINE])
            entry["diff_lo"] = round(float(np.percentile(diff, 2.5)), 3)
            entry["diff_hi"] = round(float(np.percentile(diff, 97.5)), 3)
        out[k] = entry
    return out


def _round(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(float(value), 3)


def build_report(rows: list, variant_keys: list, bootstrap_n: int = BOOTSTRAP_N) -> dict:
    """rows: dicts met id, kind, chars, nimble, manual, liked, kept, shadow."""
    scorers = [BASELINE, *variant_keys, LENGTH]
    coverage = {BASELINE: sum(r["nimble"] is not None for r in rows),
                **{k: sum(k in (r["shadow"] or {}) for r in rows) for k in variant_keys}}
    complete = [r for r in rows if r["nimble"] is not None
                and all(k in (r["shadow"] or {}) for k in variant_keys)]
    report: dict = {"items": len(rows), "complete": len(complete), "scorers": scorers,
                    "coverage": coverage, "min_positives": MIN_POSITIVES}
    if not complete:
        report.update(signals={}, manual={"n": 0, "by_scorer": {}}, agreement={}, kinds={}, enough=False)
        return report

    scores = {BASELINE: np.array([r["nimble"] for r in complete], dtype=float),
              **{k: np.array([r["shadow"][k] for r in complete], dtype=float) for k in variant_keys},
              LENGTH: np.array([r["chars"] or 0 for r in complete], dtype=float)}
    kinds = np.array([r["kind"] or "onbekend" for r in complete])
    manual = [r["manual"] for r in complete]
    signal_labels = {
        "gewaardeerd": np.array([bool(r["liked"] or r["kept"]
                                      or (m is not None and m >= MANUAL_POSITIVE))
                                 for r, m in zip(complete, manual)]),
        "duim": np.array([bool(r["liked"]) for r in complete]),
        "bewaard": np.array([bool(r["kept"]) for r in complete]),
    }

    signals: dict = {}
    for name, labels in signal_labels.items():
        entry = {"positives": int(labels.sum()), "negatives": int(len(labels) - labels.sum()),
                 "by_scorer": {s: {"auc": _round(auc(v, labels)),
                                   "auc_within_kind": _round(auc(v, labels, kinds))}
                               for s, v in scores.items()}}
        if name == "gewaardeerd" and bootstrap_n and entry["positives"] >= 5:
            pooled = _bootstrap(scores, labels, None, bootstrap_n)
            within = _bootstrap(scores, labels, kinds, bootstrap_n)
            for s in scores:
                entry["by_scorer"][s]["ci"] = pooled.get(s)
                entry["by_scorer"][s]["ci_within_kind"] = within.get(s)
        signals[name] = entry

    rated = np.array([m is not None for m in manual])
    manual_values = np.array([m if m is not None else 0 for m in manual], dtype=float)[rated]
    report["manual"] = {"n": int(rated.sum()),
                        "by_scorer": {s: _round(spearman(v[rated], manual_values))
                                      for s, v in scores.items()}}
    names = list(scores)
    report["agreement"] = {f"{a}~{b}": _round(spearman(scores[a], scores[b]))
                           for i, a in enumerate(names) for b in names[i + 1:]}
    valued = signal_labels["gewaardeerd"]
    report["kinds"] = {
        str(kind): {"items": int((kinds == kind).sum()),
                    "positives": int(valued[kinds == kind].sum()),
                    "by_scorer": {s: _round(auc(v[kinds == kind], valued[kinds == kind]))
                                  for s, v in scores.items()}}
        for kind in np.unique(kinds)}
    report["signals"] = signals
    report["enough"] = signals["gewaardeerd"]["positives"] >= MIN_POSITIVES
    return report


async def report(session, days: int = REPORT_DAYS, settle_days: int = SETTLE_DAYS,
                 bootstrap_n: int = BOOTSTRAP_N) -> dict:
    """Vergelijk nimble, de schaduwvarianten en de kale lengte van de samenvatting
    op stukken die tussen `days` en `settle_days` dagen geleden zijn samengevat."""
    r = await session.exec(sa_text(f"""
        SELECT i.id::text, coalesce(i.format::text, i.type::text), length(i.summary),
               {decision_scorer._RAW_SQL},
               CASE WHEN NOT {auto_score_guard('i')} THEN i.quality_score END,
               EXISTS (SELECT 1 FROM lessons l WHERE l.item_id = i.id AND l.rating = 1),
               (i.status::text IN ('pinned', 'later')
                OR EXISTS (SELECT 1 FROM feed_events e WHERE e.item_id = i.id
                           AND e.event_type::text IN ('pinned', 'later'))
                OR EXISTS (SELECT 1 FROM reading_queue q WHERE q.item_id = i.id)),
               (SELECT jsonb_object_agg(x.variant, x.fraction) FROM score_shadow x
                WHERE x.item_id = i.id AND x.fraction IS NOT NULL)
        FROM items i
        WHERE coalesce(i.summary, '') <> ''
          AND i.summary_generated_at > now() - make_interval(days => :days)
          AND i.summary_generated_at <= now() - make_interval(days => :settle)
    """).bindparams(days=days, settle=settle_days))
    rows = []
    for item_id, kind, chars, nimble, manual, liked, kept, shadow in r.all():
        if isinstance(shadow, str):
            shadow = json.loads(shadow)
        rows.append({"id": item_id, "kind": kind, "chars": chars, "nimble": nimble,
                     "manual": manual, "liked": liked, "kept": kept, "shadow": shadow or {}})
    keys = [v.key for v in active_variants()]
    # Rekenwerk met numpy: niet de event loop blokkeren.
    result = await asyncio.to_thread(build_report, rows, keys, bootstrap_n)
    result.update(days=days, settle_days=settle_days, baseline=BASELINE,
                  generated_at=datetime.now(timezone.utc).isoformat())
    return result
