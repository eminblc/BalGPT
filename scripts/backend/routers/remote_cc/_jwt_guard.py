"""Remote CC JWT (Bearer access token) doğrulama katmanı — RCC-2.

RCC-1'in `guards/remote_cc_auth.py::RemoteCcTokenService.verify()`'ini FastAPI
dependency'sine sarar. Bu pakette şu an bunu kullanan bir route YOK —
`/auth/token` (`_auth.py`) JWT'yi ÜRETİR, dolayısıyla kendisi bu guard'a tabi
değildir. Korumalı `/remote-cc/*` endpoint'leri (RCC-3/4/5: chat/tools/jobs)
`Depends(remote_cc_jwt_guard)` ekleyerek bu dosyayı hiç değiştirmeden tüketecek
(OCP) — bkz. `__init__.py` modül docstring'i (guard zinciri sırası).

Jenerik 401 döner — imza/`exp`/`aud` doğrulamalarından hangisinin başarısız
olduğu istemciye asla sızdırılmaz (`RemoteCcTokenService.verify()` zaten bu
nedeni yalnızca debug logda tutar).

RCC-6: doğrulama başarılıysa `client_id`/`scope`/`jti`'yi `_audit_state.py`
üzerinden `request.state`'e bırakır — `RemoteCcAuditMiddleware` bunu okuyup
`outputs/logs/remote_cc.log`'a yazar (bkz. o dosyanın docstring'i). Bu ÜÇ
korumalı route'un (chat, jobs, jobs/{id}) tamamını tek noktadan kapsar.
`stash_audit_state` `request.state` yoksa sessizce no-op'tur —
`test_remote_cc_gate.py::_fake_request` gibi `SimpleNamespace(headers=...)`
ile doğrudan çağıran testler etkilenmez.

RCC-11: `token_use=mcp` gören istekler için ek bir kontrol daha yapılır —
`RemoteCcMcpTokenGenerationStore().state()` (settings_repo) okunur, token
`active` değilse veya `gen` claim'i güncel sayaçla eşleşmiyorsa jenerik 401
("neden" istemciye sızmaz — RCC-1'in mevcut sözleşmesiyle aynı). Bu,
`guards/remote_cc_auth.py::RemoteCcTokenService.verify()`'in saf JWT
doğrulamasının (imza/exp/aud) ÜSTÜNE eklenen stateful bir katmandır: token
imza olarak hâlâ geçerli olsa (`exp` dolmamış) bile generation uyuşmazsa
reddedilir — `/cc-token-new`/`/cc-token-revoke`'un "anında iptal" garantisi
budur. `token_use=api` (client_credentials) token'lar bu ek kontrolden HİÇ
geçmez — yalnızca RCC-1'in mevcut imza/exp/aud doğrulaması geçerli kalır.
"""
from __future__ import annotations

from fastapi import HTTPException, Request

from ...guards.remote_cc_auth import (
    RemoteCcMcpTokenGenerationStore,
    RemoteCcTokenClaims,
    RemoteCcTokenService,
)
from ._audit_state import stash_audit_state
from ._keepalive import touch_gate_on_authenticated_request

_UNAUTHORIZED = HTTPException(status_code=401, detail="Unauthorized")

_token_service = RemoteCcTokenService()
_mcp_generation_store = RemoteCcMcpTokenGenerationStore()


def _extract_bearer_token(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise _UNAUTHORIZED
    return token


async def _mcp_generation_valid(claims: RemoteCcTokenClaims) -> bool:
    state = await _mcp_generation_store.state()
    return state.active and claims.gen == state.generation


async def remote_cc_jwt_guard(request: Request) -> RemoteCcTokenClaims:
    """FastAPI dependency — korumalı `/remote-cc/*` route'larına eklenir.

    Kullanım:
        from ._jwt_guard import remote_cc_jwt_guard
        @router.post(..., dependencies=[Depends(remote_cc_jwt_guard)])
    """
    claims = _token_service.verify(_extract_bearer_token(request))
    if claims is None:
        raise _UNAUTHORIZED
    if claims.token_use == "mcp" and not await _mcp_generation_valid(claims):
        raise _UNAUTHORIZED
    # RCC-KEEPALIVE-1: idle sayacı yalnızca BURADA (doğrulama geçtikten sonra)
    # ve `/auth/token`'ın başarılı yolunda sıfırlanır — bkz. `_keepalive.py`.
    touch_gate_on_authenticated_request()
    stash_audit_state(request, client_id=claims.sub, scope=",".join(claims.scope), jti=claims.jti)
    return claims
