"""Dossiers: brede onderzoeksvragen over het hele archief.

Web (sessie): /research...
Machine-to-machine (Okavango, internal token): /internal/research...
De pijplijn zelf staat in services/research_service.py.
"""
import asyncio
import json
import os
import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy import text as sa_text

from core.auth import require_user
from core.config import settings
from core.db import async_session_maker, get_async_session
from services import research_moments as rm
from services import research_service as rs
from services.llm_service import LLMService

router = APIRouter()

WEB_BASE = os.environ.get("STROOM_WEB_BASE_URL", "").rstrip("/")


class NewRun(BaseModel):
    question: str = Field(min_length=10, max_length=1500)


class HindsightBody(BaseModel):
    include: bool


class AskBody(BaseModel):
    question: str = Field(min_length=3, max_length=800)


# Mag dit dossier naar Hans geheugen (Hindsight)? De keuze staat in options. Zonder keuze: ja,
# behalve als Okavango het startte (geen eigenaar), want die vraag komt uit een privégesprek.
# Een vernieuwing zonder keuze is van vóór de knop. Die kan van een Okavango-dossier komen, dus: nee.
_HINDSIGHT = ("coalesce((r.options->>'hindsight')::boolean, "
              "r.user_id IS NOT NULL AND r.parent_id IS NULL)")

_LIST_SQL = f"""
    SELECT r.id::text, r.title, r.question, r.status, r.progress, r.parent_id::text,
           r.created_at, r.updated_at, r.finished_at, r.error,
           coalesce(jsonb_array_length(r.sources), 0) AS n_sources,
           (SELECT count(*) FROM research_runs c WHERE c.parent_id = r.id) AS n_children,
           {_HINDSIGHT} AS hindsight
    FROM research_runs r
"""


def _iso(v) -> Optional[str]:
    return v.isoformat() if isinstance(v, datetime) else v


def _list_row(r) -> dict:
    return {"id": r[0], "title": r[1], "question": r[2], "status": r[3],
            "progress": r[4] or {}, "parent_id": r[5], "created_at": _iso(r[6]),
            "updated_at": _iso(r[7]), "finished_at": _iso(r[8]), "error": r[9],
            "n_sources": r[10], "superseded": r[11] > 0, "hindsight": r[12]}


def _hindsight(run: dict) -> bool:
    """Zelfde regel als _HINDSIGHT, voor een run die al is opgehaald."""
    keuze = (run.get("options") or {}).get("hindsight")
    if keuze is not None:
        return keuze
    return run.get("user_id") is not None and run.get("parent_id") is None


def _public_run(run: dict, *, full: bool = True) -> dict:
    out = {k: (_iso(v) if isinstance(v, datetime) else v) for k, v in run.items()
           if k not in ("draft", "user_id", "options")}
    out["hindsight"] = _hindsight(run)
    if not full:
        out.pop("sources", None)
        out.pop("critique", None)
    return out


def _llm(request: Request) -> LLMService:
    return LLMService(rs.http_client())


def _start(request: Request, run_id: str) -> None:
    rs.spawn(async_session_maker, _llm(request), request.app.state.http_client, run_id)


async def _create(session, question: str, user_id: Optional[str],
                  parent_id: Optional[str] = None) -> str:
    # Een vernieuwing houdt de Hindsight-keuze van het dossier dat hij vervangt.
    row = (await session.exec(sa_text(f"""
        INSERT INTO research_runs (question, user_id, parent_id, status, progress, options)
        VALUES (:q, CAST(:u AS uuid), CAST(:p AS uuid), 'queued', '{{"stage": "queued"}}',
                (SELECT jsonb_build_object('hindsight', {_HINDSIGHT})
                 FROM research_runs r WHERE r.id = CAST(:p AS uuid)))
        RETURNING id::text
    """).bindparams(q=question.strip(), u=user_id, p=parent_id))).first()
    await session.commit()
    return row[0]


# Wie mag een dossier zien: de eigenaar, en iedereen bij dossiers zonder
# eigenaar (gestart via Okavango met het internal token). Een dossier van een
# ander geeft 404, net als een onbekend id.
_OWNED = "(r.user_id = CAST(:u AS uuid) OR r.user_id IS NULL)"


