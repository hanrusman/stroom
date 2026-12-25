"""Admin-endpoints voor de schaduwmeting (services/score_shadow.py).

Auth: sessie-cookie óf X-Stroom-Internal-Token (paden staan in
_INTERNAL_TOKEN_PATH_SUFFIXES in main.py).
"""
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query

from core.db import async_session_maker, get_async_session
from services import score_shadow

router = APIRouter()


@router.get("/admin/score-shadow/status")
async def shadow_status(session=Depends(get_async_session)):
    return {
        "enabled": score_shadow.ENABLED,
        "model": score_shadow.SHADOW_MODEL,
        "url": score_shadow.SHADOW_URL,
        "variants": [v.key for v in score_shadow.active_variants()],
        "interval_sec": score_shadow.INTERVAL_SEC,
        "max_age_days": score_shadow.MAX_AGE_DAYS,
        "counts": await score_shadow.counts(session),
        **score_shadow.state,
    }


@router.post("/admin/score-shadow/run")
async def shadow_run(background_tasks: BackgroundTasks):
    if not score_shadow.ENABLED:
        raise HTTPException(status_code=409, detail="SHADOW_SCORER_URL is niet gezet")
    background_tasks.add_task(score_shadow.run_batch, async_session_maker)
    return {"started": True}


@router.get("/admin/score-shadow/report")
async def shadow_report(days: int = Query(score_shadow.REPORT_DAYS, ge=3, le=365),
                        settle_days: int = Query(score_shadow.SETTLE_DAYS, ge=0, le=30),
                        session=Depends(get_async_session)):
    if settle_days >= days:
        raise HTTPException(status_code=400, detail="settle_days moet kleiner zijn dan days")
    return await score_shadow.report(session, days=days, settle_days=settle_days)
