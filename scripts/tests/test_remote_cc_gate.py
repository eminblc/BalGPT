"""RCC-2 — `/remote-cc/*` router paketi + gate + `/cc-on|off|status` testleri.

Kapsam: runtime_state bayrağı + idle tracking, remote_cc_gate_guard (503
davranışı + activity touch), RemoteCcGateService durum makinesi + idle-watcher
tek-seferlik kontrolü (`_check_idle_once`), komut perm seviyeleri,
remote_cc_jwt_guard (Bearer doğrulama), router seviyesi guard zinciri sırası
(cf_guard → remote_cc_gate_guard) ve `POST /auth/token` client_credentials akışı.
"""
from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers

from backend.guards import runtime_state
from backend.guards.permission import Perm


@pytest.fixture(autouse=True)
def _reset_remote_cc_gate():
    runtime_state.set_remote_cc_gate_open(False)
    yield
    runtime_state.set_remote_cc_gate_open(False)


# ── runtime_state ─────────────────────────────────────────────────

def test_remote_cc_gate_default_closed():
    assert runtime_state.is_remote_cc_gate_open() is False
    assert runtime_state.get_remote_cc_gate_idle_seconds() == 0.0


def test_remote_cc_gate_toggle():
    runtime_state.set_remote_cc_gate_open(True)
    assert runtime_state.is_remote_cc_gate_open() is True
    runtime_state.set_remote_cc_gate_open(False)
    assert runtime_state.is_remote_cc_gate_open() is False


def test_remote_cc_gate_touch_resets_idle_seconds():
    runtime_state.set_remote_cc_gate_open(True)
    runtime_state._remote_cc_gate_last_activity = time.time() - 500
    assert runtime_state.get_remote_cc_gate_idle_seconds() >= 500
    runtime_state.touch_remote_cc_gate_activity()
    assert runtime_state.get_remote_cc_gate_idle_seconds() < 1.0


def test_remote_cc_gate_touch_noop_when_closed():
    runtime_state.touch_remote_cc_gate_activity()  # raise etmemeli
    assert runtime_state.get_remote_cc_gate_idle_seconds() == 0.0


# ── remote_cc_gate_guard — 503 davranışı + activity touch ─────────

@pytest.mark.asyncio
async def test_gate_guard_raises_503_when_closed():
    from backend.routers.remote_cc._gate_guard import remote_cc_gate_guard

    with pytest.raises(HTTPException) as exc_info:
        await remote_cc_gate_guard()
    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_gate_guard_passes_and_touches_activity_when_open():
    from backend.routers.remote_cc._gate_guard import remote_cc_gate_guard

    runtime_state.set_remote_cc_gate_open(True)
    runtime_state._remote_cc_gate_last_activity = time.time() - 500
    await remote_cc_gate_guard()  # raise etmemeli
    assert runtime_state.get_remote_cc_gate_idle_seconds() < 1.0


# ── RemoteCcGateService — durum makinesi ───────────────────────────

@pytest.mark.asyncio
async def test_service_open_sets_gate():
    from backend.features.remote_cc.service import RemoteCcGateService

    service = RemoteCcGateService()
    result = service.open()

    assert result["open"] is True
    assert runtime_state.is_remote_cc_gate_open() is True


@pytest.mark.asyncio
async def test_service_close_clears_gate():
    from backend.features.remote_cc.service import RemoteCcGateService

    service = RemoteCcGateService()
    service.open()
    service.close()

    assert runtime_state.is_remote_cc_gate_open() is False
    assert service.status()["open"] is False


@pytest.mark.asyncio
async def test_service_status_reflects_current_state():
    from backend.features.remote_cc.service import RemoteCcGateService

    service = RemoteCcGateService()
    assert service.status()["open"] is False
    service.open()
    assert service.status()["open"] is True


# ── RemoteCcGateService — idle-watcher tek-seferlik kontrol ────────

