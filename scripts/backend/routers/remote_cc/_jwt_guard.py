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
"""
from __future__ import annotations

from fastapi import HTTPException, Request

from ...guards.remote_cc_auth import RemoteCcTokenClaims, RemoteCcTokenService

_UNAUTHORIZED = HTTPException(status_code=401, detail="Unauthorized")

_token_service = RemoteCcTokenService()


def _extract_bearer_token(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise _UNAUTHORIZED
    return token


async def remote_cc_jwt_guard(request: Request) -> RemoteCcTokenClaims:
    """FastAPI dependency — korumalı `/remote-cc/*` route'larına eklenir.

    Kullanım:
        from ._jwt_guard import remote_cc_jwt_guard
        @router.post(..., dependencies=[Depends(remote_cc_jwt_guard)])
    """
    claims = _token_service.verify(_extract_bearer_token(request))
    if claims is None:
        raise _UNAUTHORIZED
    return claims
