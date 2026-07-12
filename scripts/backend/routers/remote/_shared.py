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
from .._remote_rate_limit_guard import remote_rate_limit_guard

_SESSION_COOKIE_NAME = "remote_session"

_HTTP_GUARDS = [Depends(remote_rate_limit_guard), Depends(cf_guard)]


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


_API_GUARDS = _HTTP_GUARDS + [Depends(_require_remote_session)]
