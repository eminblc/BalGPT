"""`GET /remote-cc/jobs*` — job durumu sorgulama + long-poll (RCC-3).

İş mantığı `features/remote_cc/job_service.py::RemoteCcJobService`'te; bu
dosya ince bir REST katmanıdır (`_auth.py` ile aynı desen). `remote_cc_jwt_guard`
(`_jwt_guard.py`) BİLEREK burada, route seviyesinde eklenir — `__init__.py`
docstring'indeki OCP gerekçesiyle aynı (`_jwt_guard.py` değişmeden yeni
korumalı route eklenir).

Scope: `jobs:read` — `settings.remote_cc_allowed_scopes` örneğinde zaten
(RCC-1) `chat,jobs:read` olarak anılıyordu; bu iki route o kesişimi burada
zorunlu kılan ilk tüketicidir.

**RCC-JOBOWN-1 — sahiplik filtresi.** `jobs:read` scope'u "TÜM job'ları oku"
demek DEĞİL; her iki route da yalnızca çağıran JWT'nin `sub`'ıyla açılmış
job'ları döndürür. Somut sızıntı: `/cc-token-new` ile basılan MCP token'ın
`sub`'ı `"mcp"`, scope'u `chat` İÇERMEZ (`config.py`
`_REMOTE_CC_MCP_EXCLUDED_SCOPES`) — ama `jobs:read` taşıdığı için
client_credentials token'ıyla açılmış `/chat` job'larının TAM cevap metnini
(`result` JSON'ındaki `answer`) okuyabiliyordu; chat'i scope'tan çıkarmanın
amacı tam da buydu.

**Sahiplik dışı erişim → 404 (`job_not_found`), 403 DEĞİL.** Gerekçe: 403
"bu ID'de bir job VAR ama senin değil" der ve varlık oracle'ı yaratır —
`_gate_guard.py`'nin 503-yerine-403 gerekçesiyle aynı çizgi. Ayrıca istemci
açısından iki durumun ayırt edilmesinin hiçbir faydası yok: her ikisinde de
yapılacak şey aynı (o job'a erişemezsin). Bu yüzden "başkasının job'ı"
repo katmanında `None` olarak, yani hiç yokmuş gibi döner.

RCC-7 notu: opsiyonel job-bitiş callback webhook'u BU dosyada değil,
`features/remote_cc/job_callback.py` (+ `_chat_job.py::_run_chat_job`,
`_tools.py::_run_backlog_job`) içinde yaşıyor — job'ı BURADA değil, `_chat.py`
(`POST /chat`) ve `_tools.py` (`backlog_run` tool'u) OLUŞTURUYOR; polling
(bu dosyanın `GET /jobs*` route'ları) callback'ten bağımsız olarak her zaman
çalışmaya devam eder ve birincil erişim yolu olarak kalır.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ...features.remote_cc.job_service import get_remote_cc_job_service
from ...features.remote_cc.notify import get_remote_cc_notifier
from ...features.remote_cc.process_stamp import server_started_at
from ...guards.remote_cc_auth import RemoteCcTokenClaims
from ._jwt_guard import remote_cc_jwt_guard
from ._request_meta import client_ip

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
    # AUDIT-015: süreç başlangıç damgası. Servis katmanı bu alanı üretmez —
    # `default_factory` her yanıtta güncel değeri doldurur, böylece iki
    # poll arasında değişen değer istemciye "sunucu yeniden başladı,
    # bu job'ı beklemeyi bırak" der (AUDIT-001'in istemci ayağı).
    server_started_at: float = Field(default_factory=server_started_at)


class _JobListResponse(BaseModel):
    jobs: list[_JobResponse]


@router.get("/jobs/{job_id}", response_model=_JobResponse)
async def get_job(
    job_id: str,
    wait: float = Query(0.0, ge=0.0, le=_MAX_WAIT_SECONDS),
    claims: RemoteCcTokenClaims = Depends(_require_jobs_read),
) -> dict:
    """Job durumu + sonucu döndürür (yalnızca çağıranın kendi job'ı).

    `?wait=<sn>` verilirse long-poll: sunucu job `done`/`failed` olana ya da
    `wait` saniye dolana kadar yanıtı bekletir — istemci sıkı döngü kurmadan
    art arda çağırarak sonucu bekleyebilir. Başkasının job'ı 404 döner
    (modül docstring'i, RCC-JOBOWN-1).
    """
    job = await get_remote_cc_job_service().wait_for_terminal(job_id, wait, client_id=claims.sub)
    if job is None:
        raise _JOB_NOT_FOUND
    return job


@router.get("/jobs", response_model=_JobListResponse)
async def list_jobs(
    limit: int = Query(20, ge=1, le=_MAX_LIST_LIMIT),
    claims: RemoteCcTokenClaims = Depends(_require_jobs_read),
    request: Request = None,
) -> dict:
    """Çağıranın son N job kaydı (en yeni önce) — başka istemcilerinki dahil edilmez.

    RCC-DETECT-1: liste çağrısı owner'a bildirilir. Tekil `GET /jobs/{id}`
    BİLEREK bildirilmez — `rcc` uzun-poll döngüsünde aynı job'ı saniyeler
    boyunca tekrar tekrar okur, her okuma için bildirim göndermek Telegram'ı
    boğar ve gerçek sinyali gizlerdi; o job'ın başlangıcı/bitişi zaten ayrıca
    bildiriliyor. Liste ise bir keşif/envanter çağrısıdır, döngüde değildir.
    """
    jobs = await get_remote_cc_job_service().list_recent(limit=limit, client_id=claims.sub)
    await get_remote_cc_notifier().routine(
        "remote_cc.jobs_list_notify",
        source_ip=client_ip(request),
        client_id=claims.sub, count=len(jobs),
    )
    return {"jobs": jobs}


__all__ = ["router"]
