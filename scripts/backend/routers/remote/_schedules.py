"""`/remote/api/schedules` — zamanlanmış görev REST API (RWEB-PAGE-3, RWEB-PAR-2).

İnce REST katmanı; iş mantığı `features/scheduler.py` üzerinden yeniden
kullanılır (bkz. `routers/api/scheduler_api.py` — aynı feature fonksiyonlarını
`/agent/schedule*` altında sunan kardeş endpoint, aynı XOR doğrulama deseni).
Yeni SQL/iş mantığı eklenmedi.

RWEB-PAR-2: Oluşturma (`POST /api/schedules`) eklendi — `cron_expr` XOR
`run_at` (tekrarlayan / tek seferlik) `scheduler_api.py::create_schedule` ile
birebir aynı doğrulama kuralına tabi.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...config import settings
from ._shared import _API_GUARDS

router = APIRouter(prefix="/remote")

_SCHEDULER_DISABLED = HTTPException(status_code=503, detail="Scheduler devre dışı (RESTRICT_SCHEDULER=true)")


class ScheduleCreateRequest(BaseModel):
    description: str = Field(..., min_length=1)
    action_type: str = "run_bridge"
    message: str = ""
    cron_expr: str | None = None
    run_at: float | None = None


@router.get("/api/schedules", dependencies=_API_GUARDS)
async def list_schedules() -> JSONResponse:
    """Tüm zamanlanmış görevleri listele (aktif + duraklatılmış)."""
    if not settings.scheduler_enabled:
        raise _SCHEDULER_DISABLED
    from ...features.scheduler import list_cron_jobs
    return JSONResponse({"tasks": list_cron_jobs()})


@router.post("/api/schedules", dependencies=_API_GUARDS)
async def create_schedule(body: ScheduleCreateRequest) -> JSONResponse:
    """Yeni zamanlanmış görev oluştur — `cron_expr` (tekrarlayan) XOR `run_at` (tek seferlik)."""
    if not settings.scheduler_enabled:
        raise _SCHEDULER_DISABLED
    if body.cron_expr and body.run_at is not None:
        raise HTTPException(status_code=400, detail="cron_expr XOR run_at — ikisi birden kullanılamaz")
    if not body.cron_expr and body.run_at is None:
        raise HTTPException(status_code=400, detail="cron_expr veya run_at gerekli")

    if body.cron_expr:
        from ...features.scheduler import create_scheduled_task
        try:
            task = await create_scheduled_task(
                description=body.description,
                cron_expr=body.cron_expr,
                action_type=body.action_type,
                message=body.message,
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="Geçersiz cron ifadesi")
    else:
        from ...features.scheduler import create_one_shot_task
        task = await create_one_shot_task(
            description=body.description,
            message=body.message,
            run_at=body.run_at,
            action_type=body.action_type,
        )
    return JSONResponse(task)


@router.post("/api/schedules/{task_id}/pause", dependencies=_API_GUARDS)
async def pause_schedule(task_id: str) -> JSONResponse:
    """Görevi duraklat."""
    if not settings.scheduler_enabled:
        raise _SCHEDULER_DISABLED
    from ...features.scheduler import pause_cron_job
    pause_cron_job(task_id)
    return JSONResponse({"status": "paused", "task_id": task_id})


@router.post("/api/schedules/{task_id}/resume", dependencies=_API_GUARDS)
async def resume_schedule(task_id: str) -> JSONResponse:
    """Duraklatılmış görevi devam ettir."""
    if not settings.scheduler_enabled:
        raise _SCHEDULER_DISABLED
    from ...features.scheduler import resume_cron_job
    resume_cron_job(task_id)
    return JSONResponse({"status": "resumed", "task_id": task_id})


@router.delete("/api/schedules/{task_id}", dependencies=_API_GUARDS)
async def delete_schedule(task_id: str) -> JSONResponse:
    """Görevi sil (soft delete)."""
    if not settings.scheduler_enabled:
        raise _SCHEDULER_DISABLED
    from ...features.scheduler import soft_delete_job
    await soft_delete_job(task_id)
    return JSONResponse({"status": "deleted", "task_id": task_id})
