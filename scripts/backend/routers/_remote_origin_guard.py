"""Origin izin listesi — `/remote/*` çapraz-köken (CSWSH/CSRF) koruması (SEC-SKILL-P16A-016).

`/remote/*` kimliği yalnız `remote_session` çerezine dayanır. `SameSite=Strict` aynı sitenin
(eTLD+1) KARDEŞ alt alan adlarını dışlamaz: `evil.example.com`'da çalışan bir betik, sahibin
açık oturumuyla `agent.example.com/remote/ws`'e WebSocket açabilir ya da gövdesiz bir POST
(`/api/sessions/{id}/compact` …) atabilir. Tarayıcı her WS el sıkışmasına ve her
durum-değiştiren (GET/HEAD/OPTIONS dışı) isteğe `Origin` ekler; bu modül onu izin listesine
karşı doğrular. `_cf_guard.py` / `_remote_rate_limit_guard.py` ile aynı kalıp: karar saf
`RemoteOriginPolicy`'de, FastAPI bağlayıcıları ince dependency'lerdir (SRP).

İzin listesi: `settings.remote_public_hostname` (https). Boşsa isteğin kendi `Host`'u
(same-origin). `remote_bypass_check=True` (yalnızca dev) iken `Host` ile aynı köken de geçer.
`Origin` yoksa (tarayıcı olmayan istemci) `Sec-Fetch-Site` bakar: `same-site`/`cross-site`
reddedilir, başka değer ya da başlık yoksa geçer — çapraz-köken tarayıcı isteği her zaman
`Origin` taşır.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping

from fastapi import HTTPException, Request, WebSocket, WebSocketException

from ..config import settings

logger = logging.getLogger(__name__)

_FORBIDDEN = HTTPException(status_code=403, detail="Forbidden")
_WS_FORBIDDEN_CODE = 4403
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_FOREIGN_FETCH_SITES = frozenset({"same-site", "cross-site"})


class RemoteOriginPolicy:
    """`Origin`/`Sec-Fetch-Site`/`Host` başlıklarından izin kararı verir (I/O yok)."""

    def is_allowed(self, headers: Mapping[str, str]) -> bool:
        origin = headers.get("origin")
        if origin is None:
            return headers.get("sec-fetch-site", "").strip().lower() not in _FOREIGN_FETCH_SITES
        scheme, sep, authority = origin.strip().lower().partition("://")
        authority = authority.split("/", 1)[0]
        if not sep or not authority:  # "null", boş ya da şemasız Origin
            return False
        return (scheme, authority) in self._allowed_origins(headers)

    @staticmethod
    def _allowed_origins(headers: Mapping[str, str]) -> set[tuple[str, str]]:
        host = headers.get("host", "").strip().lower()
        configured = settings.remote_public_hostname.strip().lower()
        allowed: set[tuple[str, str]] = set()
        if configured:
            allowed.add(("https", configured))
        elif host:
            allowed.add(("https", host))
        if settings.remote_bypass_check and host:
            allowed.update({("https", host), ("http", host)})
        return allowed


_policy = RemoteOriginPolicy()


def _log_denied(path: str, headers: Mapping[str, str]) -> None:
    logger.warning(
        "remote_origin_guard: çapraz-köken istek reddedildi — path=%s origin=%r sec_fetch_site=%r",
        path, headers.get("origin"), headers.get("sec-fetch-site"),
    )


async def remote_origin_guard(request: Request) -> None:
    """Durum-değiştiren HTTP istekleri için Origin denetimi; GET/HEAD/OPTIONS muaf."""
    if request.method in _SAFE_METHODS:
        return
    if not _policy.is_allowed(request.headers):
        _log_denied(request.url.path, request.headers)
        raise _FORBIDDEN


async def remote_origin_guard_ws(websocket: WebSocket) -> None:
    """WS el sıkışması için Origin denetimi — `accept()` öncesi 4403 ile kapanır."""
    if not _policy.is_allowed(websocket.headers):
        _log_denied(websocket.url.path, websocket.headers)
        raise WebSocketException(code=_WS_FORBIDDEN_CODE, reason="Forbidden")
