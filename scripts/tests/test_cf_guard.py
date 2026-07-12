"""cf_guard testleri — Cloudflare Access ön-kimlik katmanı (REMOTE-CF-2).

Kapsam (YAPILACAKLAR.md'de test boşluğu olarak işaretlenmişti):
- RawPeerCaptureMiddleware'in `http` VE `websocket` scope'larında `raw_client`'ı
  doğru set ettiği (regresyon: middleware yalnızca `http` kontrol ediyordu,
  WebSocket bağlantılarında `raw_client` hiç set edilmiyordu — cf_guard_ws bu
  yüzden ProxyHeadersMiddleware'in X-Forwarded-For ile üzerine yazdığı gerçek
  ziyaretçi IP'sine düşüp meşru /remote/ws bağlantılarını reddediyordu).
- cf_guard() üç kontrolün (cf-ray, kaynak IP, JWT) her birini ayrı ayrı.
- Sahte Cf-Connecting-IP header'ı ile bypass denemesinin hâlâ reddedildiği
  (REMOTE-CF-2-FIX-1 regresyonu — header asla IP-aralığı doğrulamasında
  kullanılmamalı, yalnızca gerçek TCP peer kullanılmalı).
"""
import pytest
from fastapi import HTTPException, WebSocketException
from starlette.datastructures import Headers
from unittest.mock import AsyncMock, MagicMock, patch

from backend.routers import _cf_guard
from backend.routers._cf_guard import (
    RawPeerCaptureMiddleware,
    _CfAccessDenied,
    _check_cf_access,
    cf_guard,
    cf_guard_ws,
)


def _mock_settings(bypass: bool = False) -> MagicMock:
    s = MagicMock()
    s.remote_bypass_check = bypass
    return s


# ── RawPeerCaptureMiddleware ───────────────────────────────────────

@pytest.mark.asyncio
async def test_raw_peer_captured_for_http_scope():
    scope = {"type": "http", "client": ("203.0.113.5", 4444)}
    mw = RawPeerCaptureMiddleware(AsyncMock())
    await mw(scope, AsyncMock(), AsyncMock())
    assert scope["raw_client"] == ("203.0.113.5", 4444)


@pytest.mark.asyncio
async def test_raw_peer_captured_for_websocket_scope():
    """Regresyon: middleware önceden yalnızca 'http' scope'unu kontrol ediyordu."""
    scope = {"type": "websocket", "client": ("203.0.113.5", 4444)}
    mw = RawPeerCaptureMiddleware(AsyncMock())
    await mw(scope, AsyncMock(), AsyncMock())
    assert scope["raw_client"] == ("203.0.113.5", 4444)


@pytest.mark.asyncio
async def test_raw_peer_not_captured_for_lifespan_scope():
    scope = {"type": "lifespan"}
    mw = RawPeerCaptureMiddleware(AsyncMock())
    await mw(scope, AsyncMock(), AsyncMock())
    assert "raw_client" not in scope


# ── _check_cf_access ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_bypass_check_skips_all_validation():
    with patch.object(_cf_guard, "settings", _mock_settings(bypass=True)):
        await _check_cf_access(Headers({}), None, "", "/remote/login")  # raise etmemeli


@pytest.mark.asyncio
async def test_missing_cf_ray_rejected():
    with patch.object(_cf_guard, "settings", _mock_settings()), \
         patch.object(_cf_guard, "_alert_bypass_attempt", AsyncMock()) as alert:
        with pytest.raises(_CfAccessDenied):
            await _check_cf_access(Headers({}), None, "1.2.3.4", "/remote/login")
    assert alert.await_args.args[2] == "missing_cf_ray"


@pytest.mark.asyncio
async def test_loopback_peer_skips_ip_range_check_and_reaches_jwt():
    headers = Headers({"cf-ray": "abc123", "cf-access-jwt-assertion": "token"})
    with patch.object(_cf_guard, "settings", _mock_settings()), \
         patch.object(_cf_guard, "_jwt_verifier") as jwt_verifier:
        jwt_verifier.verify = AsyncMock(return_value=True)
        await _check_cf_access(headers, ("127.0.0.1", 0), "1.2.3.4", "/remote/ws")
    jwt_verifier.verify.assert_awaited_once_with("token")


