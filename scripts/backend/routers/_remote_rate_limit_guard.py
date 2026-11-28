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
from ..guards.localhost_guard import _is_loopback_ip
from ..guards.remote_ip_rate_limiter import RemoteIpRateLimiter

logger = logging.getLogger(__name__)

_FORBIDDEN = HTTPException(status_code=403, detail="Forbidden")
_TOO_MANY_REQUESTS = HTTPException(status_code=429, detail="Too many requests")
_WS_FORBIDDEN_CODE = 4403
_WS_TOO_MANY_REQUESTS_CODE = 4429

_limiter = RemoteIpRateLimiter(max_per_ip_per_minute=90)
# REMOTE-RL-1: SPA tek bir sayfa yüklemesinde ~15 paralel /remote/api/* +
# /remote/ws/* çağrısı yapıyor (status/models/sessions/schedules/calendar/
# i18n/voice/history + 2 WS handshake); eski varsayılan 30/dk bu tek
# yüklemeyi bile aşabiliyordu (asset route'ları REMOTE-ASSET-1 ile muaf
# tutulduktan sonra da). Global circuit breaker (300/dk, tüm IP'ler toplamı)
# değişmedi — o zaten tek kullanıcı için hiç dolmuyor.


class _RateLimitFailureDebouncer:
    """Aynı IP için art arda gelen limit-aşım olaylarını TEK strike say.

    REMOTE-RL-1: `check_ip()` limiti aşan HER istek `remote_ban_record_failure`
    çağırıyordu — bir sayfa yüklemesindeki paralel istekler (aynı milisaniye
    içinde onlarca) pencere dolduğu anda hepsi art arda başarısız sayılıyor,
    3 strike eşiğine TEK bir sayfa yüklemesinde ulaşılıp ban_count anında
    büyüyordu (owner'ın kendi IP'si 2 sayfa yüklemesinde 24 saatlik banın
    eşiğine geldi — bkz. security.log 2026-07-12 18:03). Aynı IP için son
    kayıttan `_cooldown` saniye geçmedikçe yeni strike kaydedilmemesi bir
    burst'ü tek strike'a indirir; zaman içinde yayılmış gerçek art arda
    ihlaller yine birkaç saniye arayla 3 strike'ta banlanır.
    """

    def __init__(self, cooldown: float) -> None:
        self._cooldown = cooldown
        self._last_recorded: dict[str, float] = {}

    def should_record(self, ip: str, now: float) -> bool:
        last = self._last_recorded.get(ip, 0.0)
        if now - last < self._cooldown:
            return False
        self._last_recorded[ip] = now
        return True


_failure_debouncer = _RateLimitFailureDebouncer(cooldown=10.0)


def _ban_key_ip(headers: Headers, raw_peer: str) -> str:
    """Ban/limit anahtarı — SEC-SKILL-P16A-015: `CF-Connecting-IP` yalnız ham TCP peer
    loopback ise (yerel `cloudflared` tüneli) kullanılır.

    Servis yerel ağa açık arayüzde dinlediği ve bu guard `cf_guard`'dan önce çalıştığı
    için origin'e doğrudan gelen istemci başlığı kendisi yazabilir; güvenilmeyen
    kaynakta başlık yok sayılır, anahtar ham peer'ın kendisidir. Böylece sahte başlıkla
    başka bir IP (sahibin IP'si dahil) `remote_bans`'a düşürülemez.
    """
    if _is_loopback_ip(raw_peer):
        return headers.get("cf-connecting-ip") or raw_peer
    return raw_peer


def _client_ip(request: Request) -> str:
    raw = request.scope.get("raw_client")  # RawPeerCaptureMiddleware (bkz. _cf_guard)
    if raw:
        peer = raw[0]
    else:
        peer = request.client.host if request.client else "?"
    return _ban_key_ip(request.headers, peer)


def _client_ip_ws(headers: Headers, client_host: str, raw_client: tuple | None = None) -> str:
    return _ban_key_ip(headers, raw_client[0] if raw_client else client_host)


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
        if not _failure_debouncer.should_record(ip, now):
            # REMOTE-RL-1: aynı burst içindeki tekrar eden aşımlar zaten bir
            # strike kaydetti — client yine 429 alır ama ban sayacı şişmez.
            logger.debug(
                "remote_rate_limit_guard: per-IP rate limit aşıldı (debounce — strike sayılmadı): "
                "ip=%s path=%s",
                ip, path,
            )
            raise _RateLimitTooMany
        new_count, new_until = await remote_ban_record_failure(ip)
        logger.warning(
            "remote_rate_limit_guard: per-IP rate limit aşıldı — strike kaydedildi: "
            "ip=%s ban_count=%s banned_until=%s path=%s",
            ip, new_count, new_until, path,
        )
        # REMOTE-RL-1: `banned_until` yalnızca eşik (3 strike) aşıldığında
        # gelecekte bir zaman taşır — aksi halde 0 döner. Eskiden bu kontrol
        # yoktu ve her strike'ta (henüz ban yokken bile) owner'a hatalı
        # "banlandın" bildirimi gidiyordu.
        if new_until > now:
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
    ip = _client_ip_ws(
        websocket.headers,
        websocket.client.host if websocket.client else "?",
        websocket.scope.get("raw_client"),
    )
    try:
        await _check_rate_limit(ip, websocket.url.path)
    except _RateLimitForbidden as exc:
        raise WebSocketException(code=_WS_FORBIDDEN_CODE, reason="Forbidden") from exc
    except _RateLimitTooMany as exc:
        raise WebSocketException(code=_WS_TOO_MANY_REQUESTS_CODE, reason="Too many requests") from exc