async def _get(run_id: str, user: Optional[dict] = None) -> dict:
    """Run ophalen. Met `user` (web-routes) alleen als die hem mag zien;
    zonder `user` (internal-routes, al door het token afgeschermd) altijd."""
    try:
        run = await rs.DbStore(async_session_maker).get_run(run_id)
    except (KeyError, Exception) as e:
        if isinstance(e, KeyError) or "invalid input syntax for type uuid" in str(e):
            raise HTTPException(status_code=404, detail="Dossier niet gevonden")
        raise
    if user is not None and not rs.can_access(run.get("user_id"), user.get("id")):
        raise HTTPException(status_code=404, detail="Dossier niet gevonden")
    return run


async def _ask(request: Request, run_id: str, question: str,
               user: Optional[dict] = None) -> dict:
    run = await _get(run_id, user)
    if user is not None:
        # Het model leest eerdere vragen mee. Die van Okavango niet: dan kan een antwoord op de
        # website, dat wel naar Hindsight gaat, niets uit een privégesprek overnemen.
        run["followups"] = [f for f in run.get("followups") or [] if f.get("via") == "web"]
    try:
        answer, model = await rs.ask(_llm(request), run, question.strip())
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e)[:400])
    entry = {"question": question.strip(), "answer": answer, "model": model,
             "at": datetime.now(timezone.utc).isoformat(),
             # Hindsight neemt alleen vragen van de website over, niet die uit Okavango-gesprekken.
             "via": "web" if user is not None else "okavango"}
    async with async_session_maker() as s:
        await s.exec(sa_text("""
            UPDATE research_runs SET followups = coalesce(followups, '[]'::jsonb) || CAST(:e AS jsonb)
            WHERE id = CAST(:i AS uuid)
        """).bindparams(e=json.dumps([entry], ensure_ascii=False), i=run_id))
        await s.commit()
    return entry


def _item_url(item_id: str) -> str:
    return f"{WEB_BASE}/?item={item_id}" if WEB_BASE else f"stroom://item/{item_id}"


# ---------------------------------------------------------------- web


@router.get("/research")
async def list_runs(limit: int = Query(50, ge=1, le=200),
                    session=Depends(get_async_session), user=Depends(require_user)):
    rows = (await session.exec(sa_text(
        _LIST_SQL + f" WHERE {_OWNED} ORDER BY r.created_at DESC LIMIT :n")
        .bindparams(n=limit, u=str(user["id"])))).all()
    return [_list_row(r) for r in rows]


@router.post("/research")
async def create_run(body: NewRun, request: Request,
                     session=Depends(get_async_session), user=Depends(require_user)):
    run_id = await _create(session, body.question, str(user["id"]))
    _start(request, run_id)
    return {"id": run_id}


@router.get("/research/{run_id}")
async def get_run(run_id: str, user=Depends(require_user)):
    return _public_run(await _get(run_id, user))


@router.get("/research/{run_id}/funnel")
async def funnel(run_id: str, session=Depends(get_async_session), user=Depends(require_user)):
    """Alle kandidaten met recall-score, screening en of er bevindingen uit kwamen:
    laat zien waarom een bron wel of niet in het dossier zit."""
    await _get(run_id, user)
    rows = (await session.exec(sa_text("""
        SELECT c.item_id::text, i.title, s.name, i.format::text, i.published_at,
               c.recall_score, c.queries, c.screen_score,
               f.relevance, coalesce(jsonb_array_length(f.findings), 0)
        FROM research_candidates c
        JOIN items i ON i.id = c.item_id JOIN sources s ON s.id = i.source_id
        LEFT JOIN research_findings f ON f.run_id = c.run_id AND f.item_id = c.item_id
        WHERE c.run_id = CAST(:r AS uuid)
        ORDER BY c.recall_score DESC LIMIT 600
    """).bindparams(r=run_id))).all()
    return [{"item_id": r[0], "title": r[1], "source": r[2], "format": r[3],
             "date": r[4].date().isoformat() if r[4] else None, "recall_score": r[5],
             "queries": list(r[6] or []), "screen_score": r[7], "relevance": r[8],
             "n_findings": r[9]} for r in rows]


