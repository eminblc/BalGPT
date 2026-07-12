"""`/remote/api/plans` — iş planı REST API (RWEB-PAGE-1).

İnce REST katmanı; iş mantığı `features/plans.py` üzerinden yeniden kullanılır
(bkz. `routers/api/plans_api.py` — aynı feature fonksiyonlarını `/agent/plan*`
altında sunan kardeş endpoint). Yeni SQL/iş mantığı eklenmedi.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...config import settings
from ._shared import _API_GUARDS

router = APIRouter(prefix="/remote")

_PLANS_DISABLED = HTTPException(status_code=503, detail="Plans devre dışı (RESTRICT_PLANS=true)")


class PlanCreateRequest(BaseModel):
    title: str = Field(..., min_length=1)
    description: str = ""
    priority: int = Field(2, ge=1, le=4)
    due_date: float | None = None
    project_id: str | None = None


@router.get("/api/plans", dependencies=_API_GUARDS)
async def list_plans(status: str = "active") -> JSONResponse:
    """İş planlarını listele — `status`: active (varsayılan) / completed / all."""
    if not settings.plans_enabled:
        raise _PLANS_DISABLED
    from ...features.plans import list_plans as _list_plans
    plans = await _list_plans(status)
    return JSONResponse({"plans": plans})


@router.post("/api/plans", dependencies=_API_GUARDS)
async def create_plan(body: PlanCreateRequest) -> JSONResponse:
    """Yeni iş planı oluştur."""
    if not settings.plans_enabled:
        raise _PLANS_DISABLED
    from ...features.plans import create_plan as _create_plan
    plan = await _create_plan(body.title, body.description, body.priority, body.due_date, body.project_id)
    return JSONResponse(plan)


@router.post("/api/plans/{plan_id}/complete", dependencies=_API_GUARDS)
async def complete_plan(plan_id: str) -> JSONResponse:
    """Planı tamamlandı olarak işaretle."""
    if not settings.plans_enabled:
        raise _PLANS_DISABLED
    from ...features.plans import complete_plan as _complete_plan
    await _complete_plan(plan_id)
    return JSONResponse({"status": "completed", "plan_id": plan_id})


@router.delete("/api/plans/{plan_id}", dependencies=_API_GUARDS)
async def delete_plan(plan_id: str) -> JSONResponse:
    """Planı sil."""
    if not settings.plans_enabled:
        raise _PLANS_DISABLED
    from ...features.plans import delete_plan as _delete_plan
    await _delete_plan(plan_id)
    return JSONResponse({"status": "deleted", "plan_id": plan_id})