@pytest.mark.asyncio
async def test_non_cloudflare_non_loopback_source_rejected():
    headers = Headers({"cf-ray": "abc123"})
    with patch.object(_cf_guard, "settings", _mock_settings()), \
         patch.object(_cf_guard, "_ip_cache") as ip_cache, \
         patch.object(_cf_guard, "_alert_bypass_attempt", AsyncMock()) as alert:
        ip_cache.is_cloudflare_ip = AsyncMock(return_value=False)
        with pytest.raises(_CfAccessDenied):
            await _check_cf_access(headers, ("188.119.61.108", 0), "188.119.61.108", "/remote/ws")
    assert alert.await_args.args[2] == "invalid_source_ip"


@pytest.mark.asyncio
async def test_fake_cf_connecting_ip_header_does_not_bypass_source_check():
    """Regresyon (REMOTE-CF-2-FIX-1): sahte Cf-Connecting-IP header'ı IP-aralığı
    doğrulamasında asla kullanılmamalı — yalnızca gerçek TCP peer kullanılır."""
    headers = Headers({"cf-ray": "abc123", "cf-connecting-ip": "1.1.1.1"})
    with patch.object(_cf_guard, "settings", _mock_settings()), \
         patch.object(_cf_guard, "_ip_cache") as ip_cache, \
         patch.object(_cf_guard, "_alert_bypass_attempt", AsyncMock()):
        ip_cache.is_cloudflare_ip = AsyncMock(return_value=False)
        with pytest.raises(_CfAccessDenied):
            await _check_cf_access(headers, ("203.0.113.9", 0), "1.1.1.1", "/remote/ws")
    ip_cache.is_cloudflare_ip.assert_awaited_once_with("203.0.113.9")


@pytest.mark.asyncio
async def test_missing_jwt_rejected():
    headers = Headers({"cf-ray": "abc123"})
    with patch.object(_cf_guard, "settings", _mock_settings()), \
         patch.object(_cf_guard, "_alert_bypass_attempt", AsyncMock()) as alert:
        with pytest.raises(_CfAccessDenied):
            await _check_cf_access(headers, ("127.0.0.1", 0), "1.2.3.4", "/remote/ws")
    assert alert.await_args.args[2] == "invalid_cf_access_jwt"


@pytest.mark.asyncio
async def test_valid_jwt_passes_all_checks():
    headers = Headers({"cf-ray": "abc123", "cf-access-jwt-assertion": "good-token"})
    with patch.object(_cf_guard, "settings", _mock_settings()), \
         patch.object(_cf_guard, "_jwt_verifier") as jwt_verifier:
        jwt_verifier.verify = AsyncMock(return_value=True)
        await _check_cf_access(headers, ("127.0.0.1", 0), "1.2.3.4", "/remote/login")  # raise etmemeli


# ── cf_guard / cf_guard_ws — transport'a özgü hata sarmalama ───────

@pytest.mark.asyncio
async def test_cf_guard_wraps_denial_as_http_403():
    request = MagicMock()
    request.headers = Headers({})
    request.scope = {}
    request.client = MagicMock(host="1.2.3.4")
    request.url.path = "/remote/login"

    with patch.object(_cf_guard, "settings", _mock_settings()), \
         patch.object(_cf_guard, "_alert_bypass_attempt", AsyncMock()):
        with pytest.raises(HTTPException) as exc_info:
            await cf_guard(request)
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_cf_guard_ws_wraps_denial_as_websocket_exception():
    ws = MagicMock()
    ws.headers = Headers({})
    ws.scope = {}
    ws.client = MagicMock(host="1.2.3.4")
    ws.url.path = "/remote/ws"

    with patch.object(_cf_guard, "settings", _mock_settings()), \
         patch.object(_cf_guard, "_alert_bypass_attempt", AsyncMock()):
        with pytest.raises(WebSocketException) as exc_info:
            await cf_guard_ws(ws)
    assert exc_info.value.code == 4403