async def _source_media(run: dict, ref: str) -> tuple[dict, dict, list]:
    """(bron uit het dossier, item-mediagegevens, getimede segmenten)."""
    src = next((s for s in (run.get("sources") or []) if s.get("ref") == ref), None)
    if not src:
        raise HTTPException(status_code=404, detail="Bron niet gevonden")
    async with async_session_maker() as s:
        r = (await s.exec(sa_text("""
            SELECT format::text, media_url, thumbnail_url, transcript_segments, duration_seconds
            FROM items WHERE id = CAST(:i AS uuid)""").bindparams(i=src["item_id"]))).first()
    if not r:
        raise HTTPException(status_code=404, detail="Item niet gevonden")
    media = {"item_id": src["item_id"], "ref": ref, "title": src.get("title"),
             "source": src.get("source"), "format": r[0], "media_url": r[1],
             "thumbnail_url": r[2], "duration": r[4], "has_times": bool(r[3])}
    return src, media, (r[3] or [])


async def _cached_moments(run_id: str, item_id: str, n: int) -> Optional[list]:
    async with async_session_maker() as s:
        r = (await s.exec(sa_text(
            "SELECT moments -> :k FROM research_runs WHERE id = CAST(:i AS uuid)")
            .bindparams(k=item_id, i=run_id))).first()
    cached = r[0] if r else None
    return cached if isinstance(cached, list) and len(cached) == n else None


@router.get("/research/{run_id}/sources/{ref}/media")
async def source_media(run_id: str, ref: str = Path(pattern=r"^S\d+$"),
                       user=Depends(require_user)):
    """Alles om een bron af te spelen, plus per bevinding het moment in de
    aflevering. Letterlijke citaten worden direct opgezocht; staat er nog iets
    open, dan zegt `pending` dat POST .../moments het model kan laten zoeken."""
    run = await _get(run_id, user)
    src, media, segments = await _source_media(run, ref)
    findings = src.get("findings") or []
    cached = await _cached_moments(run_id, src["item_id"], len(findings))
    exact = rm.locate_quotes(segments, [f.get("quote") or "" for f in findings])
    if cached is not None:
        return {**media, "moments": _fresh_exact(cached, exact), "pending": False}
    moments = [{"t": t, "exact": True} if t is not None else None for t in exact]
    pending = bool(segments) and any(m is None for m in moments) and media["format"] in ("podcast", "video")
    return {**media, "moments": moments, "pending": pending}


def _fresh_exact(cached: list, exact: list) -> list:
    """Letterlijke citaten altijd opnieuw opzoeken (goedkoop): zo krijgen al bewaarde
    momenten de preciezere tijden mee als het transcript of de zoeker beter wordt.
    De modelmomenten (≈) blijven uit de cache."""
    return [{"t": t, "exact": True} if t is not None else c for t, c in zip(exact, cached)]


# Lopende momentenzoektochten per (run, item); één uvicorn-proces, dus in-process volstaat.
_MOMENT_LOCKS: dict[str, tuple[asyncio.Lock, int]] = {}


@router.post("/research/{run_id}/sources/{ref}/moments")
async def source_moments(run_id: str, request: Request, ref: str = Path(pattern=r"^S\d+$"),
                         user=Depends(require_user)):
    """Laat een goedkoop model (cloud-gemma) de overige momenten zoeken en
    bewaar het resultaat, zodat dit per bron maar één keer gebeurt."""
    run = await _get(run_id, user)
    src, media, segments = await _source_media(run, ref)
    findings = src.get("findings") or []
    # Twee gelijktijdige verzoeken (twee tabbladen, dubbelklik) wachten op
    # elkaar: de tweede vindt daarna het resultaat van de eerste in de cache.
    key = f"{run_id}:{src['item_id']}"
    lock, users = _MOMENT_LOCKS.get(key) or (asyncio.Lock(), 0)
    _MOMENT_LOCKS[key] = (lock, users + 1)
    try:
        async with lock:
            cached = await _cached_moments(run_id, src["item_id"], len(findings))
            if cached is not None:
                exact = rm.locate_quotes(segments, [f.get("quote") or "" for f in findings])
                return {"moments": _fresh_exact(cached, exact)}
            moments, model = await rm.locate_moments(_llm(request), segments, findings)
            if model is None and any(m is None for m in moments):
                # Model faalde (of geen transcript): niet bewaren, later opnieuw proberen.
                return {"moments": moments}
            async with async_session_maker() as s:
                await s.exec(sa_text("""
                    UPDATE research_runs SET moments = moments || jsonb_build_object(:k, CAST(:v AS jsonb))
                    WHERE id = CAST(:i AS uuid)""").bindparams(k=src["item_id"], v=json.dumps(moments),
                                                               i=run_id))
                await s.commit()
            return {"moments": moments}
    finally:
        lock, users = _MOMENT_LOCKS[key]
        if users <= 1:
            del _MOMENT_LOCKS[key]
        else:
            _MOMENT_LOCKS[key] = (lock, users - 1)


