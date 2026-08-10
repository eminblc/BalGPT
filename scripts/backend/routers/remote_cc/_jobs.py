"""`GET /remote-cc/jobs*` — job durumu sorgulama + long-poll (RCC-3).

İş mantığı `features/remote_cc/job_service.py::RemoteCcJobService`'te; bu
dosya ince bir REST katmanıdır (`_auth.py` ile aynı desen). `remote_cc_jwt_guard`
(`_jwt_guard.py`) BİLEREK burada, route seviyesinde eklenir — `__init__.py`
docstring'indeki OCP gerekçesiyle aynı (`_jwt_guard.py` değişmeden yeni
korumalı route eklenir).

Scope: `jobs:read` — `settings.remote_cc_allowed_scopes` örneğinde zaten
(RCC-1) `chat,jobs:read` olarak anılıyordu; bu iki route o kesişimi burada
zorunlu kılan ilk tüketicidir.

RCC-7 notu: opsiyonel job-bitiş callback webhook'u BU dosyada değil,
`features/remote_cc/job_callback.py` (+ `_chat.py::_run_chat_job`,
`_tools.py::_run_backlog_job`) içinde yaşıyor — job'ı BURADA değil, `_chat.py`
(`POST /chat`) ve `_tools.py` (`backlog_run` tool'u) OLUŞTURUYOR; polling
(bu dosyanın `GET /jobs*` route'ları) callback'ten bağımsız olarak her zaman
çalışmaya devam eder ve birincil erişim yolu olarak kalır.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from ...features.remote_cc.job_service import get_remote_cc_job_service
from ...guards.remote_cc_auth import RemoteCcTokenClaims
from ._jwt_guard import remote_cc_jwt_guard

_REQUIRED_SCOPE = "jobs:read"
_MAX_WAIT_SECONDS = 55.0
_MAX_LIST_LIMIT = 100

_JOB_NOT_FOUND = HTTPException(status_code=404, detail="job_not_found")
_INSUFFICIENT_SCOPE = HTTPException(status_code=403, detail="insufficient_scope")


async def _require_jobs_read(
    claims: RemoteCcTokenClaims = Depends(remote_cc_jwt_guard),
) -> RemoteCcTokenClaims:
    if _REQUIRED_SCOPE not in claims.scope:
        raise _INSUFFICIENT_SCOPE
    return claims


router = APIRouter(dependencies=[Depends(_require_jobs_read)])


class _JobResponse(BaseModel):
    id: str
    job_type: str
    status: str
    params_summary: str
    result: str | None = None
    run_id: str | None = None
    created_at: float
    finished_at: float | None = None


class _JobListResponse(BaseModel):
    jobs: list[_JobResponse]


@router.get("/jobs/{job_id}", response_model=_JobResponse)
async def get_job(
    job_id: str,
    wait: float = Query(0.0, ge=0.0, le=_MAX_WAIT_SECONDS),
) -> dict:
    """Job durumu + sonucu döndürür.

    `?wait=<sn>` verilirse long-poll: sunucu job `done`/`failed` olana ya da
    `wait` saniye dolana kadar yanıtı bekletir — istemci sıkı döngü kurmadan
    art arda çağırarak sonucu bekleyebilir.
    """
    job = await get_remote_cc_job_service().wait_for_terminal(job_id, wait)
    if job is None:
        raise _JOB_NOT_FOUND
    return job


@router.get("/jobs", response_model=_JobListResponse)
async def list_jobs(limit: int = Query(20, ge=1, le=_MAX_LIST_LIMIT)) -> dict:
    """Son N job kaydı (en yeni önce)."""
    jobs = await get_remote_cc_job_service().list_recent(limit=limit)
    return {"jobs": jobs}


__all__ = ["router"]
