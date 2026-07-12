"""IP rate limit + brute-force koordinasyon katmanı — `/remote/*` için (REMOTE-7).

`_cf_guard.py` / `_public_gate_guard.py` ile aynı kalıp: router seviyesinde
`Depends(remote_rate_limit_guard)` olarak eklenir; sayım mantığı
`guards/remote_ip_rate_limiter.py`'deki saf `RemoteIpRateLimiter` sınıfına
devredilir (DB/network bilmez), bu modül ise FastAPI + DB (ban) + Telegram
bildirimini birleştirir (orchestration, SRP).

Koordinasyon (REMOTE-CF-3 ile çift sayaç açılmaz):
  - Ban listesi burada da `store/repositories/remote_ban_repo.py`'deki AYNI
    `remote_bans` tablosunu kullanır — yalnızca anahtar farklıdır: login
    ban'ları `ip:hesap`, buradaki rate-limit ban'ları yalnızca `ip`.
  - Global sınır (tüm IP'lerin toplamı) aşıldığında circuit-breaker olarak
    403/429 döner ama BAN uygulanmaz (aggregate — tek bir IP'yi suçlamaz).
  - Per-IP sınır aşıldığında `remote_ban_record_failure(ip)` ile AYNI
    escalating (15 dk → 3. ihlalde 24 saat) mantık tetiklenir.

Her ihlal `remote_audit.log` + `security.log`'a yazılır; per-IP ban
tetiklendiğinde owner'a best-effort Telegram bildirimi gönderilir.
"""
from __future__ import annotations

import logging
import time

from fastapi import HTTPException, Request, WebSocket, WebSocketException
from starlette.datastructures import Headers

from ..config import settings
from ..guards.remote_ip_rate_limiter import RemoteIpRateLimiter

logger = logging.getLogger(__name__)

_FORBIDDEN = HTTPException(status_code=403, detail="Forbidden")
_TOO_MANY_REQUESTS = HTTPException(status_code=429, detail="Too many requests")
_WS_FORBIDDEN_CODE = 4403
_WS_TOO_MANY_REQUESTS_CODE = 4429

_limiter = RemoteIpRateLimiter()


def _client_ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else "?"
    )


def _client_ip_ws(headers: Headers, client_host: str) -> str:
    return headers.get("cf-connecting-ip") or client_host


async def _notify_rate_limit_ban(ip: str, remaining_seconds: float) -> None:
    """Per-IP rate-limit ban'ı owner'a best-effort Telegram bildirimi olarak iletir."""
    if not settings.owner_id:
        return
    try:
        from ..adapters.messenger.messenger_factory import get_messenger
        from ..i18n import t
        ts = time.strftime("%d.%m.%Y %H:%M:%S", time.localtime())
        await get_messenger().send_text(
            settings.owner_id,
            t(
                "remote.rate_limit_ban", settings.default_language,
                ip=ip, ts=ts, remaining_min=max(1, int(remaining_seconds // 60)),
            ),
        )
    except Exception as exc:
        logger.debug("remote_rate_limit_guard: bildirim gönderilemedi: %s", exc)


class _RateLimitForbidden(Exception):
    pass


class _RateLimitTooMany(Exception):
    pass


async def _check_rate_limit(ip: str, path: str) -> None:
    """Ortak çekirdek — (1) ip-only ban → (2) global circuit breaker →
    (3) per-IP sliding window. Transport-agnostic: HTTP/WS sarmalayıcıları
    bu fonksiyonun fırlattığı iç exception'ları kendi hata tipine çevirir.
    """
    from ..store.sqlite_store import remote_ban_get, remote_ban_record_failure

    banned_count, banned_until = await remote_ban_get(ip)
    now = time.time()
    if banned_until > now:
        logger.warning("remote_rate_limit_guard: banlı IP erişim denemesi: ip=%s path=%s", ip, path)
        raise _RateLimitForbidden

    if not _limiter.check_global():
        logger.warning(
            "remote_rate_limit_guard: global rate limit aşıldı (circuit breaker) — path=%s", path
        )
        raise _RateLimitTooMany

    if not _limiter.check_ip(ip):
        _new_count, new_until = await remote_ban_record_failure(ip)
        logger.warning(
            "remote_rate_limit_guard: per-IP rate limit aşıldı — ban uygulandı: ip=%s count=%s path=%s",
            ip, _new_count, path,
        )
        await _notify_rate_limit_ban(ip, new_until - now)
        raise _RateLimitTooMany


async def remote_rate_limit_guard(request: Request) -> None:
    """FastAPI dependency (HTTP) — `/remote/*` route'larına `cf_guard`'dan ÖNCE eklenir."""
    try:
        await _check_rate_limit(_client_ip(request), request.url.path)
    except _RateLimitForbidden:
        raise _FORBIDDEN
    except _RateLimitTooMany:
        raise _TOO_MANY_REQUESTS


async def remote_rate_limit_guard_ws(websocket: WebSocket) -> None:
    """FastAPI dependency (WebSocket) — `remote_rate_limit_guard`'ın WS karşılığı.

    `Depends(remote_rate_limit_guard)` WS route'larda `Request` inject
    edilemediği için çalışmaz (FastAPI TypeError) — bu ayrı fonksiyon
    `WebSocket` parametresiyle aynı çekirdek kontrolü uygular.
    """
    ip = _client_ip_ws(websocket.headers, websocket.client.host if websocket.client else "?")
    try:
        await _check_rate_limit(ip, websocket.url.path)
    except _RateLimitForbidden as exc:
        raise WebSocketException(code=_WS_FORBIDDEN_CODE, reason="Forbidden") from exc
    except _RateLimitTooMany as exc:
        raise WebSocketException(code=_WS_TOO_MANY_REQUESTS_CODE, reason="Too many requests") from exc
