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
  2. `Cf-Connecting-IP` — Cloudflare'in yayınladığı IP aralıklarına
     (https://www.cloudflare.com/ips-v4, ips-v6) karşı doğrulanır.
  3. `Cf-Access-Jwt-Assertion` — Cloudflare Access JWT'si, takım domain'inin
     JWKS endpoint'i (`/cdn-cgi/access/certs`) üzerinden RS256 imza + `aud`
     doğrulaması ile kontrol edilir.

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
from fastapi import HTTPException, Request
from jwt import PyJWKClient

from ..config import settings

logger = logging.getLogger(__name__)

_CF_IPV4_URL = "https://www.cloudflare.com/ips-v4"
_CF_IPV6_URL = "https://www.cloudflare.com/ips-v6"
_FORBIDDEN = HTTPException(status_code=403, detail="Forbidden")

_IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class _CloudflareIpRangeCache:
    """Cloudflare'in yayınladığı IP aralıklarını indirir ve önbelleğe alır (SRP).

    İlk erişimde indirir; sonrasında `settings.remote_cf_ips_refresh_hours`
    aralığında yeniler. Yenileme başarısız olursa (network hatası vb.) önceki
    liste korunur — Cloudflare aralıkları nadiren değiştiği için stale veri,
    origin'i kilitlemekten daha güvenli bir varsayılandır. Liste hiç
    yüklenememişse (ilk indirme başarısız) fail-closed: hiçbir IP geçerli
    sayılmaz.
    """

    def __init__(self) -> None:
        self._networks: list[_IpNetwork] = []
        self._loaded_at: float = 0.0
        self._lock = asyncio.Lock()

    async def is_cloudflare_ip(self, ip_str: str) -> bool:
        await self._refresh_if_stale()
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        return any(addr in net for net in self._networks)

    async def _refresh_if_stale(self) -> None:
        refresh_interval = settings.remote_cf_ips_refresh_hours * 3600
        if self._networks and (time.monotonic() - self._loaded_at) < refresh_interval:
            return
        async with self._lock:
            # Lock beklerken başka bir coroutine zaten yenilemiş olabilir.
            if self._networks and (time.monotonic() - self._loaded_at) < refresh_interval:
                return
            await self._download()

    async def _download(self) -> None:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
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
            self._networks = networks
            self._loaded_at = time.monotonic()
            logger.info("cf_guard: Cloudflare IP aralıkları yenilendi (%d ağ)", len(networks))
        except Exception as exc:
            if self._networks:
                logger.warning(
                    "cf_guard: IP aralığı yenileme başarısız, önceki liste korunuyor: %s", exc
                )
            else:
                logger.error(
                    "cf_guard: IP aralığı ilk yükleme başarısız — liste boş, tüm istekler reddedilecek: %s",
                    exc,
                )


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

    async def verify(self, token: str) -> bool:
        team_domain = settings.remote_cf_team_domain
        aud = settings.remote_cf_aud
        if not team_domain or not aud:
            logger.error(
                "cf_guard: remote_cf_team_domain/remote_cf_aud tanımlı değil — JWT doğrulanamıyor"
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


_ip_cache = _CloudflareIpRangeCache()
_jwt_verifier = _CfAccessJwtVerifier()


async def _alert_bypass_attempt(request: Request, reason: str) -> None:
    """Bypass girişimini security.log'a yazar + owner'a best-effort alert gönderir."""
    client_ip = request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else "?"
    )
    logger.warning(
        "cf_guard: bypass girişimi reddedildi — reason=%s path=%s ip=%s",
        reason, request.url.path, client_ip,
    )
    if not settings.owner_id:
        return
    try:
        from ..adapters.messenger.messenger_factory import get_messenger
        from ..i18n import t
        await get_messenger().send_text(
            settings.owner_id,
            t(
                "remote.cf_guard_bypass_alert",
                settings.default_language,
                path=request.url.path,
                ip=client_ip,
            ),
        )
    except Exception as exc:
        logger.debug("cf_guard: bypass alert gönderilemedi: %s", exc)


async def cf_guard(request: Request) -> None:
    """FastAPI dependency — `/remote/*` route'larına eklenir.

    Kullanım (REMOTE-2 router'ı yazıldığında):
        from ..routers._cf_guard import cf_guard
        router = APIRouter(dependencies=[Depends(cf_guard)])
    """
    if settings.remote_bypass_check:
        return

    if not request.headers.get("cf-ray"):
        await _alert_bypass_attempt(request, "missing_cf_ray")
        raise _FORBIDDEN

    client_ip = request.headers.get("cf-connecting-ip", "")
    if not client_ip or not await _ip_cache.is_cloudflare_ip(client_ip):
        await _alert_bypass_attempt(request, "invalid_source_ip")
        raise _FORBIDDEN

    jwt_token = request.headers.get("cf-access-jwt-assertion", "")
    if not jwt_token or not await _jwt_verifier.verify(jwt_token):
        await _alert_bypass_attempt(request, "invalid_cf_access_jwt")
        raise _FORBIDDEN
