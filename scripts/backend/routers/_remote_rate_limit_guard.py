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

from fastapi import HTTPException, Request

from ..config import settings
from ..guards.remote_ip_rate_limiter import RemoteIpRateLimiter

logger = logging.getLogger(__name__)

_FORBIDDEN = HTTPException(status_code=403, detail="Forbidden")
_TOO_MANY_REQUESTS = HTTPException(status_code=429, detail="Too many requests")

_limiter = RemoteIpRateLimiter()


def _client_ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else "?"
    )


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


async def remote_rate_limit_guard(request: Request) -> None:
    """FastAPI dependency — `/remote/*` route'larına `cf_guard`'dan ÖNCE eklenir.

    Sıra: (1) mevcut ip-only ban var mı → (2) global circuit breaker →
    (3) per-IP sliding window. Her adım erken çıkar (fail-fast, ucuz kontrol
    önce — pahalı CF JWT doğrulaması gereksiz yere çalışmasın).
    """
    from ..store.sqlite_store import remote_ban_get, remote_ban_record_failure

    ip = _client_ip(request)

    banned_count, banned_until = await remote_ban_get(ip)
    now = time.time()
    if banned_until > now:
        logger.warning("remote_rate_limit_guard: banlı IP erişim denemesi: ip=%s path=%s", ip, request.url.path)
        raise _FORBIDDEN

    if not _limiter.check_global():
        logger.warning(
            "remote_rate_limit_guard: global rate limit aşıldı (circuit breaker) — path=%s", request.url.path
        )
        raise _TOO_MANY_REQUESTS

    if not _limiter.check_ip(ip):
        _new_count, new_until = await remote_ban_record_failure(ip)
        logger.warning(
            "remote_rate_limit_guard: per-IP rate limit aşıldı — ban uygulandı: ip=%s count=%s path=%s",
            ip, _new_count, request.url.path,
        )
        await _notify_rate_limit_ban(ip, new_until - now)
        raise _TOO_MANY_REQUESTS