@router.post("/research/{run_id}/refresh")
async def refresh_run(run_id: str, request: Request,
                      session=Depends(get_async_session), user=Depends(require_user)):
    """Nieuwe run met dezelfde vraag; hergebruikt plan, screening en extracties,
    doet alleen nieuwe items opnieuw en schrijft het dossier opnieuw."""
    parent = await _get(run_id, user)
    if parent["status"] not in rs.TERMINAL:
        raise HTTPException(status_code=409, detail="Dit dossier loopt nog")
    new_id = await _create(session, parent["question"], str(user["id"]), parent_id=run_id)
    _start(request, new_id)
    return {"id": new_id}


@router.post("/research/{run_id}/resume")
async def resume_run(run_id: str, request: Request, user=Depends(require_user)):
    """Mislukte/geannuleerde run verder laten lopen vanaf de laatste stap."""
    run = await _get(run_id, user)
    if run["status"] not in ("failed", "cancelled"):
        raise HTTPException(status_code=409, detail="Alleen een mislukte of gestopte run kan verder")
    await rs.DbStore(async_session_maker).update_run(run_id, status="queued", error=None,
                                                     finished_at=False)
    _start(request, run_id)
    return {"ok": True}


@router.post("/research/{run_id}/cancel")
async def cancel_run(run_id: str, user=Depends(require_user)):
    run = await _get(run_id, user)
    if run["status"] in rs.TERMINAL:
        return {"ok": True}
    rs.request_cancel(run_id)
    return {"ok": True}


@router.put("/research/{run_id}/hindsight")
async def set_hindsight(run_id: str, body: HindsightBody,
                        session=Depends(get_async_session), user=Depends(require_user)):
    """Dit dossier wel of niet naar Hindsight. Geldt voor alle versies: verwijder je de nieuwste,
    dan komt de vorige weer in beeld en die mag dan niet alsnog meegaan."""
    await _get(run_id, user)
    await session.exec(sa_text(f"""
        WITH RECURSIVE versies AS (
            SELECT id, parent_id FROM research_runs WHERE id = CAST(:i AS uuid)
            UNION
            SELECT x.id, x.parent_id FROM research_runs x
            JOIN versies v ON x.parent_id = v.id OR x.id = v.parent_id
        )
        UPDATE research_runs r
        SET options = coalesce(r.options, '{{}}'::jsonb) || jsonb_build_object('hindsight', CAST(:h AS boolean))
        FROM versies v WHERE r.id = v.id AND {_OWNED}
    """).bindparams(i=run_id, h=body.include, u=str(user["id"])))
    await session.commit()
    return {"hindsight": body.include}


@router.delete("/research/{run_id}")
async def delete_run(run_id: str, session=Depends(get_async_session), user=Depends(require_user)):
    run = await _get(run_id, user)
    if run["status"] not in rs.TERMINAL:
        raise HTTPException(status_code=409, detail="Stop het dossier eerst")
    # Vernieuwingen schuiven door naar de versie hiervoor, met hun Hindsight-keuze. Anders valt de
    # reeks uiteen en geldt de knop niet meer voor alle versies.
    await session.exec(sa_text(f"""
        UPDATE research_runs r
        SET parent_id = (SELECT d.parent_id FROM research_runs d WHERE d.id = r.parent_id),
            options = coalesce(r.options, '{{}}'::jsonb) || jsonb_build_object('hindsight', {_HINDSIGHT})
        WHERE r.parent_id = CAST(:i AS uuid)
    """).bindparams(i=run_id))
    await session.exec(sa_text(
        f"DELETE FROM research_runs r WHERE r.id = CAST(:i AS uuid) AND {_OWNED}")
        .bindparams(i=run_id, u=str(user["id"])))
    await session.commit()
    return {"ok": True}


