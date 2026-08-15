"""require_api_key FastAPI dependency testleri.

FastAPI'nin test client'ı olmadan, dependency fonksiyonunu doğrudan çağırarak test eder.
"""
import pytest
from unittest.mock import patch, MagicMock
from fastapi import HTTPException


async def _call_require_api_key(x_api_key: str | None):
    from backend.guards.api_key import require_api_key
    return await require_api_key(x_api_key=x_api_key)


# ── api_key tanımlı değil ─────────────────────────────────────────

async def test_no_api_key_configured_dev_mode_raises_500():
    """SEC-AUTH-5: api_key boş + dev → 500 (fail-closed, dev atlatması yok)."""
    with patch("backend.guards.api_key.settings") as s:
        s.api_key = None
        s.environment = "development"
        with pytest.raises(HTTPException) as exc_info:
            await _call_require_api_key(None)
    assert exc_info.value.status_code == 500


async def test_no_api_key_configured_dev_mode_with_header_raises_500():
    """SEC-AUTH-5: api_key boşken header göndermek de geçiş sağlamaz."""
    with patch("backend.guards.api_key.settings") as s:
        s.api_key = None
        s.environment = "development"
        with pytest.raises(HTTPException) as exc_info:
            await _call_require_api_key("guessed-key")
    assert exc_info.value.status_code == 500


async def test_no_api_key_configured_production_raises_500():
    """api_key boş + production → 500 InternalServerError."""
    with patch("backend.guards.api_key.settings") as s:
        s.api_key = None
        s.environment = "production"
        with pytest.raises(HTTPException) as exc_info:
            await _call_require_api_key(None)
    assert exc_info.value.status_code == 500


# ── api_key tanımlı ───────────────────────────────────────────────

def _settings_with_key(key: str):
    s = MagicMock()
    mock_secret = MagicMock()
    mock_secret.get_secret_value.return_value = key
    s.api_key = mock_secret
    s.environment = "development"
    return s


async def test_correct_api_key_passes():
    with patch("backend.guards.api_key.settings", _settings_with_key("secret-key-123")):
        await _call_require_api_key("secret-key-123")


async def test_wrong_api_key_raises_401():
    with patch("backend.guards.api_key.settings", _settings_with_key("secret-key-123")):
        with pytest.raises(HTTPException) as exc_info:
            await _call_require_api_key("wrong-key")
    assert exc_info.value.status_code == 401


async def test_missing_api_key_header_raises_401():
    with patch("backend.guards.api_key.settings", _settings_with_key("secret-key-123")):
        with pytest.raises(HTTPException) as exc_info:
            await _call_require_api_key(None)
    assert exc_info.value.status_code == 401


async def test_empty_api_key_header_raises_401():
    with patch("backend.guards.api_key.settings", _settings_with_key("secret-key-123")):
        with pytest.raises(HTTPException) as exc_info:
            await _call_require_api_key("")
    assert exc_info.value.status_code == 401


# ── require_api_key_or_localhost (TG-SEND-AUTH-1) ──────────────────

def _request_from(host: str):
    req = MagicMock()
    req.scope = {}
    req.client.host = host
    return req


async def _call_require_api_key_or_localhost(host: str, x_api_key: str | None):
    from backend.guards.api_key import require_api_key_or_localhost
    return await require_api_key_or_localhost(_request_from(host), x_api_key=x_api_key)


async def test_localhost_request_bypasses_api_key():
    """127.0.0.1'den gelen istek — X-Api-Key olmadan da geçmeli."""
    with patch("backend.guards.api_key.settings", _settings_with_key("secret-key-123")):
        await _call_require_api_key_or_localhost("127.0.0.1", None)


async def test_ipv6_loopback_request_bypasses_api_key():
    """::1'den gelen istek — X-Api-Key olmadan da geçmeli."""
    with patch("backend.guards.api_key.settings", _settings_with_key("secret-key-123")):
        await _call_require_api_key_or_localhost("::1", None)


async def test_external_request_without_key_raises_401():
    """Harici IP + eksik X-Api-Key → 401 (require_api_key ile aynı davranış)."""
    with patch("backend.guards.api_key.settings", _settings_with_key("secret-key-123")):
        with pytest.raises(HTTPException) as exc_info:
            await _call_require_api_key_or_localhost("203.0.113.5", None)
    assert exc_info.value.status_code == 401


async def test_external_request_with_valid_key_passes():
    """Harici IP + doğru X-Api-Key → geçmeli (Bridge'in dış çağrıları için)."""
    with patch("backend.guards.api_key.settings", _settings_with_key("secret-key-123")):
        await _call_require_api_key_or_localhost("203.0.113.5", "secret-key-123")


async def test_external_request_with_no_api_key_configured_raises_500():
    """SEC-AUTH-5: api_key boşken harici istek loopback muafiyetine düşmez → 500."""
    with patch("backend.guards.api_key.settings") as s:
        s.api_key = None
        s.environment = "development"
        with pytest.raises(HTTPException) as exc_info:
            await _call_require_api_key_or_localhost("203.0.113.5", None)
    assert exc_info.value.status_code == 500
