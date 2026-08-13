"""`POST /remote-cc/auth/token` — client_credentials → kısa ömürlü JWT (RCC-2, RCC-6).

RCC-1'in `RemoteCcClientCredentialsVerifier` + `RemoteCcTokenService`'ini
HTTP'ye bağlar. Bu route JWT'yi ÜRETİR — `_jwt_guard.remote_cc_jwt_guard`'a
değil, yalnızca paket seviyesindeki `cf_guard` + `remote_cc_rate_limit_guard`
+ `remote_cc_gate_guard` zincirine (bkz. `__init__.py`) ve kendi
`remote_cc_token_rate_limit_guard`'ına tabidir.

RCC-6: sıkı IP rate limiti (`_rate_limit_guard.py`, genel limitin ÜSTÜNE) +
`store/repositories/remote_cc_auth_repo.py` ile 3-başarısız-denemede geçici
IP kilidi + owner'a Telegram uyarısı + `_audit_state.py` üzerinden audit
context stash'i (client_id/jti/param özeti — `RemoteCcAuditMiddleware`
bunu okur, bkz. `_audit_middleware.py`).

`request` parametresi BİLEREK `Request | None = None` — `test_remote_cc_gate.py`
bu handler'ı FastAPI DI'ı bypass ederek `_auth.issue_token(payload)` ile
(request'siz) doğrudan çağırıyor; production'da FastAPI her zaman gerçek
`Request`'i enjekte eder. Lockout/rate-limit-adjacent DB kontrolü bu yüzden
`request is not None` koşuluyla sarılır — testlerde IP bilinmediğinde bu
kontrol atlanır (test DB'sine dokunulmaz), `stash_audit_state` zaten
`request=None`'ı sessizce tolere eder.
"""
from __future__ import annotations

import logging
import time

import jwt as pyjwt
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ...config import settings
from ...guards.remote_cc_auth import RemoteCcClientCredentialsVerifier, RemoteCcTokenService
from ...store.repositories import remote_cc_auth_repo
from ._audit_state import stash_audit_state
from ._keepalive import touch_gate_on_authenticated_request
from ._rate_limit_guard import remote_cc_token_rate_limit_guard

logger = logging.getLogger(__name__)

router = APIRouter()

_verifier = RemoteCcClientCredentialsVerifier()
_token_service = RemoteCcTokenService()

_INVALID_CLIENT = HTTPException(status_code=401, detail="invalid_client")
_TOO_MANY_FAILED_ATTEMPTS = HTTPException(status_code=429, detail="too_many_failed_attempts")


class _TokenRequest(BaseModel):
    client_id: str
    client_secret: str
    scope: list[str] = Field(default_factory=list)


class _TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    scope: list[str]


def _client_ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")


def _peek_jti(token: str) -> str:
    """Az önce KENDİMİZ ürettiğimiz token'dan yalnızca `jti`'yi okur (audit için).

    İmza doğrulaması YOK — güvenlik kararı değil, salt log satırının SEC-L2
    gereği token'ın kendisini değil `jti`'sini taşıması için. Başarısızlık
    (olmamalı, `jwt.encode` ile aynı kütüphane) audit'i bozmasın diye "-"'a düşer.
    """
    try:
        return pyjwt.decode(token, options={"verify_signature": False}).get("jti", "-")
    except Exception:
        return "-"


async def _notify_auth_lockout(ip: str, client_id: str, locked_until: float) -> None:
    if not settings.owner_id:
        return
    try:
        from ...adapters.messenger.messenger_factory import get_messenger
        from ...i18n import t

        remaining_min = max(1, int((locked_until - time.time()) // 60))
        await get_messenger().send_text(
            settings.owner_id,
            t(
                "remote_cc.auth_lockout", settings.default_language,
                ip=ip, client_id=client_id, minutes=remaining_min,
            ),
        )
    except Exception:
        logger.debug("remote_cc auth/token: kilit bildirimi gönderilemedi", exc_info=True)


@router.post(
    "/auth/token",
    response_model=_TokenResponse,
    dependencies=[Depends(remote_cc_token_rate_limit_guard)],
)
async def issue_token(payload: _TokenRequest, request: Request = None) -> _TokenResponse:
    """client_credentials grant — RCC-1 §4 katman 5, RCC-6 katman 8/5.

    `client_id`/`client_secret` yanlışsa jenerik 401 (hangi alanın hatalı
    olduğu sızdırılmaz). `scope`, sunucu config'indeki izinli set ile
    daraltılır (`RemoteCcTokenService.issue()` ile aynı kesişim mantığı —
    döndürülen `scope` alanı istemciye fiilen neyin verildiğini gösterir).
    3 art arda başarısız denemede istemci IP'si 15 dk kilitlenir (429) +
    owner'a Telegram uyarısı gider.
    """
    stash_audit_state(request, client_id=payload.client_id)

    ip = _client_ip(request) if request is not None else None
    if ip is not None:
        _fail_count, locked_until = await remote_cc_auth_repo.remote_cc_auth_get_lockout(ip)
        if locked_until > time.time():
            logger.warning(
                "remote_cc auth/token: kilitli IP denemesi — ip=%s client_id=%s", ip, payload.client_id,
            )
            raise _TOO_MANY_FAILED_ATTEMPTS

    if not _verifier.verify(payload.client_id, payload.client_secret):
        logger.warning("remote_cc auth/token: geçersiz client_credentials — client_id=%s", payload.client_id)
        if ip is not None:
            _new_count, new_locked_until = await remote_cc_auth_repo.remote_cc_auth_record_failure(ip)
            if new_locked_until > time.time():
                await _notify_auth_lockout(ip, payload.client_id, new_locked_until)
        raise _INVALID_CLIENT

    if ip is not None:
        await remote_cc_auth_repo.remote_cc_auth_reset_lockout(ip)

    # RCC-KEEPALIVE-1: BAŞARILI client_credentials doğrulaması kapıyı besler.
    # `rcc` istemcisinin heartbeat/extend akışı bu uca ping atıyor ve henüz
    # bir JWT taşımıyor — buradan düşerse uzak oturum sessizce kapının altında
    # kalır (bkz. `_keepalive.py` docstring'i, kural 2).
    touch_gate_on_authenticated_request()

    access_token = _token_service.issue(payload.client_id, payload.scope)
    granted_scope = sorted({s for s in payload.scope if s in settings.remote_cc_allowed_scopes_set})

    stash_audit_state(
        request,
        jti=_peek_jti(access_token),
        scope=",".join(granted_scope),
        param_summary=f"client_id={payload.client_id} scope={','.join(granted_scope) or '-'}",
    )

    return _TokenResponse(
        access_token=access_token,
        expires_in=settings.remote_cc_token_ttl_minutes * 60,
        scope=granted_scope,
    )


__all__ = ["router"]