@router.post("/research/{run_id}/ask")
async def ask_run(run_id: str, body: AskBody, request: Request, user=Depends(require_user)):
    return await _ask(request, run_id, body.question, user)


@router.get("/research/{run_id}/markdown", response_class=PlainTextResponse)
async def markdown(run_id: str, user=Depends(require_user)):
    run = await _get(run_id, user)
    if not run.get("report"):
        raise HTTPException(status_code=409, detail="Dossier is nog niet af")
    return rs.to_markdown(run, _item_url)


@router.post("/research/{run_id}/obsidian")
async def to_obsidian(run_id: str, request: Request, user=Depends(require_user)):
    run = await _get(run_id, user)
    if not run.get("report"):
        raise HTTPException(status_code=409, detail="Dossier is nog niet af")
    if not settings.OBSIDIAN_API_KEY or not settings.OBSIDIAN_BASE_URL:
        raise HTTPException(status_code=503, detail="Obsidian is niet geconfigureerd")
    safe = re.sub(r"[^\w\s-]", "", run.get("title") or "Dossier").strip()[:80] or "Dossier"
    path = f"Dossiers/{safe}.md"
    resp = await request.app.state.http_client.put(
        f"{settings.OBSIDIAN_BASE_URL.rstrip('/')}/vault/{quote(path)}",
        headers={"Authorization": f"Bearer {settings.OBSIDIAN_API_KEY}",
                 "Content-Type": "text/markdown"},
        content=rs.to_markdown(run, _item_url).encode("utf-8"), timeout=15.0)
    if resp.status_code >= 300:
        raise HTTPException(status_code=502, detail=f"Obsidian gaf {resp.status_code}")
    return {"ok": True, "path": path}


# ---------------------------------------------------------------- Okavango


@router.get("/internal/research")
async def internal_list(q: str = Query("", max_length=200), limit: int = Query(20, ge=1, le=1000),
                        session=Depends(get_async_session)):
    """Dossiers, nieuwste eerst; met q een simpele zoekactie op titel/vraag.
    Vervangen dossiers (er bestaat een vernieuwing van) vallen weg."""
    where = "WHERE NOT EXISTS (SELECT 1 FROM research_runs c WHERE c.parent_id = r.id AND c.status = 'done')"
    params: dict = {"n": limit}
    if q.strip():
        where += " AND (r.title ILIKE :p OR r.question ILIKE :p)"
        params["p"] = f"%{q.strip()}%"
    rows = (await session.exec(sa_text(
        _LIST_SQL + f" {where} ORDER BY r.created_at DESC LIMIT :n").bindparams(**params))).all()
    return [_list_row(r) for r in rows]


@router.post("/internal/research")
async def internal_create(body: NewRun, request: Request, session=Depends(get_async_session)):
    run_id = await _create(session, body.question, None)
    _start(request, run_id)
    return {"id": run_id, "status": "queued",
            "message": "Dossier gestart; klaar na ca. 10-20 minuten. Vraag de status op met get."}


@router.get("/internal/research/{run_id}")
async def internal_get(run_id: str, include_findings: bool = False,
                       source_ref: Optional[str] = Query(None, pattern=r"^S\d+$")):
    """Compact voor een chat-LLM: rapport + bronnenlijst. Bevindingen alleen op
    verzoek (alles, of van één bron via source_ref)."""
    run = await _get(run_id)
    out = {k: run.get(k) for k in ("id", "title", "question", "status", "progress", "error",
                                   "report", "followups")}
    out["finished_at"] = _iso(run.get("finished_at"))
    out["hindsight"] = _hindsight(run)
    srcs = run.get("sources") or []
    if source_ref:
        srcs = [s for s in srcs if s["ref"] == source_ref]
        out["sources"] = srcs
        return out
    out["sources"] = [{k: s.get(k) for k in ("ref", "item_id", "title", "source", "date", "cited")}
                      | ({"findings": s.get("findings")} if include_findings else {})
                      for s in srcs]
    return out


@router.post("/internal/research/{run_id}/ask")
async def internal_ask(run_id: str, body: AskBody, request: Request):
    return await _ask(request, run_id, body.question)
