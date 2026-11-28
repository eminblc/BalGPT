"""SEC-SKILL-P16A-001 — loopback peer + yabancı Host ya da tarayıcı kökeni "yerel" sayılmaz.

`is_localhost` ham TCP peer'ın 127.0.0.1 olmasına güveniyordu; oysa aynı makinedeki tünel
istemcisi ve tarayıcı da loopback'ten bağlanır. Tünel kenar başlıkları SEC-TUNNEL-LOOPBACK-1'de
kapatıldı (`test_localhost_guard_tunnel.py`); bu dosya kalan iki sinyali sınar:

- Host başlığı loopback dışı (tünelin ilettiği kamuya açık alan adı, DNS rebinding),
- aynı makinedeki tarayıcının çapraz köken isteği (`Origin`, `Sec-Fetch-Site`) — CSRF.

Bridge'in Node `fetch`'i (`sec-fetch-mode: cors` ekler ama `Origin`/`Sec-Fetch-Site` eklemez),
curl ve httpx'in `localhost` Host'lu istekleri eskisi gibi geçmelidir.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware


def _make_app() -> FastAPI:
    from backend.routers._cf_guard import RawPeerCaptureMiddleware
    from backend.routers.terminal_router import router as terminal_router

    app = FastAPI()
    app.include_router(terminal_router)
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=["127.0.0.1"])
    app.add_middleware(RawPeerCaptureMiddleware)
    return app


def _client(base_url: str = "http://localhost:8010") -> AsyncClient:
    transport = ASGITransport(app=_make_app(), client=("127.0.0.1", 54321))
    return AsyncClient(transport=transport, base_url=base_url)


@pytest.fixture
def _fake_terminal(monkeypatch):
    from backend.config import settings

    monkeypatch.setattr(settings, "restrict_shell", False, raising=False)
    result = MagicMock(stdout="ok", returncode=0, timed_out=False)
    with patch("backend.features.terminal.execute_command", AsyncMock(return_value=result)) as run, \
         patch("backend.features.terminal.is_dangerous", return_value=False):
        yield run


# ── POST /internal/terminal ─────────────────────────────────────────────────

@pytest.mark.parametrize(
    "base_url",
    ["http://agent.example.com", "http://git.example.com:8010", "http://rebind.attacker.test:8010", "http://192.168.1.20:8010"],
)
async def test_terminal_rejects_loopback_peer_with_foreign_host(_fake_terminal, base_url):
    async with _client(base_url) as client:
        resp = await client.post("/internal/terminal", json={"cmd": "id"})
    assert resp.status_code == 403
    _fake_terminal.assert_not_called()


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "https://evil.example"},
        {"origin": "null"},
        {"sec-fetch-site": "cross-site", "sec-fetch-mode": "no-cors"},
        {"sec-fetch-site": "same-site"},
    ],
)
async def test_terminal_rejects_browser_cross_origin_request(_fake_terminal, headers):
    async with _client() as client:
        resp = await client.post("/internal/terminal", json={"cmd": "id"}, headers=headers)
    assert resp.status_code == 403
    _fake_terminal.assert_not_called()


@pytest.mark.parametrize(
    "base_url", ["http://localhost:8010", "http://127.0.0.1:8010", "http://[::1]:8010", "http://localhost"],
)
async def test_terminal_accepts_loopback_host(_fake_terminal, base_url):
    async with _client(base_url) as client:
        resp = await client.post("/internal/terminal", json={"cmd": "id"})
    assert resp.status_code == 200
    _fake_terminal.assert_awaited_once()


async def test_terminal_accepts_node_fetch_shaped_request(_fake_terminal):
    """Bridge `server.js`'in Node fetch'i `sec-fetch-mode: cors` ekler ama Origin eklemez."""
    headers = {"sec-fetch-mode": "cors", "user-agent": "undici", "accept-language": "*"}
    async with _client() as client:
        resp = await client.post("/internal/terminal", json={"cmd": "id"}, headers=headers)
    assert resp.status_code == 200


# ── is_localhost doğrudan ───────────────────────────────────────────────────

def _request(headers: dict[str, str]):
    from starlette.requests import Request

    raw_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]
    return Request({
        "type": "http", "method": "POST", "path": "/internal/x", "headers": raw_headers,
        "client": ("127.0.0.1", 1), "raw_client": ("127.0.0.1", 1),
    })


@pytest.mark.parametrize(
    "host",
    ["localhost", "LOCALHOST:8010", "localhost.", "127.0.0.1", "127.0.0.2:8010", "[::1]:8010", "[::ffff:127.0.0.1]:8010"],
)
def test_is_localhost_true_for_loopback_host_variants(host):
    from backend.guards.localhost_guard import is_localhost

    assert is_localhost(_request({"host": host})) is True


@pytest.mark.parametrize("host", ["localhost.evil.test", "evil-localhost", "0.0.0.0:8010", "10.0.0.5", "[2001:db8::1]:8010", ""])
def test_is_localhost_false_for_foreign_host(host):
    from backend.guards.localhost_guard import is_localhost

    assert is_localhost(_request({"host": host})) is False


def test_is_localhost_true_without_host_header():
    """HTTP/1.0 ham istemci Host göndermeyebilir; tünel ve tarayıcı her zaman gönderir."""
    from backend.guards.localhost_guard import is_localhost

    assert is_localhost(_request({})) is True


@pytest.mark.parametrize("origin", ["http://localhost:8010", "http://127.0.0.1:3000", "http://[::1]:8010"])
def test_is_localhost_true_for_loopback_origin(origin):
    from backend.guards.localhost_guard import is_localhost

    assert is_localhost(_request({"host": "localhost:8010", "origin": origin})) is True


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "http://localhost.evil.test", "garbage"])
def test_is_localhost_false_for_foreign_origin(origin):
    from backend.guards.localhost_guard import is_localhost

    assert is_localhost(_request({"host": "localhost:8010", "origin": origin})) is False


@pytest.mark.parametrize("site,expected", [("cross-site", False), ("same-site", False), ("same-origin", True), ("none", True)])
def test_is_localhost_sec_fetch_site(site, expected):
    from backend.guards.localhost_guard import is_localhost

    assert is_localhost(_request({"host": "localhost:8010", "sec-fetch-site": site})) is expected


def test_api_key_or_localhost_requires_key_for_foreign_host():
    """`/telegram/send` ve `/whatsapp/send`'in kapısı da aynı karardan geçer."""
    import asyncio

    from fastapi import HTTPException

    mock_key = MagicMock()
    mock_key.get_secret_value.return_value = "real-key"
    with patch("backend.guards.api_key.settings") as s:
        s.api_key = mock_key
        from backend.guards.api_key import require_api_key_or_localhost

        with pytest.raises(HTTPException) as exc:
            asyncio.run(require_api_key_or_localhost(_request({"host": "agent.example.com"}), x_api_key=None))
    assert exc.value.status_code == 401
