"""Remote CC rate limit guard'ları — genel `/remote-cc/*` limiti + token endpoint sıkı limiti (RCC-6).

`_gate_guard.py`/`_cf_guard.py` ile aynı ince FastAPI-dependency katmanı;
sayım mantığı `guards/remote_cc_rate_limiter.py`'deki saf `RateLimiter`
örneklerine devredilir (bu dosya yalnızca FastAPI + IP çözümleme + log'u
birleştirir — orchestration, SRP).

IP çözümleme `routers/_client_ip.py::client_ip` (tek kaynak) ile aynı gerekçe:
`/remote-cc/*` her zaman `cf_guard`'ın ARKASINDA çalışır (router seviyesi
dependency sırası, bkz. `__init__.py`), yani ham peer loopback iken
`Cf-Connecting-IP` Cloudflare tarafından doğrulanmış ziyaretçi IP'sidir — `X-Forwarded-For`
tabanlı `api_rate_limiter.py` yaklaşımından daha güvenilirdir.

AUDIT-019 istisnası: `settings.remote_bypass_check=True` iken `cf_guard`
hiçbir kontrol yapmadan döner (bkz. `_cf_guard.py::_check_cf_access`), yani
`Cf-Connecting-IP` doğrulanmamış/sahtelenebilir bir başlığa iner — her istekte
farklı bir değer göndermek limit sayacını tamamen etkisiz kılardı. O modda
anahtar, `RawPeerCaptureMiddleware`'in sakladığı ham TCP peer'a düşer.
"""
from __future__ import annotations

import logging

from fastapi import HTTPException, Request

from ...config import settings
from ...guards.remote_cc_rate_limiter import general_rate_limiter, token_rate_limiter
from .._client_ip import client_ip as _trusted_client_ip
from .._client_ip import raw_peer

logger = logging.getLogger(__name__)

_TOO_MANY_REQUESTS = HTTPException(status_code=429, detail="Too many requests")


def _client_ip(request: Request) -> str:
    if settings.remote_bypass_check:
        return raw_peer(request) or "?"
    return _trusted_client_ip(request)


async def remote_cc_rate_limit_guard(request: Request) -> None:
    """Router seviyesinde TÜM `/remote-cc/*` route'larına eklenir (genel limit)."""
    ip = _client_ip(request)
    if not general_rate_limiter.check(ip):
        logger.warning("remote_cc rate limit (genel) aşıldı: ip=%s path=%s", ip, request.url.path)
        raise _TOO_MANY_REQUESTS


async def remote_cc_token_rate_limit_guard(request: Request) -> None:
    """Yalnızca `POST /auth/token` route'una eklenir (sıkı limit, genel limitin üstüne)."""
    ip = _client_ip(request)
    if not token_rate_limiter.check(ip):
        logger.warning("remote_cc rate limit (token) aşıldı: ip=%s", ip)
        raise _TOO_MANY_REQUESTS


__all__ = ["remote_cc_rate_limit_guard", "remote_cc_token_rate_limit_guard"]
