"""`/remote/*` Origin izin listesi — SEC-SKILL-P16A-016.

Kardeş alt alan adından (aynı site) gelen çapraz-köken WS el sıkışması ve gövdesiz POST,
çerez gönderilse bile reddedilmeli; ajan alan adının kendi Origin'i geçmeli.
"""
from __future__ import annotations

import pytest
from fastapi import Depends, FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.config import settings
from backend.routers._remote_origin_guard import (
    RemoteOriginPolicy, remote_origin_guard, remote_origin_guard_ws,
)
from backend.routers.remote import _chat, _notifications, _shared, _terminal, _voice

_AGENT = "agent.example.com"
_AGENT_ORIGIN = f"https://{_AGENT}"


@pytest.fixture(autouse=True)
def _agent_host(monkeypatch):
    monkeypatch.setattr(settings, "remote_public_hostname", _AGENT)
    monkeypatch.setattr(settings, "remote_bypass_check", False)


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()

    @app.post("/remote/api/probe", dependencies=[Depends(remote_origin_guard)])
    async def _post() -> dict:
        return {"ok": True}

    @app.get("/remote/api/probe", dependencies=[Depends(remote_origin_guard)])
    async def _get() -> dict:
        return {"ok": True}

    @app.websocket("/remote/ws", dependencies=[Depends(remote_origin_guard_ws)])
    async def _ws(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("hello")
        await websocket.close()

    return TestClient(app, base_url=_AGENT_ORIGIN)


@pytest.mark.parametrize("origin", [
    "https://evil.example.com",          # kardeş alt alan adı — SameSite=Strict dışlamaz
    "https://example.com",
    f"http://{_AGENT}",                  # şema düşürme
    f"https://{_AGENT}.evil.com",
    "null",
])
def test_ws_foreign_origin_closed_4403(client, origin):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/remote/ws", headers={"origin": origin}):
            pass
    assert exc.value.code == 4403


def test_ws_agent_origin_passes(client):
    with client.websocket_connect("/remote/ws", headers={"origin": _AGENT_ORIGIN}) as ws:
        assert ws.receive_text() == "hello"


def test_post_foreign_origin_is_403(client):
    resp = client.post("/remote/api/probe", headers={"origin": "https://evil.example.com"})
    assert resp.status_code == 403


def test_post_agent_origin_passes(client):
    assert client.post("/remote/api/probe", headers={"origin": _AGENT_ORIGIN}).status_code == 200


def test_get_is_exempt(client):
    resp = client.get("/remote/api/probe", headers={"origin": "https://evil.example.com"})
    assert resp.status_code == 200


def test_post_without_origin_but_same_site_fetch_is_403(client):
    assert client.post("/remote/api/probe", headers={"sec-fetch-site": "same-site"}).status_code == 403


def test_post_without_browser_headers_passes(client):
    assert client.post("/remote/api/probe").status_code == 200


def test_unconfigured_hostname_falls_back_to_same_origin_host(monkeypatch):
    monkeypatch.setattr(settings, "remote_public_hostname", "")
    policy = RemoteOriginPolicy()
    assert policy.is_allowed({"origin": "https://h.example.com", "host": "h.example.com"})
    assert not policy.is_allowed({"origin": "https://evil.example.com", "host": "h.example.com"})
    assert not policy.is_allowed({"origin": "https://h.example.com"})


def test_bypass_mode_allows_http_same_origin(monkeypatch):
    monkeypatch.setattr(settings, "remote_bypass_check", True)
    assert RemoteOriginPolicy().is_allowed({"origin": "http://localhost:8010", "host": "localhost:8010"})


def _dep_names(route) -> set[str]:
    return {getattr(d.call, "__name__", "") for d in route.dependant.dependencies}


def test_http_guards_include_origin_guard():
    assert any(d.dependency is remote_origin_guard for d in _shared._HTTP_GUARDS)
    assert any(d.dependency is remote_origin_guard for d in _shared._API_GUARDS)


def test_every_remote_websocket_route_enforces_origin_guard():
    missing, seen = [], 0
    for mod in (_chat, _notifications, _terminal, _voice):
        for route in mod.router.routes:
            if route.__class__.__name__ == "APIWebSocketRoute":
                seen += 1
                if "remote_origin_guard_ws" not in _dep_names(route):
                    missing.append((mod.__name__, route.path))
    assert seen >= 4
    assert not missing, f"Origin guard'ı eksik WS route'lar: {missing}"
