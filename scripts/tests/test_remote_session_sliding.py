"""Kayan oturum (sliding session) — RWEB-SESS-1.

İki katman test edilir:
  1. `RemoteSessionTokenManager.refresh/needs_refresh/cookie_set_headers` —
     kimlik (session_id) ve mutlak ömür çapası (issued_at) korunuyor mu.
  2. `RemoteSlidingSessionMiddleware` — hangi isteklerde cookie yeniden
     basılıyor, hangilerinde (no-op olması gerekenlerde) basılmıyor.
"""
from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

from backend.config import settings
from backend.guards.remote_auth_guard import (
    _ABSOLUTE_LIFETIME_SECONDS,
    _REFRESH_MIN_INTERVAL_SECONDS,
    RemoteSessionTokenManager,
)
from backend.routers.remote._sliding_session import RemoteSlidingSessionMiddleware


def _secret_patch():
    """Testler gerçek `.env` sırrına bağlı olmasın — sabit bir imzalama secret'ı."""
    return patch.object(settings, "remote_session_secret", SecretStr("test-secret-rweb-sess-1"))


# ── 1. Token yöneticisi ──────────────────────────────────────────────────────

def test_refresh_preserves_session_id_and_issued_at():
    mgr = RemoteSessionTokenManager()
    with _secret_patch():
        old_issue = time.time() - 3600  # 1 saat önce login olunmuş
        token = mgr._encode("sid-1", old_issue, time.time() - 600)

        refreshed = mgr.refresh(token)
        assert refreshed is not None
        session_id, issued_at, last_activity = mgr.verify(refreshed)

    assert session_id == "sid-1", "istek başına rotate() yapılmamalı (terminal TOTP bayrağı bu id'ye bağlı)"
    assert issued_at == pytest.approx(old_issue), "mutlak ömür çapası kaymamalı"
    assert last_activity > issued_at
    assert time.time() - last_activity < 5


def test_refresh_does_not_extend_absolute_lifetime():
    """8 saatlik tavana ulaşmış oturum refresh ile diriltilemez."""
    mgr = RemoteSessionTokenManager()
    with _secret_patch():
        expired = mgr._encode("sid-2", time.time() - _ABSOLUTE_LIFETIME_SECONDS - 10, time.time())
        assert mgr.refresh(expired) is None


def test_refresh_rejects_idle_expired_and_tampered_tokens():
    mgr = RemoteSessionTokenManager()
    with _secret_patch():
        idle = mgr._encode("sid-3", time.time() - 60, time.time() - 10 * 3600)
        assert mgr.refresh(idle) is None
        assert mgr.refresh("garbage.deadbeef") is None


def test_needs_refresh_threshold():
    mgr = RemoteSessionTokenManager()
    assert not mgr.needs_refresh(time.time())
    assert mgr.needs_refresh(time.time() - _REFRESH_MIN_INTERVAL_SECONDS - 1)


def test_cookie_set_headers_matches_set_cookie_attributes():
    mgr = RemoteSessionTokenManager()
    headers = mgr.cookie_set_headers("token-value")
    assert len(headers) == 1
    key, value = headers[0]
    assert key.lower() == b"set-cookie"
    decoded = value.decode("latin-1")
    assert decoded.startswith("remote_session=token-value")
    assert "HttpOnly" in decoded and "Secure" in decoded and "SameSite=strict" in decoded


# ── 2. Middleware ────────────────────────────────────────────────────────────

def _scope(path: str, cookie: str | None = None, scope_type: str = "http"):
    headers = [(b"host", b"agent.example.com")]
    if cookie is not None:
        headers.append((b"cookie", f"foo=bar; remote_session={cookie}".encode()))
    return {"type": scope_type, "path": path, "headers": headers}


class _FakeApp:
    """Sabit bir yanıt üreten ASGI uygulaması; opsiyonel olarak kendi cookie'sini basar."""

    def __init__(self, own_cookie: bytes | None = None) -> None:
        self.own_cookie = own_cookie
        self.called = False

    async def __call__(self, scope, receive, send) -> None:
        self.called = True
        headers = [(b"content-type", b"application/json")]
        if self.own_cookie:
            headers.append((b"set-cookie", self.own_cookie))
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"{}"})


