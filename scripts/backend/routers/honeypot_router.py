"""Honeypot endpoint'leri — otomatik tarayıcı/bot tespiti (REMOTE-7).

Gerçek bir yönetim paneli/login/`.env` uç noktası bu projede YOKTUR;
`/admin`, `/wp-admin`, `/login`, `/.env` gibi yollar yalnızca kötü niyetli
tarayıcıların (Shodan/masscan/wp-scan tarzı botlar) hedef aldığı klasik
yollardır. Bu router'a düşen HERHANGİ bir istek başka türlü açıklanamaz —
meşru hiçbir istemci bu yollara istek atmaz.

Tetiklendiğinde:
  1. İstemci IP'si anında 24 saat banlanır (`remote_ban_force`, REMOTE-CF-3
     ile AYNI `remote_bans` tablosu — ip-only anahtar, çift sayaç yok).
  2. `remote_audit.log` + `security.log`'a yapılandırılmış uyarı yazılır.
  3. Owner'a best-effort Telegram bildirimi gönderilir.
  4. İstemciye jenerik 404 dönülür — honeypot'un tespit edildiği asla
     sızdırılmaz (403/429 gibi "burada bir şey var ama erişemiyorsun"
     bilgisi vermez).

`/remote/*` prefix'inin DIŞINDadır (kök seviyede) — botlar genelde
Cloudflare Access/tünel farkında olmadan doğrudan domaine bu yolları dener.
"""
from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..config import settings

logger = logging.getLogger(__name__)

router = APIRouter()

_HONEYPOT_PATHS = ("/admin", "/wp-admin", "/login", "/.env")
_NOT_FOUND = JSONResponse({"detail": "Not Found"}, status_code=404)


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


async def _notify_honeypot(path: str, ip: str, user_agent: str) -> None:
    if not settings.owner_id:
        return
    try:
        from ..adapters.messenger.messenger_factory import get_messenger
        from ..i18n import t
        ts = time.strftime("%d.%m.%Y %H:%M:%S", time.localtime())
        await get_messenger().send_text(
            settings.owner_id,
            t("remote.honeypot_alert", settings.default_language, path=path, ip=ip, ua=user_agent, ts=ts),
        )
    except Exception as exc:
        logger.debug("honeypot_router: bildirim gönderilemedi: %s", exc)


async def _handle_honeypot_hit(request: Request) -> JSONResponse:
    from ..store.sqlite_store import remote_ban_force
    from ._remote_ban_notify_guard import is_ip_already_banned

    ip = _client_ip(request)
    user_agent = request.headers.get("user-agent", "")
    # REMOTE-NOTIF-DEDUP-1: banlanmadan ÖNCEKİ durumu kontrol et — zaten
    # banlıysa (tekrar deneme) yeni Telegram bildirimi gönderme, sadece logla.
    already_banned = await is_ip_already_banned(ip)
    await remote_ban_force(ip)
    logger.warning(
        "honeypot_router: tetiklendi — path=%s ip=%s ua=%r already_banned=%s",
        request.url.path, ip, user_agent[:120], already_banned,
    )
    if not already_banned:
        await _notify_honeypot(request.url.path, ip, user_agent)
    return _NOT_FOUND


for _path in _HONEYPOT_PATHS:
    router.add_api_route(
        _path, _handle_honeypot_hit, methods=["GET", "POST"], include_in_schema=False,
    )
