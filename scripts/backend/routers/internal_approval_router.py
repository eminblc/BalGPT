"""Sahip onayı iç uçları (OWNER-APPROVAL-1) — yalnız localhost, API anahtarı yok.

  POST /internal/approval/request        sahibe Evet/Hayır düğmeli soru gönderir → request_id
  GET  /internal/approval/{request_id}   durum; `?wait=N` (≤ 55 sn) kapanana dek bekler

Cevap HTTP'den verilemez: kayıt yalnız sahibin mesajlaşma kanalındaki düğmeyle kapanır
(`features/owner_approval`). internal_router.py'den ayrı (SRP): bu dosya yalnız onay akışı.
"""
from __future__ import annotations

import logging
import time

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..features.owner_approval import TooManyPendingError, get_owner_approval_service
from ..features.owner_approval.registry import MAX_TTL_SECONDS, MIN_TTL_SECONDS
from ..guards.localhost_guard import is_localhost

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/internal/approval", tags=["internal"])

#: Tek sorguda en uzun bekleme — ssh/curl zaman aşımlarının altında kalır.
MAX_WAIT_SECONDS = 55


def _require_localhost(request: Request) -> None:
    if not is_localhost(request):
        host = request.client.host if request.client else "?"
        logger.warning("internal_approval_router: localhost dışı erişim engellendi host=%s", host)
        raise HTTPException(status_code=403, detail="Localhost only")


class ApprovalRequestBody(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    details: list[str] = Field(default_factory=list, max_length=40)
    ttl_seconds: int = Field(default=600, ge=MIN_TTL_SECONDS, le=MAX_TTL_SECONDS)


@router.post("/request", summary="Sahibe Evet/Hayır onay sorusu gönder", response_model=dict)
async def request_approval(request: Request, body: ApprovalRequestBody):
    _require_localhost(request)
    service = get_owner_approval_service()
    try:
        record = await service.request(body.title, body.details, body.ttl_seconds)
    except TooManyPendingError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — gönderim düştü; kayıt ret kapandı
        logger.error("approval/request: soru gönderilemedi: %s", exc)
        raise HTTPException(status_code=502, detail="approval_prompt_not_delivered") from exc
    return service.registry.get(record.request_id).public_view(record.created_at)


@router.get("/{request_id}", summary="Onay isteğinin durumu", response_model=dict)
async def approval_status(
    request: Request,
    request_id: str,
    wait: int = Query(default=0, ge=0, le=MAX_WAIT_SECONDS),
):
    _require_localhost(request)
    registry = get_owner_approval_service().registry
    record = await registry.wait(request_id, wait) if wait else registry.get(request_id)
    if record is None:
        raise HTTPException(status_code=404, detail="approval_not_found")
    return record.public_view(time.time())