@pytest.mark.asyncio
async def test_check_idle_once_noop_when_gate_closed():
    from backend.features.remote_cc import service as service_mod

    service = service_mod.RemoteCcGateService()
    fake_settings = SimpleNamespace(remote_cc_gate_idle_minutes=60)
    with patch("backend.config.settings", fake_settings):
        await service._check_idle_once()
    assert runtime_state.is_remote_cc_gate_open() is False


@pytest.mark.asyncio
async def test_check_idle_once_noop_when_idle_timeout_disabled():
    from backend.features.remote_cc import service as service_mod

    service = service_mod.RemoteCcGateService()
    service.open()
    runtime_state._remote_cc_gate_last_activity = time.time() - 999999
    fake_settings = SimpleNamespace(remote_cc_gate_idle_minutes=0)
    with patch("backend.config.settings", fake_settings):
        await service._check_idle_once()
    assert runtime_state.is_remote_cc_gate_open() is True


@pytest.mark.asyncio
async def test_check_idle_once_stays_open_under_threshold():
    from backend.features.remote_cc import service as service_mod

    service = service_mod.RemoteCcGateService()
    service.open()
    runtime_state._remote_cc_gate_last_activity = time.time() - 10
    fake_settings = SimpleNamespace(remote_cc_gate_idle_minutes=60)
    with patch("backend.config.settings", fake_settings):
        await service._check_idle_once()
    assert runtime_state.is_remote_cc_gate_open() is True


@pytest.mark.asyncio
async def test_check_idle_once_closes_and_notifies_over_threshold():
    from backend.features.remote_cc import service as service_mod

    service = service_mod.RemoteCcGateService()
    service.open()
    runtime_state._remote_cc_gate_last_activity = time.time() - 4000  # > 60 dk
    fake_settings = SimpleNamespace(remote_cc_gate_idle_minutes=60, owner_id="owner123", default_language="tr")

    fake_messenger = MagicMock()
    fake_messenger.send_text = AsyncMock()
    with patch("backend.config.settings", fake_settings), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", return_value=fake_messenger):
        await service._check_idle_once()

    assert runtime_state.is_remote_cc_gate_open() is False
    fake_messenger.send_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_idle_watcher_start_stop_lifecycle():
    from backend.features.remote_cc.service import RemoteCcGateService

    service = RemoteCcGateService()
    await service.start_idle_watcher()
    assert service._idle_task is not None
    assert not service._idle_task.done()

    await service.stop_idle_watcher()
    assert service._idle_task.done()


# ── Komut perm seviyeleri ──────────────────────────────────────────

def test_cc_on_is_owner_totp():
    from backend.guards.commands.remote_cc_gate_cmd import RemoteCcGateOnCommand
    assert RemoteCcGateOnCommand.perm == Perm.OWNER_TOTP


def test_cc_off_is_owner_confirm():
    """Kill-switch — TOTP'suz (PUBGATE-CONFIRM-1 ile aynı fail-safe gerekçe)."""
    from backend.guards.commands.remote_cc_gate_cmd import RemoteCcGateOffCommand
    assert RemoteCcGateOffCommand.perm == Perm.OWNER_CONFIRM


def test_cc_status_is_owner():
    from backend.guards.commands.remote_cc_gate_cmd import RemoteCcGateStatusCommand
    assert RemoteCcGateStatusCommand.perm == Perm.OWNER


# ── remote_cc_jwt_guard — Bearer doğrulama ─────────────────────────

def _fake_request(auth_header: str | None) -> SimpleNamespace:
    headers = Headers({"authorization": auth_header} if auth_header is not None else {})
    return SimpleNamespace(headers=headers)


