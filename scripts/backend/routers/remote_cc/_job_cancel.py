"""`POST /remote-cc/jobs/{id}/cancel` — RCC-JOBCANCEL-1.

`_jobs.py` (RCC-3, salt okuma) ile aynı ince-REST-katmanı deseni: iş mantığı
`features/remote_cc/job_cancel.py::RemoteCcJobCancelService`'te, bu dosya
yalnızca scope guard'ı + `_JobCancelResponse` şemasını uygular.

Scope BİLEREK `jobs:read`'den ayrı (`jobs:cancel`) — okuma pasiftir, cancel
bir Bridge CLI sürecini gerçekten öldürebilir ya da bir backlog run'ı erken
durdurabilir; `_tools_diagnostics.py`'nin `health:read`/`logs:read`
ayrımıyla aynı en-küçük-yetki gerekçesi.

**RCC-JOBOWN-1 — sahiplik.** `_jobs.py` ile birebir aynı kural: başkasının
job'ı 404 döner (`job_not_found`), 403 değil — `_jobs.py` modül docstring'i.

Yanıt şeması SABİT (istemci — `rcc` CLI'sı — buna göre yazılır):
    {"job_id": str, "job_type": str, "status": str,
     "cancel": "cancelled"|"cancel_requested"|"already_terminal",
     "detail": str|null}
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ...features.remote_cc.job_cancel import get_remote_cc_job_cancel_service
from ...guards.remote_cc_auth import RemoteCcTokenClaims
from ._jwt_guard import remote_cc_jwt_guard

_REQUIRED_SCOPE = "jobs:cancel"

_JOB_NOT_FOUND = HTTPException(status_code=404, detail="job_not_found")
_INSUFFICIENT_SCOPE = HTTPException(status_code=403, detail="insufficient_scope")


async def _require_jobs_cancel(
    claims: RemoteCcTokenClaims = Depends(remote_cc_jwt_guard),
) -> RemoteCcTokenClaims:
    if _REQUIRED_SCOPE not in claims.scope:
        raise _INSUFFICIENT_SCOPE
    return claims


router = APIRouter(dependencies=[Depends(_require_jobs_cancel)])


class _JobCancelResponse(BaseModel):
    job_id: str
    job_type: str
    status: str
    cancel: str
    detail: str | None = None


@router.post("/jobs/{job_id}/cancel", response_model=_JobCancelResponse)
async def cancel_job(
    job_id: str,
    claims: RemoteCcTokenClaims = Depends(_require_jobs_cancel),
) -> dict:
    """Job'ı iptal eder — sonucun anlamı `cancel` alanındadır (bkz. modül docstring'i).

    Başkasının job'ı 404 döner (RCC-JOBOWN-1). Zaten terminal (done/failed/
    cancelled) bir job'a tekrar çağrı idempotent — mevcut durumu
    `cancel="already_terminal"` ile döner, hata fırlatmaz.
    """
    outcome = await get_remote_cc_job_cancel_service().cancel(job_id, client_id=claims.sub)
    if outcome is None:
        raise _JOB_NOT_FOUND
    return {
        "job_id": job_id,
        "job_type": outcome.job_type,
        "status": outcome.status,
        "cancel": outcome.cancel,
        "detail": outcome.detail,
    }


__all__ = ["router"]
