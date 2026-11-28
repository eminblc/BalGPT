"""SEC-SKILL-P16A-002 — Host-mount'lar Host kısıtsız path router'larından önce kaydedilir.

Starlette ilk tam eşleşen rotayı seçer; path router'ı her Host'ta eşleştiği için
Host-mount sonra eklenirse ajan rotaları (`/internal/*`, `/agent/*` …) kamuya açık
site ve git alan adlarında da çözülüyordu. Burada `register_routers` sahte
manifest'lerle gerçek bir FastAPI app'e uygulanır ve Host'a göre yönlendirme
uçtan uca doğrulanır.
"""
from __future__ import annotations

import sys
import types

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from backend.features import _registry

_PUBLIC_HOST = "example-host.test"
_GIT_HOST = "git.test"
_AGENT_HOST = "agent.test"


def _agent_router() -> APIRouter:
    router = APIRouter()

    @router.get("/internal/schedules")
    async def schedules():
        return {"source": "agent"}

    return router


def _host_app(label: str) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/")
    async def index():
        return {"source": label}

    return app


@pytest.fixture
def client(monkeypatch):
    modules = {
        "_p16a_agent": _agent_router(),
        "_p16a_public": _host_app("public"),
        "_p16a_git": _host_app("git"),
    }
    for name, obj in modules.items():
        mod = types.ModuleType(name)
        mod.router = obj
        monkeypatch.setitem(sys.modules, name, mod)

    # Registry sırası kasıtlı olarak eski (zafiyetli) düzende: path router önce.
    registry = [
        {"name": "lifecycle_only", "enabled": lambda: True},
        {"name": "agent", "enabled": lambda: True, "router_module": "_p16a_agent"},
        {"name": "disabled_host", "enabled": lambda: False,
         "router_module": "_p16a_git", "host": "disabled.test"},
        {"name": "git", "enabled": lambda: True, "router_module": "_p16a_git", "host": _GIT_HOST},
        {"name": "public", "enabled": lambda: True, "router_module": "_p16a_public",
         "host": _PUBLIC_HOST},
    ]
    monkeypatch.setattr(_registry, "FEATURE_REGISTRY", registry)

    app = FastAPI()
    _registry.register_routers(app)
    return TestClient(app)


@pytest.mark.parametrize("host", [_PUBLIC_HOST, _GIT_HOST])
def test_agent_route_not_reachable_on_host_mounted_domain(client, host):
    resp = client.get("/internal/schedules", headers={"Host": host})
    assert resp.status_code == 404


@pytest.mark.parametrize("host", [_AGENT_HOST, "localhost:8010", "127.0.0.1"])
def test_agent_route_unchanged_on_other_hosts(client, host):
    resp = client.get("/internal/schedules", headers={"Host": host})
    assert resp.status_code == 200
    assert resp.json() == {"source": "agent"}


@pytest.mark.parametrize("host,label", [(_PUBLIC_HOST, "public"), (_GIT_HOST, "git")])
def test_host_mount_serves_own_routes(client, host, label):
    resp = client.get("/", headers={"Host": host})
    assert resp.json() == {"source": label}


def test_disabled_host_mount_not_registered(client):
    resp = client.get("/internal/schedules", headers={"Host": "disabled.test"})
    assert resp.json() == {"source": "agent"}


def test_mount_order_puts_hosts_first_and_keeps_relative_order():
    registry = [
        {"name": "a", "router_module": "m"},
        {"name": "h1", "router_module": "m", "host": "x"},
        {"name": "life"},
        {"name": "b", "router_module": "m"},
        {"name": "h2", "router_module": "m", "host": "y"},
    ]
    assert [m["name"] for m in _registry._mount_order(registry)] == ["h1", "h2", "a", "b"]