@pytest.mark.asyncio
async def test_jwt_guard_missing_header_401():
    from backend.routers.remote_cc._jwt_guard import remote_cc_jwt_guard

    with pytest.raises(HTTPException) as exc_info:
        await remote_cc_jwt_guard(_fake_request(None))
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_jwt_guard_wrong_scheme_401():
    from backend.routers.remote_cc._jwt_guard import remote_cc_jwt_guard

    with pytest.raises(HTTPException) as exc_info:
        await remote_cc_jwt_guard(_fake_request("Basic abc123"))
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_jwt_guard_invalid_token_401():
    from backend.routers.remote_cc._jwt_guard import remote_cc_jwt_guard

    with pytest.raises(HTTPException) as exc_info:
        await remote_cc_jwt_guard(_fake_request("Bearer not-a-real-jwt"))
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_jwt_guard_valid_token_returns_claims():
    from backend.guards import remote_cc_auth
    from backend.routers.remote_cc import _jwt_guard

    fake_settings = SimpleNamespace(
        remote_cc_jwt_secret=MagicMock(get_secret_value=lambda: "test-secret-0123456789"),
        remote_cc_token_ttl_minutes=30,
        remote_cc_allowed_scopes_set={"chat"},
    )
    with patch.object(remote_cc_auth, "settings", fake_settings):
        token = remote_cc_auth.RemoteCcTokenService().issue("dev-machine", ["chat"])
        claims = await _jwt_guard.remote_cc_jwt_guard(_fake_request(f"Bearer {token}"))

    assert claims.sub == "dev-machine"
    assert claims.scope == ("chat",)


# ── Router seviyesi guard zinciri sırası ───────────────────────────

def test_router_dependency_chain_is_cf_guard_then_gate_guard():
    from backend.routers import remote_cc as remote_cc_router_pkg
    from backend.routers._cf_guard import cf_guard
    from backend.routers.remote_cc._gate_guard import remote_cc_gate_guard

    deps = [d.dependency for d in remote_cc_router_pkg.router.dependencies]
    assert deps == [cf_guard, remote_cc_gate_guard]


def test_router_mounts_and_generates_openapi_schema():
    """`features/_registry.py`'nin `app.include_router(router, prefix="/remote-cc")`
    çağrısıyla aynı senaryo — mount + şema üretimi hatasız tamamlanmalı."""
    from fastapi import FastAPI

    from backend.routers import remote_cc as remote_cc_router_pkg

    app = FastAPI()
    app.include_router(remote_cc_router_pkg.router, prefix="/remote-cc")

    schema = app.openapi()

    assert list(schema["paths"].keys()) == [
        "/remote-cc/auth/token",
        "/remote-cc/jobs/{job_id}",
        "/remote-cc/jobs",
        "/remote-cc/chat",
    ]


# ── POST /auth/token — client_credentials akışı ────────────────────

def _mock_auth_settings(**overrides) -> SimpleNamespace:
    base = dict(
        remote_cc_client_id="dev-machine",
        remote_cc_client_secret=MagicMock(get_secret_value=lambda: "s3cr3t"),
        remote_cc_jwt_secret=MagicMock(get_secret_value=lambda: "test-secret-0123456789"),
        remote_cc_token_ttl_minutes=30,
        remote_cc_allowed_scopes_set={"chat", "jobs:read"},
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_auth_token_wrong_credentials_401():
    from backend.guards import remote_cc_auth
    from backend.routers.remote_cc import _auth

    fake_settings = _mock_auth_settings()
    with patch.object(remote_cc_auth, "settings", fake_settings), \
         patch.object(_auth, "settings", fake_settings):
        payload = _auth._TokenRequest(client_id="dev-machine", client_secret="wrong", scope=["chat"])
        with pytest.raises(HTTPException) as exc_info:
            await _auth.issue_token(payload)
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_auth_token_success_narrows_scope_and_verifies():
    from backend.guards import remote_cc_auth
    from backend.routers.remote_cc import _auth

    fake_settings = _mock_auth_settings()
    with patch.object(remote_cc_auth, "settings", fake_settings), \
         patch.object(_auth, "settings", fake_settings):
        payload = _auth._TokenRequest(
            client_id="dev-machine", client_secret="s3cr3t", scope=["chat", "not-allowed"],
        )
        result = await _auth.issue_token(payload)

        assert result.scope == ["chat"]
        assert result.expires_in == 30 * 60

        claims = remote_cc_auth.RemoteCcTokenService().verify(result.access_token)
    assert claims is not None
    assert claims.sub == "dev-machine"
    assert claims.scope == ("chat",)
