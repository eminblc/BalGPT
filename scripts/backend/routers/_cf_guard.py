"""Cloudflare Access ön-kimlik katmanı — REMOTE-CF-2.

`/remote/*` route'larına FastAPI dependency olarak eklenecek şekilde
hazırlanmıştır (REMOTE-2 henüz `/remote` router'ını oluşturmadı — bu dosya
o router yazıldığında `Depends(cf_guard)` ile takılır). `guards/localhost_guard.py`
ile aynı SRP kalıbı: tek sorumluluk = isteğin Cloudflare Access üzerinden
geçerli şekilde gelip gelmediğini doğrulamak.

Üç kontrol sırasıyla uygulanır; herhangi biri başarısız olursa jenerik 403
döner (hangi kontrolün başarısız olduğu istemciye asla sızdırılmaz):

  1. `CF-Ray` header'ı — Cloudflare üzerinden geçmeyen istekler bu header'a
     sahip olmaz (origin'e doğrudan erişim / tünel bypass girişimi).
  2. Gerçek TCP bağlantı kaynağı (`scope["raw_client"]`, bkz. `RawPeerCaptureMiddleware`)
     — bu proje Cloudflare Tunnel ile çalıştığından (`cloudflared` →
     `http://localhost:8010`) meşru istekler her zaman loopback'ten
     (127.0.0.1/::1) gelir; loopback değilse Cloudflare'in yayınladığı IP
     aralıklarına (https://www.cloudflare.com/ips-v4, ips-v6) karşı
     doğrulanır (klasik DNS-proxy topolojisi için). **Not:**
     `Cf-Connecting-IP` header'ı burada KULLANILMAZ — o header ziyaretçinin
     gerçek IP'sini taşır, asla bir Cloudflare edge IP'si olmaz; bu yüzden
     header'a karşı IP-aralığı doğrulaması yapmak mantıksal bir hatadır
     (meşru trafik dahil her zaman reddedilir — bkz. REMOTE-CF-2-FIX-1).
     **Ayrıca** `request.client.host` da burada KULLANILMAZ — `main.py`'de
     global olarak eklenen `ProxyHeadersMiddleware(trusted_hosts=["127.0.0.1"])`
     (SEC-H2), ham TCP peer 127.0.0.1 olduğunda `request.client.host`'u
     `X-Forwarded-For` header değeriyle (yine ziyaretçinin gerçek IP'si)
     değiştirir — bu da check #2'yi %100 legit trafik için bile her zaman
     başarısız kılar (bkz. REMOTE-CF-2-FIX-2). `RawPeerCaptureMiddleware`,
     `ProxyHeadersMiddleware`'den daha dış katmanda çalışarak mutasyondan
     önceki ham peer'ı `scope["raw_client"]`'a kopyalar; cf_guard bunu kullanır.
  3. `Cf-Access-Jwt-Assertion` — Cloudflare Access JWT'si, takım domain'inin
     JWKS endpoint'i (`/cdn-cgi/access/certs`) üzerinden RS256 imza + `aud`
     doğrulaması ile kontrol edilir. Beklenen `aud`, `make_cf_guard(aud_attr)`
     ile parametrize edilir (RCC-CF-AUD-1) — `/remote/*` `remote_cf_aud`
     kullanır, `/remote-cc/*` kendi `remote_cc_cf_aud`'unu (boşsa yine
     `remote_cf_aud`'a düşer) — böylece iki yüzey aynı ya da ayrı Cloudflare
     Access Application'a bağlanabilir.

`settings.remote_bypass_check=True` iken tüm kontroller atlanır (yalnızca dev).

Her bypass girişimi security.log'a yapılandırılmış WARNING olarak yazılır ve
owner'a best-effort Telegram/WhatsApp bildirimi gönderilir (bildirim hatası
guard akışını etkilemez).
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import time

import httpx
import jwt
from fastapi import HTTPException, Request, WebSocket, WebSocketException
from jwt import PyJWKClient
from starlette.datastructures import Headers

from ..config import settings

logger = logging.getLogger(__name__)

_CF_IPV4_URL = "https://www.cloudflare.com/ips-v4"
_CF_IPV6_URL = "https://www.cloudflare.com/ips-v6"
_CF_IPS_TIMEOUT = 10
# AUDIT-028: ilk yükleme başarısız olursa liste boş kalır ve loopback dışı tüm
# istekler reddedilir (DNS-proxy topolojisinde origin tamamen kilitlenir).
# Kısa aralıklı yeniden denemeler geçici DNS/ağ hatasını atlatır; toplam
# gecikme sınırlı kalsın diye az sayıda ve kısa tutulmuştur.
_INITIAL_RETRY_DELAYS: tuple[float, ...] = (0.5, 2.0)
# Tüm denemeler başarısızsa her istekte yeniden indirme zinciri başlatmamak için
# bu süre boyunca beklenir (istek başına gecikmeyi sınırlar).
_INITIAL_RETRY_COOLDOWN_SECONDS = 30.0
_FORBIDDEN = HTTPException(status_code=403, detail="Forbidden")
_WS_FORBIDDEN_CODE = 4403

_IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class _CloudflareIpRangeCache:
    """Cloudflare'in yayınladığı IP aralıklarını indirir ve önbelleğe alır (SRP).

    İlk erişimde indirir; sonrasında `settings.remote_cf_ips_refresh_hours`
    aralığında yeniler. Yenileme başarısız olursa (network hatası vb.) önceki
    liste korunur — Cloudflare aralıkları nadiren değiştiği için stale veri,
    origin'i kilitlemekten daha güvenli bir varsayılandır. Liste hiç
    yüklenememişse (ilk indirme başarısız) fail-closed: hiçbir IP geçerli
    sayılmaz — bu yüzden ilk yükleme `_INITIAL_RETRY_DELAYS` kadar kısa aralıkla
    yeniden denenir ve her denemede uyarı loglanır (AUDIT-028); tüm denemeler
    başarısızsa `_INITIAL_RETRY_COOLDOWN_SECONDS` boyunca beklenip sonraki
    istekte zincir baştan denenir.
    """

    def __init__(self) -> None:
        self._networks: list[_IpNetwork] = []
        self._loaded_at: float = 0.0
        self._failed_at: float = 0.0
        self._lock = asyncio.Lock()

    async def is_cloudflare_ip(self, ip_str: str) -> bool:
        await self._refresh_if_stale()
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        return any(addr in net for net in self._networks)

    def _is_fresh(self) -> bool:
        refresh_interval = settings.remote_cf_ips_refresh_hours * 3600
        return bool(self._networks) and (time.monotonic() - self._loaded_at) < refresh_interval

    def _in_retry_cooldown(self) -> bool:
        """İlk yükleme az önce (retry'leriyle birlikte) tamamen başarısız oldu mu?"""
        if self._networks or not self._failed_at:
            return False
        return (time.monotonic() - self._failed_at) < _INITIAL_RETRY_COOLDOWN_SECONDS

    async def _refresh_if_stale(self) -> None:
        if self._is_fresh():
            return
        async with self._lock:
            # Lock beklerken başka bir coroutine zaten yenilemiş olabilir.
            if self._is_fresh() or self._in_retry_cooldown():
                return
            await self._download()

    async def _download(self) -> None:
        """İndirmeyi dener; liste hiç yüklenmemişse kısa aralıklarla tekrarlar (AUDIT-028)."""
        # Elde liste varken tek deneme yeter (stale veri fail-closed'dan iyidir);
        # liste boşken origin kilitli olduğu için yeniden denemeye değer.
        max_attempts = 1 if self._networks else len(_INITIAL_RETRY_DELAYS) + 1
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                networks = await self._fetch()
            except Exception as exc:
                last_exc = exc
                if attempt < max_attempts:
                    delay = _INITIAL_RETRY_DELAYS[attempt - 1]
                    logger.warning(
                        "cf_guard: IP aralığı ilk yüklemesi başarısız (deneme %d/%d), "
                        "%.1f sn sonra yeniden denenecek: %s",
                        attempt, max_attempts, delay, exc,
                    )
                    await asyncio.sleep(delay)
                continue
            self._networks = networks
            self._loaded_at = time.monotonic()
            self._failed_at = 0.0
            logger.info("cf_guard: Cloudflare IP aralıkları yenilendi (%d ağ)", len(networks))
            return

        if self._networks:
            logger.warning(
                "cf_guard: IP aralığı yenileme başarısız, önceki liste korunuyor: %s", last_exc
            )
        else:
            self._failed_at = time.monotonic()
            logger.error(
                "cf_guard: IP aralığı ilk yükleme %d denemede başarısız — liste boş, "
                "tüm istekler reddedilecek; %.0f sn sonra tekrar denenecek: %s",
                max_attempts, _INITIAL_RETRY_COOLDOWN_SECONDS, last_exc,
            )

    async def _fetch(self) -> list[_IpNetwork]:
        """Tek bir indirme denemesi — hata durumunda exception fırlatır (SRP)."""
        async with httpx.AsyncClient(timeout=_CF_IPS_TIMEOUT) as client:
            v4_resp, v6_resp = await asyncio.gather(
                client.get(_CF_IPV4_URL), client.get(_CF_IPV6_URL)
            )
            v4_resp.raise_for_status()
            v6_resp.raise_for_status()
        networks = [
            ipaddress.ip_network(line.strip())
            for line in (v4_resp.text.splitlines() + v6_resp.text.splitlines())
            if line.strip()
        ]
        if not networks:
            # Boş yanıt "başarılı ama kullanılamaz" — başarı sayılırsa fail-closed
            # durumdan çıkamayız; hata olarak ele alıp retry zincirine bırak.
            raise ValueError("Cloudflare IP listesi boş döndü")
        return networks


class _CfAccessJwtVerifier:
    """Cloudflare Access JWT'sini takım domain'inin JWKS'i ile doğrular (SRP).

    JWKS istemcileri takım domain başına önbelleğe alınır (`PyJWKClient`
    kendi anahtar önbelleğini de yönetir). Doğrulama senkron (PyJWT + ağ
    çağrısı) olduğundan `asyncio.to_thread` ile event loop bloklanmadan çalıştırılır.
    """

    def __init__(self) -> None:
        self._jwks_clients: dict[str, PyJWKClient] = {}

    def _get_jwks_client(self, team_domain: str) -> PyJWKClient:
        client = self._jwks_clients.get(team_domain)
        if client is None:
            client = PyJWKClient(f"https://{team_domain}/cdn-cgi/access/certs")
            self._jwks_clients[team_domain] = client
        return client

    async def verify(self, token: str, aud: str) -> bool:
        team_domain = settings.remote_cf_team_domain
        if not team_domain or not aud:
            logger.error(
                "cf_guard: remote_cf_team_domain/aud tanımlı değil — JWT doğrulanamıyor"
            )
            return False
        try:
            return await asyncio.to_thread(self._verify_sync, token, team_domain, aud)
        except Exception as exc:
            logger.warning("cf_guard: CF Access JWT doğrulaması başarısız: %s", exc)
            return False

    def _verify_sync(self, token: str, team_domain: str, aud: str) -> bool:
        jwks_client = self._get_jwks_client(team_domain)
        signing_key = jwks_client.get_signing_key_from_jwt(token)
        jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=aud,
            issuer=f"https://{team_domain}",
        )
        return True