async def _run(app, scope) -> list:
    """Middleware'i çalıştırır ve yanıt başlangıcındaki header listesini döner."""
    sent = []

    async def send(message):
        sent.append(message)

    await RemoteSlidingSessionMiddleware(app)(scope, None, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["headers"]


def _session_cookies(headers) -> list[str]:
    return [
        v.decode("latin-1") for k, v in headers
        if k.lower() == b"set-cookie" and b"remote_session=" in v
    ]


@pytest.mark.asyncio
async def test_valid_stale_cookie_is_refreshed():
    mgr = RemoteSessionTokenManager()
    guard = MagicMock(sessions=mgr)
    with _secret_patch():
        token = mgr._encode("sid-live", time.time() - 3600, time.time() - 300)
        app = _FakeApp()
        with patch("backend.guards.get_remote_auth_guard", return_value=guard):
            headers = await _run(app, _scope("/remote/api/terminals", token))

        cookies = _session_cookies(headers)
        assert len(cookies) == 1
        new_token = cookies[0].split("remote_session=", 1)[1].split(";", 1)[0]
        session_id, _issued_at, last_activity = mgr.verify(new_token)

    assert app.called
    assert session_id == "sid-live"
    assert time.time() - last_activity < 5


@pytest.mark.asyncio
async def test_recently_refreshed_cookie_is_left_alone():
    """Sayfa yüklenirken giden onlarca asset isteği her seferinde Set-Cookie basmamalı."""
    mgr = RemoteSessionTokenManager()
    guard = MagicMock(sessions=mgr)
    with _secret_patch():
        token = mgr._encode("sid-live", time.time() - 3600, time.time())
        app = _FakeApp()
        with patch("backend.guards.get_remote_auth_guard", return_value=guard):
            headers = await _run(app, _scope("/remote/app/js/main.js", token))

    assert app.called
    assert _session_cookies(headers) == []


@pytest.mark.asyncio
async def test_expired_and_missing_cookies_are_not_refreshed():
    mgr = RemoteSessionTokenManager()
    guard = MagicMock(sessions=mgr)
    with _secret_patch():
        expired = mgr._encode("sid-old", time.time() - 10 * 3600, time.time() - 10 * 3600)
        with patch("backend.guards.get_remote_auth_guard", return_value=guard):
            expired_headers = await _run(_FakeApp(), _scope("/remote/app", expired))
            anon_headers = await _run(_FakeApp(), _scope("/remote/login"))

    assert _session_cookies(expired_headers) == []
    assert _session_cookies(anon_headers) == []


@pytest.mark.asyncio
async def test_response_that_sets_its_own_cookie_wins():
    """Logout/login yanıtları kendi cookie'sini basar — middleware üstüne yazmamalı."""
    mgr = RemoteSessionTokenManager()
    guard = MagicMock(sessions=mgr)
    own = b'remote_session=""; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=strict'
    with _secret_patch():
        token = mgr._encode("sid-live", time.time() - 3600, time.time() - 300)
        with patch("backend.guards.get_remote_auth_guard", return_value=guard):
            headers = await _run(_FakeApp(own_cookie=own), _scope("/remote/logout", token))

    assert _session_cookies(headers) == [own.decode("latin-1")]


@pytest.mark.asyncio
async def test_remote_cc_and_websocket_scopes_are_no_op():
    """`/remote-cc/*` ayrı bir API yüzeyi; WS handshake'inde cookie yenilenmez."""
    mgr = RemoteSessionTokenManager()
    guard = MagicMock(sessions=mgr)
    with _secret_patch():
        token = mgr._encode("sid-live", time.time() - 3600, time.time() - 300)
        with patch("backend.guards.get_remote_auth_guard", return_value=guard):
            cc_headers = await _run(_FakeApp(), _scope("/remote-cc/tools/health", token))

    assert _session_cookies(cc_headers) == []

    # WS scope: middleware alt uygulamayı çağırır ama hiçbir şeye dokunmaz.
    ws_app = _FakeApp()
    ws_headers = await _run(ws_app, _scope("/remote/terminal/ws/abc", token, scope_type="websocket"))
    assert ws_app.called
    assert _session_cookies(ws_headers) == []
