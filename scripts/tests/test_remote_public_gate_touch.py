"""SEC-SKILL-P16A-013 — public-gate idle sayacı yalnızca kimlik doğrulanmış istekle beslenir.

Regresyon: `public_gate_guard` router seviyesinde (cf_guard / oturum doğrulamasından
ÖNCE) çalıştığı için eskiden kimliksiz, 403/401 alan istekler de idle sayacını
sıfırlıyor ve kill-switch'in boşta kapanmasını süresiz engelleyebiliyordu.
"""
from __future__ import annotations

import time

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from backend.guards import runtime_state
from backend.routers import _public_gate_guard as gate_mod
from backend.routers.remote import _shared, _terminal


@pytest.fixture(autouse=True)
def _reset_gate():
    runtime_state.set_public_gate_open(False)
    yield
    runtime_state.set_public_gate_open(False)


def _open_gate_idle(seconds: float) -> None:
    runtime_state.set_public_gate_open(True)
    runtime_state.public_gate_state._last_activity = time.time() - seconds


@pytest.mark.asyncio
async def test_public_gate_guard_does_not_touch_activity():
    _open_gate_idle(500)
    remaining = await gate_mod.public_gate_guard()
    assert runtime_state.get_public_gate_idle_seconds() >= 500
    assert remaining <= runtime_state.PUBLIC_GATE_IDLE_TIMEOUT_SECONDS - 500 + 1


@pytest.mark.asyncio
async def test_public_gate_guard_503_when_closed():
    with pytest.raises(HTTPException) as exc:
        await gate_mod.public_gate_guard()
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_public_gate_touch_resets_idle():
    _open_gate_idle(500)
    await gate_mod.public_gate_touch()
    assert runtime_state.get_public_gate_idle_seconds() < 5


def test_api_guards_touch_after_session_check():
    names = [d.dependency.__name__ for d in _shared._API_GUARDS]
    assert names.index("public_gate_touch") > names.index("_require_remote_session")
    assert names.index("public_gate_touch") > names.index("cf_guard")


def test_terminal_rest_routes_use_session_then_touch():
    for route in _terminal.router.routes:
        if isinstance(route, APIRoute) and route.path.startswith("/remote/api/terminals"):
            names = [d.call.__name__ for d in route.dependant.dependencies]
            assert "public_gate_touch" in names, route.path
            assert names.index("public_gate_touch") > names.index("_require_remote_session"), route.path


@pytest.mark.asyncio
async def test_unauthenticated_request_does_not_reset_idle():
    """Oturumsuz /remote/api/* isteği: 401 alır, idle sayacı değişmez."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.routers.remote import _plans

    app = FastAPI()
    app.include_router(_plans.router, dependencies=[__import__("fastapi").Depends(gate_mod.public_gate_guard)])
    _open_gate_idle(500)
    # cf_guard / rate limit dış bağımlılık — testte devre dışı bırakılır, oturum guard'ı gerçek.
    from backend.routers._cf_guard import cf_guard
    from backend.routers._remote_origin_guard import remote_origin_guard
    from backend.routers._remote_rate_limit_guard import remote_rate_limit_guard

    for dep in (cf_guard, remote_origin_guard, remote_rate_limit_guard):
        app.dependency_overrides[dep] = lambda: None
    resp = TestClient(app).get("/remote/api/plans")
    assert resp.status_code == 401
    assert runtime_state.get_public_gate_idle_seconds() >= 500