class RawPeerCaptureMiddleware:
    """ASGI middleware — ham TCP peer'ı `ProxyHeadersMiddleware` mutasyondan önce
    `scope["raw_client"]`'a kopyalar (REMOTE-CF-2-FIX-2, SRP: tek iş = yakalama).

    `main.py`'de `app.add_middleware(ProxyHeadersMiddleware, ...)` çağrısından
    SONRA eklenmelidir — Starlette `add_middleware` LIFO çalışır (en son eklenen
    en dış katman olur, isteği ilk o karşılar), bu yüzden bu middleware
    ProxyHeadersMiddleware'den önce çalışıp orijinal `scope["client"]`'ı görür.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] in ("http", "websocket"):
            scope["raw_client"] = scope.get("client")
        await self.app(scope, receive, send)


_ip_cache = _CloudflareIpRangeCache()
_jwt_verifier = _CfAccessJwtVerifier()


async def _alert_bypass_attempt(path: str, client_ip: str, reason: str) -> None:
    """Bypass girişimini security.log'a yazar + owner'a best-effort alert gönderir."""
    logger.warning(
        "cf_guard: bypass girişimi reddedildi — reason=%s path=%s ip=%s",
        reason, path, client_ip,
    )
    if not settings.owner_id:
        return
    # REMOTE-NOTIF-DEDUP-1: IP zaten (örn. rate-limit veya honeypot yoluyla)
    # banlıyken her tekrar bypass denemesinde ayrı Telegram bildirimi gitmesin.
    from ._remote_ban_notify_guard import is_ip_already_banned
    if await is_ip_already_banned(client_ip):
        return
    try:
        from ..adapters.messenger.messenger_factory import get_messenger
        from ..i18n import t
        await get_messenger().send_text(
            settings.owner_id,
            t(
                "remote.cf_guard_bypass_alert",
                settings.default_language,
                path=path,
                ip=client_ip,
            ),
        )
    except Exception as exc:
        logger.debug("cf_guard: bypass alert gönderilemedi: %s", exc)


class _CfAccessDenied(Exception):
    pass


async def _check_cf_access(
    headers: Headers, raw_client: tuple | None, fallback_client_host: str, path: str, aud: str,
) -> None:
    """Ortak doğrulama çekirdeği — transport-agnostic (HTTP `Request` / WS `WebSocket`).

    `cf_guard`/`cf_guard_ws` bu fonksiyonu çağırıp kendi transport'una uygun
    hata tipini (`HTTPException` / `WebSocketException`) fırlatır. `aud`,
    çağıran guard'ın hangi Cloudflare Access Application'ı beklediğini belirler
    (bkz. `make_cf_guard`/`_resolve_aud`) — RCC-CF-AUD-1.
    """
    if settings.remote_bypass_check:
        return

    cf_connecting_ip = headers.get("cf-connecting-ip") or fallback_client_host

    if not headers.get("cf-ray"):
        await _alert_bypass_attempt(path, cf_connecting_ip, "missing_cf_ray")
        raise _CfAccessDenied

    peer_ip = raw_client[0] if raw_client else fallback_client_host
    is_local_tunnel = peer_ip in ("127.0.0.1", "::1")
    if not is_local_tunnel and not (peer_ip and await _ip_cache.is_cloudflare_ip(peer_ip)):
        await _alert_bypass_attempt(path, cf_connecting_ip, "invalid_source_ip")
        raise _CfAccessDenied

    jwt_token = headers.get("cf-access-jwt-assertion", "")
    if not jwt_token or not await _jwt_verifier.verify(jwt_token, aud):
        await _alert_bypass_attempt(path, cf_connecting_ip, "invalid_cf_access_jwt")
        raise _CfAccessDenied


def _resolve_aud(aud_attr: str) -> str:
    """`aud_attr` ayarı boşsa `remote_cf_aud`'a düşer (RCC-CF-AUD-1).

    Tek Cloudflare Access Application'ı birden çok yüzeyin (`/remote/*`,
    `/remote-cc/*`) paylaştığı kurulumlarda özel bir ayar yapılmasına gerek
    kalmaz; ayrı bir Application kullanılıyorsa (kendi AUD'u) ilgili ayar
    doldurulur.
    """
    return getattr(settings, aud_attr, "") or settings.remote_cf_aud


def make_cf_guard(aud_attr: str = "remote_cf_aud"):
    """`cf_guard` üretici — hangi Application'ın AUD'u kullanılacağını parametrize eder (OCP).

    Kullanım:
        from ..routers._cf_guard import cf_guard          # /remote/* — remote_cf_aud
        from ..routers._cf_guard import cf_guard_remote_cc  # /remote-cc/* — remote_cc_cf_aud
    """
    async def _guard(request: Request) -> None:
        try:
            await _check_cf_access(
                request.headers, request.scope.get("raw_client"),
                request.client.host if request.client else "", request.url.path,
                _resolve_aud(aud_attr),
            )
        except _CfAccessDenied as exc:
            raise _FORBIDDEN from exc

    return _guard


def make_cf_guard_ws(aud_attr: str = "remote_cf_aud"):
    """`cf_guard_ws` üretici — `make_cf_guard`'ın WebSocket karşılığı.

    `Depends(cf_guard)` WS route'larda `Request` inject edilemediği için
    çalışmaz (FastAPI TypeError, bkz. EXECUTORS_COMMENTS.md REMOTE-CF-4 notu)
    — üretilen fonksiyon `WebSocket` parametresiyle aynı çekirdek kontrolü uygular.
    """
    async def _guard(websocket: WebSocket) -> None:
        try:
            await _check_cf_access(
                websocket.headers, websocket.scope.get("raw_client"),
                websocket.client.host if websocket.client else "", websocket.url.path,
                _resolve_aud(aud_attr),
            )
        except _CfAccessDenied as exc:
            raise WebSocketException(code=_WS_FORBIDDEN_CODE, reason="Forbidden") from exc

    return _guard


cf_guard = make_cf_guard()
cf_guard.__name__ = "cf_guard"  # introspection (route dependency listesi) __name__'e bakar
cf_guard_ws = make_cf_guard_ws()
cf_guard_ws.__name__ = "cf_guard_ws"
cf_guard_remote_cc = make_cf_guard("remote_cc_cf_aud")
cf_guard_remote_cc.__name__ = "cf_guard_remote_cc"
