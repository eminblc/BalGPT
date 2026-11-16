"""SEC-TUNNEL-LOOPBACK-1 — tünelden / vekil sunucudan gelen istek "yerel" sayılmaz.

cloudflared arka uçla aynı makinede koştuğu için tünelden gelen HER isteğin ham TCP
peer'ı 127.0.0.1'dir; yalnız peer'a bakan `is_localhost` bu yüzden internetten gelen
`/internal/*` isteklerini yerel sayıyordu. Cloudflare kenarı her isteğe `cf-ray`,
`cf-connecting-ip` (ve çoğunlukla `cf-ipcountry`, `cf-visitor`) ekler; yerel çağrılar
(Bridge, CLI, rcc'nin sunucu içi çağrıları) eklemez. Testler üretimdeki ara katman
sırasını (`RawPeerCaptureMiddleware` + `ProxyHeadersMiddleware`) kurar ve isteği
ASGI üzerinden loopback peer'la gönderir. Aynı makinedeki ngrok ajanı (Telegram webhook
tüneli) da aynı durumdadır; o cf-* değil `X-Forwarded-For/Host/Proto` ekler.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

_TUNNEL_HEADER_SETS = [
    {"cf-ray": "8f00000000000000-IST"},
    {"cf-connecting-ip": "203.0.113.7"},
    {"cf-ipcountry": "TR"},
    {"cf-visitor": '{"scheme":"https"}'},
    {
        "cf-ray": "8f00000000000000-IST",
        "cf-connecting-ip": "203.0.113.7",
        "cf-ipcountry": "TR",
        "cf-visitor": '{"scheme":"https"}',
        "x-forwarded-for": "127.0.0.1",
    },
    # ngrok ajanı (Telegram webhook tüneli) cf-* eklemez, yalnız X-Forwarded-* ekler.
    {"x-forwarded-for": "203.0.113.7", "x-forwarded-host": "example.ngrok-free.dev", "x-forwarded-proto": "https"},
    {"x-forwarded-for": "127.0.0.1"},
    {"x-forwarded-host": "example.ngrok-free.dev"},
    {"forwarded": "for=203.0.113.7;proto=https"},
    {"x-real-ip": "203.0.113.7"},
]


def _make_app() -> FastAPI:
    from backend.routers._cf_guard import RawPeerCaptureMiddleware
    from backend.routers.internal_router import router as internal_router
    from backend.routers.terminal_router import router as terminal_router

    app = FastAPI()
    app.include_router(internal_router)
    app.include_router(terminal_router)
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=["127.0.0.1"])
    app.add_middleware(RawPeerCaptureMiddleware)
    return app


def _client(app: FastAPI) -> AsyncClient:
    transport = ASGITransport(app=app, client=("127.0.0.1", 54321))
    return AsyncClient(transport=transport, base_url="http://127.0.0.1:8010")


@pytest.fixture
def _shell_open(monkeypatch):
    from backend.config import settings

    monkeypatch.setattr(settings, "restrict_shell", False, raising=False)


@pytest.fixture
def _fake_terminal():
    result = MagicMock(stdout="ok", returncode=0, timed_out=False)
    with patch("backend.features.terminal.execute_command", AsyncMock(return_value=result)) as run, \
         patch("backend.features.terminal.is_dangerous", return_value=False):
        yield run


@pytest.fixture
def _fake_backlog_status():
    with patch(
        "backend.routers.internal_router._read_backlog_project_status",
        AsyncMock(return_value={"project_id": "p1", "status": "idle"}),
    ) as read:
        yield read


# ── /internal/terminal ──────────────────────────────────────────────────────

@pytest.mark.parametrize("headers", _TUNNEL_HEADER_SETS)
async def test_terminal_rejects_loopback_request_with_tunnel_headers(_shell_open, _fake_terminal, headers):
    async with _client(_make_app()) as client:
        resp = await client.post("/internal/terminal", json={"cmd": "id"}, headers=headers)
    assert resp.status_code == 403
    _fake_terminal.assert_not_called()


async def test_terminal_accepts_plain_loopback_request(_shell_open, _fake_terminal):
    async with _client(_make_app()) as client:
        resp = await client.post("/internal/terminal", json={"cmd": "id"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    _fake_terminal.assert_awaited_once()


# ── /internal/backlog/status ────────────────────────────────────────────────

@pytest.mark.parametrize("headers", _TUNNEL_HEADER_SETS)
async def test_backlog_status_rejects_loopback_request_with_tunnel_headers(_fake_backlog_status, headers):
    async with _client(_make_app()) as client:
        resp = await client.get("/internal/backlog/status", params={"project_id": "p1"}, headers=headers)
    assert resp.status_code == 403
    _fake_backlog_status.assert_not_called()


async def test_backlog_status_rejects_percent_encoded_path_with_tunnel_headers(_fake_backlog_status):
    """`/%69nternal/...` arka uçta `/internal/...`'a çözülür; karar yoldan değil kaynaktan verilir."""
    async with _client(_make_app()) as client:
        resp = await client.get("/%69nternal/backlog/status?project_id=p1", headers={"cf-ray": "x"})
    assert resp.status_code == 403
    _fake_backlog_status.assert_not_called()


async def test_backlog_status_accepts_plain_loopback_request(_fake_backlog_status):
    async with _client(_make_app()) as client:
        resp = await client.get("/internal/backlog/status", params={"project_id": "p1"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "idle"


# ── is_localhost doğrudan ───────────────────────────────────────────────────

def _request(peer: str, headers: dict[str, str] | None = None):
    from starlette.requests import Request

    raw_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/internal/x",
        "headers": raw_headers,
        "client": (peer, 1),
        "raw_client": (peer, 1),
    }
    return Request(scope)


@pytest.mark.parametrize(
    "header",
    ["CF-Ray", "Cf-Connecting-Ip", "CF-IPCountry", "CF-Visitor", "X-Forwarded-For", "X-Forwarded-Host", "Forwarded", "X-Real-IP"],
)
def test_is_localhost_false_for_any_tunnel_header_case_insensitive(header):
    from backend.guards.localhost_guard import is_localhost

    assert is_localhost(_request("127.0.0.1", {header: "x"})) is False


def test_is_localhost_false_for_empty_tunnel_header_value():
    from backend.guards.localhost_guard import is_localhost

    assert is_localhost(_request("127.0.0.1", {"cf-ray": ""})) is False


def test_is_localhost_true_for_plain_loopback_with_ordinary_headers():
    from backend.guards.localhost_guard import is_localhost

    assert is_localhost(_request("127.0.0.1", {"content-type": "application/json", "user-agent": "node"})) is True


def test_api_key_or_localhost_requires_key_for_tunnel_request():
    """`/telegram/send` ve `/whatsapp/send`'in kapısı da aynı karardan geçer."""
    import asyncio

    from fastapi import HTTPException

    from backend.config import settings
    from backend.guards.api_key import require_api_key_or_localhost

    with patch.object(settings, "api_key", None):
        with pytest.raises(HTTPException):
            asyncio.run(require_api_key_or_localhost(_request("127.0.0.1", {"cf-ray": "x"}), x_api_key=None))
