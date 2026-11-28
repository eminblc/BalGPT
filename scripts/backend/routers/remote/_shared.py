"""Remote router paketi için ortak guard/sabit tanımları — RWEB-REFAC-1.

`_pages`, `_auth`, `_chat`, `_terminal` alt modülleri arasında paylaşılan HTTP
guard listesi, oturum-cookie sabiti ve `/api/*` oturum kontrolü burada tutulur
(kod tekrarını önlemek için); davranış eski `remote_client_router.py` ile
birebir aynıdır.
"""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request

from ...guards import get_remote_auth_guard
from .._cf_guard import cf_guard
from .._public_gate_guard import public_gate_touch
from .._remote_origin_guard import remote_origin_guard
from .._remote_rate_limit_guard import remote_rate_limit_guard

_SESSION_COOKIE_NAME = "remote_session"

# SEC-SKILL-P16A-016: durum-değiştiren istekler (GET/HEAD/OPTIONS dışı) Origin izin listesinden geçer.
_HTTP_GUARDS = [Depends(remote_rate_limit_guard), Depends(cf_guard), Depends(remote_origin_guard)]

# REMOTE-ASSET-1: statik SPA asset'leri (js/css/icon) `_HTTP_GUARDS` ile AYNI
# per-IP sayaca (30/dk) giriyordu — tek bir sayfa yüklemesi (~18 statik
# referans + WS + ilk API çağrıları) bu sınırı kolayca aşıp kullanıcının
# kendi IP'sini 15 dk banlıyordu. Asset route'ları zaten `cf_guard` ile
# korunuyor (Cloudflare Access JWT doğrulaması — sayfayı görebilmek için
# zaten geçerli bir CF Access oturumu gerekir), bu yüzden ayrı ve daha hafif
# bir guard listesi kullanılır: rate limit sayacına dahil edilmezler.
_ASSET_GUARDS = [Depends(cf_guard)]


def _require_remote_session(request: Request) -> None:
    """HTTP `/api/*` endpoint'leri için cookie-tabanlı oturum kontrolü (Part C).

    `chat_ws`/`terminal_ws` içindeki aynı kontrolün REST (non-WS) karşılığı —
    kod tekrarını önlemek yerine burada ayrı tutuldu çünkü WS tarafı
    `websocket.close(code=4401)` ile kapanır, HTTP tarafı `HTTPException` fırlatır
    (transport'a özgü hata sözleşmesi farklı, mantık aynı: token doğrulama).
    """
    guard = get_remote_auth_guard()
    token = request.cookies.get(_SESSION_COOKIE_NAME)
    if not token or guard.sessions.verify(token) is None:
        raise HTTPException(status_code=401, detail="Unauthorized")


def _require_remote_session_id(request: Request) -> str:
    """`_require_remote_session` ile aynı doğrulama, ek olarak `session_id` döner.

    RWEB-TERM-2: `/remote/api/terminals` bu değeri remote-session başına
    PTY terminal açma TOTP-once bayrağı (`runtime_state.is/mark_terminal_totp_verified`)
    için kullanır.
    """
    guard = get_remote_auth_guard()
    token = request.cookies.get(_SESSION_COOKIE_NAME)
    verified = guard.sessions.verify(token) if token else None
    if verified is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return verified[0]


# SEC-SKILL-P16A-013: public-gate idle sayacı yalnızca oturum doğrulaması geçen
# istekle beslenir — liste sırası önemli (touch en sonda).
_API_GUARDS = _HTTP_GUARDS + [Depends(_require_remote_session), Depends(public_gate_touch)]
