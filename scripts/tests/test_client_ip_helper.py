"""SEC-CLIENT-IP-HELPER-1 — istemci IP'si tek güvenilir yardımcıdan çözülür.

`CF-Connecting-IP` yalnız ham TCP peer loopback iken (yerel cloudflared tüneli)
dikkate alınır; origin'e doğrudan gelen istemci başlığı sahtelese de anahtar
kendi ham peer IP'sidir. Çağıranların her biri aynı kuralı uygular.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.datastructures import Headers

DIRECT_PEER = "192.0.2.10"
FORGED = "203.0.113.7"


def _req(headers: dict | None = None, client_host: str | None = DIRECT_PEER,
         raw_peer: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        headers=Headers(headers or {}),
        client=SimpleNamespace(host=client_host) if client_host else None,
        scope={"raw_client": (raw_peer, 12345)} if raw_peer else {},
        url=SimpleNamespace(path="/x"),
        state=SimpleNamespace(),
    )


def _callers():
    from backend.routers import _remote_rate_limit_guard
    from backend.routers.remote import _auth as remote_auth
    from backend.routers.remote import _terminal
    from backend.routers.remote_cc import _auth as cc_auth
    from backend.routers.remote_cc import _rate_limit_guard as cc_rl
    from backend.routers import _client_ip as shared

    return {
        "shared": shared.client_ip,
        "remote._auth": remote_auth._client_ip,
        "remote._terminal": _terminal._client_ip,
        "remote_cc._auth": cc_auth._client_ip,
        "remote_cc._rate_limit_guard": cc_rl._client_ip,
        "_remote_rate_limit_guard": _remote_rate_limit_guard._client_ip,
    }


CALLER_NAMES = ["shared", "remote._auth", "remote._terminal", "remote_cc._auth",
                "remote_cc._rate_limit_guard", "_remote_rate_limit_guard"]


@pytest.mark.parametrize("name", CALLER_NAMES)
def test_direct_client_with_forged_header_is_keyed_by_own_peer(name):
    fn = _callers()[name]
    assert fn(_req({"cf-connecting-ip": FORGED}, client_host=DIRECT_PEER, raw_peer=DIRECT_PEER)) == DIRECT_PEER


@pytest.mark.parametrize("name", CALLER_NAMES)
def test_forged_header_ignored_without_raw_peer_when_client_not_loopback(name):
    fn = _callers()[name]
    assert fn(_req({"cf-connecting-ip": FORGED}, client_host=DIRECT_PEER)) == DIRECT_PEER


@pytest.mark.parametrize("name", CALLER_NAMES)
@pytest.mark.parametrize("loopback", ["127.0.0.1", "::1"])
def test_loopback_peer_trusts_cf_header(name, loopback):
    fn = _callers()[name]
    # ProxyHeadersMiddleware client'ı mutasyona uğratsa da karar ham peer'a dayanır.
    assert fn(_req({"cf-connecting-ip": FORGED}, client_host=FORGED, raw_peer=loopback)) == FORGED


@pytest.mark.parametrize("name", CALLER_NAMES)
def test_loopback_peer_without_header_falls_back_to_peer(name):
    fn = _callers()[name]
    assert fn(_req(raw_peer="127.0.0.1")) == "127.0.0.1"


@pytest.mark.parametrize("name", CALLER_NAMES)
def test_missing_client_returns_placeholder(name):
    fn = _callers()[name]
    assert fn(_req(client_host=None)) == "?"


def test_shared_helper_ws_variant_uses_same_rule():
    from backend.routers._client_ip import trusted_client_ip

    headers = Headers({"cf-connecting-ip": FORGED})
    assert trusted_client_ip(headers, DIRECT_PEER) == DIRECT_PEER
    assert trusted_client_ip(headers, "127.0.0.1") == FORGED
    assert trusted_client_ip(headers, None) == "?"


def test_edge_headers_trusted_only_for_loopback_raw_peer():
    from backend.routers._client_ip import edge_headers_trusted

    assert edge_headers_trusted(_req(raw_peer="127.0.0.1")) is True
    assert edge_headers_trusted(_req(raw_peer="::1")) is True
    assert edge_headers_trusted(_req(raw_peer=DIRECT_PEER)) is False
    assert edge_headers_trusted(_req(client_host=None)) is False


def test_mock_request_scope_is_ignored_gracefully():
    """Testlerdeki MagicMock istekte `scope` dict değildir — ham peer `client.host`'a düşer."""
    from backend.routers._client_ip import client_ip

    request = MagicMock()
    request.headers = {"cf-connecting-ip": FORGED}
    request.client = MagicMock(host=DIRECT_PEER)
    assert client_ip(request) == DIRECT_PEER


# ── Giriş ban anahtarı (`ip:hesap`) loopback/tünel yolunda değişmez ───────────

async def _login_ip_seen_by_guard(request) -> str:
    from backend.routers.remote import _auth as remote_auth

    guard = MagicMock()
    guard.login = AsyncMock(return_value=SimpleNamespace(success=False, session_token=None))
    payload = remote_auth._LoginRequest(username="owner", password="p", totp_code="000000")
    with patch.object(remote_auth, "get_remote_auth_guard", return_value=guard):
        resp = await remote_auth.login(payload, request)
    assert resp.status_code == 401
    return guard.login.call_args.args[3]


@pytest.mark.asyncio
async def test_login_ban_key_ip_is_cf_header_via_loopback_tunnel():
    req = _req({"cf-connecting-ip": FORGED, "user-agent": "ua"}, client_host=FORGED, raw_peer="127.0.0.1")
    assert await _login_ip_seen_by_guard(req) == FORGED


@pytest.mark.asyncio
async def test_login_ban_key_ip_ignores_forged_header_from_direct_peer():
    req = _req({"cf-connecting-ip": FORGED, "user-agent": "ua"}, client_host=DIRECT_PEER, raw_peer=DIRECT_PEER)
    assert await _login_ip_seen_by_guard(req) == DIRECT_PEER
