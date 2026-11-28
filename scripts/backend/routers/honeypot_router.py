"""Honeypot endpoint'leri — otomatik tarayıcı/bot tespiti (REMOTE-7).

Gerçek bir yönetim paneli/login/`.env` uç noktası bu projede YOKTUR;
`/admin`, `/wp-admin`, `/login`, `/.env` gibi yollar yalnızca kötü niyetli
tarayıcıların (Shodan/masscan/wp-scan tarzı botlar) hedef aldığı klasik
yollardır. Bu router'a düşen HERHANGİ bir istek başka türlü açıklanamaz —
meşru hiçbir istemci bu yollara istek atmaz.

Tetiklendiğinde:
  1. Ham TCP peer LOOPBACK DEĞİLSE (origin'e doğrudan erişen bot/LAN) IP
     anında 24 saat banlanır (`remote_ban_force`, REMOTE-CF-3 ile AYNI
     `remote_bans` tablosu — ip-only anahtar, çift sayaç yok). Peer loopback
     ise istek cloudflared tünelinden gelmiştir (HONEY-1): 127.0.0.1'i
     banlamak saldırganı DURDURMAZ (`/remote/*` guard'ları ban anahtarı
     olarak `cf-connecting-ip` kullanır), yalnızca sunucu-içi
     `curl localhost:8010/remote/...` testlerini 403'ler ve bildirim
     dedup'unu zehirlerdi — ban atlanır, log + bildirim devam eder.
  2. `remote_audit.log` + `security.log`'a yapılandırılmış uyarı yazılır —
     `cf-connecting-ip` değeri "doğrulanmamış" etiketiyle log ve bildirime
     eklenir (HONEY-2); ban kararına ASLA girmez (spoof edilebilir, bkz.
     `_client_ip`).
  3. Owner'a best-effort Telegram bildirimi gönderilir — bildirim sıklığı
     `HoneypotNotifyThrottle` ile sınırlanır (HONEY-3, `_honeypot_throttle.py`:
     (peer, cf-ip) çifti başına pencere içinde tek bildirim + global tavan).
  4. İstemciye jenerik 404 dönülür — honeypot'un tespit edildiği asla
     sızdırılmaz (403/429 gibi "burada bir şey var ama erişemiyorsun"
     bilgisi vermez). HEAD de yakalanır (HONEY-4) — aksi halde 405 dönerdi
     ve "bu yol var" bilgisi sızardı.

`/remote/*` prefix'inin DIŞINDadır (kök seviyede) — botlar genelde
Cloudflare Access/tünel farkında olmadan doğrudan domaine bu yolları dener.
"""
from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..config import settings
from ._honeypot_throttle import HoneypotNotifyThrottle

logger = logging.getLogger(__name__)

router = APIRouter()

# HONEY-4: klasik bot probe yolları — gerçek route'larla çakışmadığı sürece
# yeni yol oradaki diğer yollarla da çakışmamalı.
_HONEYPOT_PATHS = (
    "/admin",
    "/wp-admin",
    "/login",
    "/.env",
    "/wp-login.php",
    "/xmlrpc.php",
    "/phpmyadmin",
    "/.git/config",
    "/.aws/credentials",
    "/actuator/env",
)
_LOOPBACK_IPS = ("127.0.0.1", "::1")
_NOT_FOUND = JSONResponse({"detail": "Not Found"}, status_code=404)

_throttle = HoneypotNotifyThrottle()


def _client_ip(request: Request) -> str:
    """Ham TCP peer IP'sini döndürür — `cf-connecting-ip` header'ına GÜVENİLMEZ.

    Bu router `/remote/*` dışındadır, yani Cloudflare Access'in koruduğu bir
    yüzey değildir: botlar tüneli/CF'yi atlayıp doğrudan origin'e istek
    atabilir. Bu durumda `cf-connecting-ip` header'ı tamamen istemci
    kontrolündedir (spoof edilebilir) — ona güvenmek saldırganın rastgele
    bir IP'yi banlatabilmesine (ban-poisoning) veya kendi gerçek IP'sini
    rate-limit/ban takibinden gizlemesine (DoS primitifi) izin verir (bkz.
    `_cf_guard.py` — aynı header aynı gerekçeyle orada da reddedilir).
    `RawPeerCaptureMiddleware` (main.py'de global middleware, `_cf_guard.py`)
    `ProxyHeadersMiddleware` mutasyonundan ÖNCEKİ ham TCP peer'ı
    `scope["raw_client"]`'a kopyalar; burada onu kullanıyoruz.
    """
    raw_client = request.scope.get("raw_client")
    if raw_client:
        return raw_client[0]
    return request.client.host if request.client else "?"


