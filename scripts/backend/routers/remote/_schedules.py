"""`/remote/api/schedules` — zamanlanmış görev REST API (RWEB-PAGE-3).

İnce REST katmanı; iş mantığı `features/scheduler.py` üzerinden yeniden
kullanılır (bkz. `routers/api/scheduler_api.py` — aynı feature fonksiyonlarını
`/agent/schedule*` altında sunan kardeş endpoint). Yeni SQL/iş mantığı
eklenmedi. Bu endpoint yalnızca listele/duraklat/devam/sil sağlar — oluşturma
formu bu sayfanın kapsamı dışında (mevcut `/schedule` POST endpoint'i zaten
`/agent/schedule` altında var).
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from ...config import settings
from ._shared import _API_GUARDS

router = APIRouter(prefix="/remote")

_SCHEDULER_DISABLED = HTTPException(status_code=503, detail="Scheduler devre dışı (RESTRICT_SCHEDULER=true)")


@router.get("/api/schedules", dependencies=_API_GUARDS)
async def list_schedules() -> JSONResponse:
    """Tüm zamanlanmış görevleri listele (aktif + duraklatılmış)."""
    if not settings.scheduler_enabled:
        raise _SCHEDULER_DISABLED
    from ...features.scheduler import list_cron_jobs
    return JSONResponse({"tasks": list_cron_jobs()})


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
