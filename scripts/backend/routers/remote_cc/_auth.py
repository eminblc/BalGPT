"""`POST /remote-cc/auth/token` — client_credentials → kısa ömürlü JWT (RCC-2).

RCC-1'in `RemoteCcClientCredentialsVerifier` + `RemoteCcTokenService`'ini
HTTP'ye bağlar. Bu route JWT'yi ÜRETİR — `_jwt_guard.remote_cc_jwt_guard`'a
değil, yalnızca paket seviyesindeki `cf_guard` + `remote_cc_gate_guard`
zincirine tabidir (bkz. `__init__.py`).

Rate limit / başarısız-deneme uyarısı / audit log bilinçli olarak YOK —
research/remote-cc-api_2026-08-10.md §8'e göre RCC-6 kapsamında eklenecek.
Bu fazda koruma cf_guard (Cloudflare Access Service Token) + varsayılan-kapalı
gate + `secrets.compare_digest` sabit-zaman karşılaştırmasından gelir.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...config import settings
from ...guards.remote_cc_auth import RemoteCcClientCredentialsVerifier, RemoteCcTokenService

logger = logging.getLogger(__name__)

router = APIRouter()

_verifier = RemoteCcClientCredentialsVerifier()
_token_service = RemoteCcTokenService()

_INVALID_CLIENT = HTTPException(status_code=401, detail="invalid_client")


class _TokenRequest(BaseModel):
    client_id: str
    client_secret: str
    scope: list[str] = Field(default_factory=list)


class _TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    scope: list[str]


@router.post("/auth/token", response_model=_TokenResponse)
async def issue_token(payload: _TokenRequest) -> _TokenResponse:
    """client_credentials grant — RCC-1 §4 katman 5.

    `client_id`/`client_secret` yanlışsa jenerik 401 (hangi alanın hatalı
    olduğu sızdırılmaz). `scope`, sunucu config'indeki izinli sete göre
    daraltılır (`RemoteCcTokenService.issue()` ile aynı kesişim mantığı —
    döndürülen `scope` alanı istemciye fiilen neyin verildiğini gösterir).
    """
    if not _verifier.verify(payload.client_id, payload.client_secret):
        logger.warning("remote_cc auth/token: geçersiz client_credentials — client_id=%s", payload.client_id)
        raise _INVALID_CLIENT

    access_token = _token_service.issue(payload.client_id, payload.scope)
    granted_scope = sorted({s for s in payload.scope if s in settings.remote_cc_allowed_scopes_set})
    return _TokenResponse(
        access_token=access_token,
        expires_in=settings.remote_cc_token_ttl_minutes * 60,
        scope=granted_scope,
    )
