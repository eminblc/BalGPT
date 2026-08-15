"""Kayan oturum (sliding session) middleware'i — RWEB-SESS-1.

Sorun: `guards/remote_auth_guard.py`'deki session token'ı `last_activity`
damgası taşır ve idle timeout bu damgaya bakar; ancak damga YALNIZCA login
anında basılıyordu (`rotate()`/`refresh()` hiçbir route tarafından
çağrılmıyordu). Sonuç: "30 dk hareketsizlik" fiilen "mutlak 30 dk" olarak
davranıyor, tokendaki 8 saatlik mutlak tavana hiç ulaşılamıyordu — aktif
kullanım sırasında bile yarım saatte bir yeniden login gerekiyordu.

Çözüm: geçerli bir `remote_session` cookie'si taşıyan HER `/remote/*`
isteğinde token `refresh()` ile yeniden imzalanır (session_id ve issued_at
korunur) ve cookie yeniden basılır. Mutlak 8 saatlik tavan değişmez.

Neden ASGI middleware (route dependency değil):
  - `/remote/*` handler'larının çoğu `JSONResponse`/`HTMLResponse`'u DOĞRUDAN
    döndürür. FastAPI, handler bir `Response` döndürdüğünde dependency'lere
    enjekte edilen ara `Response` nesnesinin header'larını sonuç yanıta
    KOPYALAMAZ — dependency içinde `response.set_cookie(...)` çağırmak bu
    route'larda sessizce hiçbir şey yapmazdı.
  - Statik SPA asset'leri ve HTML sayfa yüklemeleri (`_pages.py`) oturum
    dependency'sini hiç kullanmaz, ama bunlar da gerçek kullanıcı
    hareketidir; middleware bu istekleri de kapsar.
  - Aynı desen projede zaten var: `routers/remote_cc/_audit_middleware.py`
    ve `_cf_guard.py::RawPeerCaptureMiddleware` (ham ASGI, path-prefix
    filtresi, `BaseHTTPMiddleware` kullanılmaz — gövde tamponlanmaz).

Değmeyeceği durumlar (no-op):
  - `/remote-cc/*` — ayrı bir API yüzeyi, cookie oturumu yok (prefix kontrolü
    `/remote` + `/` sınırıyla yapılır, `startswith("/remote")` DEĞİL).
  - WebSocket scope'ları — handshake sırasında cookie yenilenemez; WS zaten
    uzun ömürlüdür ve HTTP polling'i oturumu canlı tutar.
  - Yanıt zaten `remote_session` cookie'si basıyorsa (login başarısı, logout)
    — ikinci bir `Set-Cookie` yazıp tarayıcıda yarış oluşturmamak için atlanır.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_PREFIX = "/remote"
_COOKIE_NAME = "remote_session"
_COOKIE_MARKER = b"remote_session="


def _is_remote_path(path: str) -> bool:
    """`/remote` ve `/remote/...` eşleşir; `/remote-cc/...` eşleşmez."""
    return path == _PREFIX or path.startswith(_PREFIX + "/")


class RemoteSlidingSessionMiddleware:
    """Ham ASGI middleware — `main.py`de `app.add_middleware(...)` ile eklenir."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not _is_remote_path(scope["path"]):
            await self.app(scope, receive, send)
            return

        token = self._read_cookie(scope)
        if not token:
            await self.app(scope, receive, send)
            return

        from ...guards import get_remote_auth_guard

        sessions = get_remote_auth_guard().sessions
        verified = sessions.verify(token)
        if verified is None or not sessions.needs_refresh(verified[2]):
            await self.app(scope, receive, send)
            return

        refreshed = sessions.refresh(token)
        if refreshed is None:
            await self.app(scope, receive, send)
            return
        extra_headers = sessions.cookie_set_headers(refreshed)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                if not any(
                    k.lower() == b"set-cookie" and _COOKIE_MARKER in v for k, v in headers
                ):
                    headers.extend(extra_headers)
            await send(message)

        await self.app(scope, receive, send_wrapper)

    @staticmethod
    def _read_cookie(scope) -> str | None:
        """`cookie` header'ından `remote_session` değerini çıkarır (Request nesnesi kurmadan)."""
        for key, value in scope.get("headers", []):
            if key.lower() != b"cookie":
                continue
            raw = value.decode("latin-1", errors="replace")
            for part in raw.split(";"):
                name, sep, val = part.strip().partition("=")
                if sep and name == _COOKIE_NAME:
                    return val
        return None


__all__ = ["RemoteSlidingSessionMiddleware"]