def _md_safe(value: str, max_len: int = 160) -> str:
    """İstemci kontrollü alanı bildirimdeki Markdown code-span'i için güvenceye al.

    `remote.honeypot_alert` şablonu dinamik alanları `` ` `` içine alır — span
    içinde `_`/`*` inert kalır (UA'daki "iPhone OS 17_5_1" gibi değerler
    Telegram Markdown v1 parse'ını bozup 400 fallback'ine düşürüyordu,
    HONEY-MD-1). Span'i kapatabilecek backtick temizlenir, boş değer "-"
    olur, aşırı uzun değer kırpılır (UA sınırsız uzunlukta gelebilir).
    """
    value = (value or "-").replace("`", "'")
    if len(value) > max_len:
        value = value[: max_len - 1] + "…"
    return value


async def _notify_honeypot(
    path: str, host: str, ip: str, cf_ip: str, user_agent: str, ban_applied: bool,
) -> None:
    if not settings.owner_id or not settings.honeypot_notify_owner:
        return
    try:
        from ..adapters.messenger.messenger_factory import get_messenger
        from ..i18n import t
        lang = settings.default_language
        ts = time.strftime("%d.%m.%Y %H:%M:%S", time.localtime())
        ban_note = t(
            "remote.honeypot_ban_applied" if ban_applied else "remote.honeypot_ban_skipped",
            lang,
        )
        await get_messenger().send_text(
            settings.owner_id,
            t(
                "remote.honeypot_alert", lang,
                path=_md_safe(path), host=_md_safe(host), ip=_md_safe(ip),
                cf_ip=_md_safe(cf_ip), ua=_md_safe(user_agent), ts=ts,
                ban_note=ban_note,
            ),
        )
    except Exception as exc:
        logger.debug("honeypot_router: bildirim gönderilemedi: %s", exc)


async def _notify_muted() -> None:
    """Global bildirim tavanı aşıldığında pencere başına tek kez gönderilir (HONEY-3)."""
    if not settings.owner_id or not settings.honeypot_notify_owner:
        return
    try:
        from ..adapters.messenger.messenger_factory import get_messenger
        from ..i18n import t
        await get_messenger().send_text(
            settings.owner_id,
            t(
                "remote.honeypot_alert_muted", settings.default_language,
                cap=_throttle.cap_max, window_min=_throttle.cap_window_minutes,
            ),
        )
    except Exception as exc:
        logger.debug("honeypot_router: mute bildirimi gönderilemedi: %s", exc)


async def _handle_honeypot_hit(request: Request) -> JSONResponse:
    from ..store.sqlite_store import remote_ban_force
    from ._remote_ban_notify_guard import is_ip_already_banned

    ip = _client_ip(request)
    cf_ip = request.headers.get("cf-connecting-ip", "")
    host = request.headers.get("host", "")
    user_agent = request.headers.get("user-agent", "")
    is_loopback = ip in _LOOPBACK_IPS
    already_banned = False
    if not is_loopback:
        # Yalnızca log alanı için okunur (REMOTE-NOTIF-DEDUP-1 bildirim kararı
        # artık throttle'da) — tekrar eden saldırganı logda işaretler.
        already_banned = await is_ip_already_banned(ip)
        await remote_ban_force(ip)
    logger.warning(
        "honeypot_router: tetiklendi — path=%s host=%s ip=%s cf_ip(doğrulanmamış)=%s "
        "ua=%r banned=%s already_banned=%s",
        request.url.path, host, ip, cf_ip or "-", user_agent[:120],
        not is_loopback, already_banned,
    )
    decision = _throttle.decide(f"{ip}|{cf_ip}")
    if decision == HoneypotNotifyThrottle.NOTIFY:
        await _notify_honeypot(
            request.url.path, host, ip, cf_ip, user_agent, ban_applied=not is_loopback,
        )
    elif decision == HoneypotNotifyThrottle.NOTIFY_MUTED:
        await _notify_muted()
    return _NOT_FOUND


for _path in _HONEYPOT_PATHS:
    router.add_api_route(
        _path, _handle_honeypot_hit,
        methods=["GET", "POST", "HEAD"], include_in_schema=False,
    )
