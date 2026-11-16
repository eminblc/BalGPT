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
    runtime_state.remote_cc_gate_state.last_activity = time.time() - 500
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
async def test_gate_guard_passes_when_open():
    from backend.routers.remote_cc._gate_guard import remote_cc_gate_guard

    runtime_state.set_remote_cc_gate_open(True)
    await remote_cc_gate_guard()  # raise etmemeli


@pytest.mark.asyncio
async def test_gate_guard_does_not_touch_activity():
    """RCC-KEEPALIVE-1 — kapı guard'ı idle sayacını BESLEMEZ.

    Regresyon: guard router seviyesinde (JWT'den önce) çalıştığı için, buradan
    touch edilirse `client_secret`'i olmayan bir çağıran 401 ala ala kapıyı
    süresiz açık tutabiliyordu.
    """
    from backend.routers.remote_cc._gate_guard import remote_cc_gate_guard

    runtime_state.set_remote_cc_gate_open(True)
    runtime_state.remote_cc_gate_state.last_activity = time.time() - 500
    await remote_cc_gate_guard()
    assert runtime_state.get_remote_cc_gate_idle_seconds() >= 500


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
    runtime_state.remote_cc_gate_state.last_activity = time.time() - 999999
    fake_settings = SimpleNamespace(remote_cc_gate_idle_minutes=0)
    with patch("backend.config.settings", fake_settings):
        await service._check_idle_once()
    assert runtime_state.is_remote_cc_gate_open() is True


@pytest.mark.asyncio
async def test_check_idle_once_stays_open_under_threshold():
    from backend.features.remote_cc import service as service_mod

    service = service_mod.RemoteCcGateService()
    service.open()
    runtime_state.remote_cc_gate_state.last_activity = time.time() - 10
    fake_settings = SimpleNamespace(remote_cc_gate_idle_minutes=60)
    with patch("backend.config.settings", fake_settings):
        await service._check_idle_once()
    assert runtime_state.is_remote_cc_gate_open() is True


@pytest.mark.asyncio
async def test_check_idle_once_closes_and_notifies_over_threshold():
    from backend.features.remote_cc import service as service_mod

    service = service_mod.RemoteCcGateService()
    service.open()
    runtime_state.remote_cc_gate_state.last_activity = time.time() - 4000  # > 60 dk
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


@pytest.mark.asyncio
async def test_jwt_guard_stashes_audit_state_on_success():
    from backend.guards import remote_cc_auth
    from backend.routers.remote_cc import _jwt_guard

    fake_settings = SimpleNamespace(
        remote_cc_jwt_secret=MagicMock(get_secret_value=lambda: "test-secret-0123456789"),
        remote_cc_token_ttl_minutes=30,
        remote_cc_allowed_scopes_set={"chat", "jobs:read"},
    )
    with patch.object(remote_cc_auth, "settings", fake_settings):
        token = remote_cc_auth.RemoteCcTokenService().issue("dev-machine", ["chat", "jobs:read"])
        request = SimpleNamespace(headers=Headers({"authorization": f"Bearer {token}"}), state=SimpleNamespace())
        claims = await _jwt_guard.remote_cc_jwt_guard(request)

    assert claims.sub == "dev-machine"
    assert request.state.remote_cc_client_id == "dev-machine"
    assert request.state.remote_cc_scope == "chat,jobs:read"
    assert request.state.remote_cc_jti == claims.jti


# ── Router seviyesi guard zinciri sırası ───────────────────────────

def test_router_dependency_chain_is_cf_guard_then_rate_limit_then_gate_guard():
    from backend.routers import remote_cc as remote_cc_router_pkg
    from backend.routers._cf_guard import cf_guard_remote_cc
    from backend.routers.remote_cc._gate_guard import remote_cc_gate_guard
    from backend.routers.remote_cc._rate_limit_guard import remote_cc_rate_limit_guard

    # RCC-CF-AUD-1: remote_cc kendi cf_guard_remote_cc'sini kullanır (ayrı/opsiyonel
    # REMOTE_CC_CF_AUD) — /remote/*'ın paylaştığı module-level cf_guard değil.
    deps = [d.dependency for d in remote_cc_router_pkg.router.dependencies]
    assert deps == [cf_guard_remote_cc, remote_cc_rate_limit_guard, remote_cc_gate_guard]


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
        "/remote-cc/jobs/{job_id}/cancel",
        "/remote-cc/chat",
        "/remote-cc/tools/{tool}",
        "/remote-cc/mcp",
    ]

    # AUDIT-015: job + chat yanıtları süreç başlangıç damgasını taşımalı —
    # `rcc` istemcisi iki poll arasında değişen değerden restart'ı anlar.
    schemas = schema["components"]["schemas"]
    for model in ("_JobResponse", "_ChatResponse"):
        assert "server_started_at" in schemas[model]["properties"], model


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


# ── RCC-KEEPALIVE-1 — idle sayacını yalnızca doğrulanmış istek besler ──

def _stale_open_gate(seconds: float = 500.0) -> None:
    """Kapıyı açık ama `seconds` saniyedir hareketsiz duruma getirir."""
    runtime_state.set_remote_cc_gate_open(True)
    runtime_state.remote_cc_gate_state.last_activity = time.time() - seconds


@pytest.mark.asyncio
async def test_jwt_guard_touches_activity_on_valid_token():
    from backend.guards import remote_cc_auth
    from backend.routers.remote_cc import _jwt_guard

    fake_settings = _mock_auth_settings()
    _stale_open_gate()
    with patch.object(remote_cc_auth, "settings", fake_settings):
        token = remote_cc_auth.RemoteCcTokenService().issue("dev-machine", ["chat"])
        await _jwt_guard.remote_cc_jwt_guard(_fake_request(f"Bearer {token}"))

    assert runtime_state.get_remote_cc_gate_idle_seconds() < 1.0


@pytest.mark.asyncio
async def test_jwt_guard_does_not_touch_activity_on_invalid_token():
    """401 alan çağıran kapıyı canlı tutamaz — maddenin özü."""
    from backend.routers.remote_cc import _jwt_guard

    _stale_open_gate()
    with pytest.raises(HTTPException):
        await _jwt_guard.remote_cc_jwt_guard(_fake_request("Bearer not-a-real-jwt"))

    assert runtime_state.get_remote_cc_gate_idle_seconds() >= 500


@pytest.mark.asyncio
async def test_jwt_guard_does_not_touch_activity_when_header_missing():
    from backend.routers.remote_cc import _jwt_guard

    _stale_open_gate()
    with pytest.raises(HTTPException):
        await _jwt_guard.remote_cc_jwt_guard(_fake_request(None))

    assert runtime_state.get_remote_cc_gate_idle_seconds() >= 500


@pytest.mark.asyncio
async def test_auth_token_success_touches_activity():
    """KRİTİK KISIT — `rcc` heartbeat'i `/auth/token`'a ping atarak kapıyı canlı tutar.

    Bu davranış kaybolursa uzaktaki oturum hiçbir hata görmeden idle
    auto-close'a yakalanır (bkz. `_keepalive.py` kural 2).
    """
    from backend.guards import remote_cc_auth
    from backend.routers.remote_cc import _auth

    fake_settings = _mock_auth_settings()
    _stale_open_gate()
    with patch.object(remote_cc_auth, "settings", fake_settings), \
         patch.object(_auth, "settings", fake_settings):
        payload = _auth._TokenRequest(client_id="dev-machine", client_secret="s3cr3t", scope=["chat"])
        await _auth.issue_token(payload)

    assert runtime_state.get_remote_cc_gate_idle_seconds() < 1.0


@pytest.mark.asyncio
async def test_auth_token_failure_does_not_touch_activity():
    from backend.guards import remote_cc_auth
    from backend.routers.remote_cc import _auth

    fake_settings = _mock_auth_settings()
    _stale_open_gate()
    with patch.object(remote_cc_auth, "settings", fake_settings), \
         patch.object(_auth, "settings", fake_settings):
        payload = _auth._TokenRequest(client_id="dev-machine", client_secret="wrong", scope=["chat"])
        with pytest.raises(HTTPException):
            await _auth.issue_token(payload)

    assert runtime_state.get_remote_cc_gate_idle_seconds() >= 500


def test_keepalive_touch_is_noop_when_gate_closed():
    from backend.routers.remote_cc._keepalive import touch_gate_on_authenticated_request

    touch_gate_on_authenticated_request()  # raise etmemeli
    assert runtime_state.get_remote_cc_gate_idle_seconds() == 0.0


# ── POST /auth/token — RCC-6: rate limit dependency + lockout + audit stash ──

def _fake_auth_request(ip: str = "9.9.9.9") -> SimpleNamespace:
    return SimpleNamespace(
        headers=Headers({"cf-connecting-ip": ip}),
        client=SimpleNamespace(host=ip),
        state=SimpleNamespace(),
    )


def test_auth_token_route_has_token_rate_limit_dependency():
    from backend.routers.remote_cc import _auth
    from backend.routers.remote_cc._rate_limit_guard import remote_cc_token_rate_limit_guard

    route = next(r for r in _auth.router.routes if r.path == "/auth/token")
    deps = [d.dependency for d in route.dependencies]
    assert deps == [remote_cc_token_rate_limit_guard]


@pytest.mark.asyncio
async def test_issue_token_locked_ip_raises_429_without_verifying():
    from backend.guards import remote_cc_auth
    from backend.routers.remote_cc import _auth

    fake_settings = _mock_auth_settings()
    request = _fake_auth_request()
    verify_mock = MagicMock(return_value=True)

    with patch.object(remote_cc_auth, "settings", fake_settings), \
         patch.object(_auth, "settings", fake_settings), \
         patch.object(_auth._verifier, "verify", verify_mock), \
         patch(
             "backend.store.repositories.remote_cc_auth_repo.remote_cc_auth_get_lockout",
             AsyncMock(return_value=(3, time.time() + 900)),
         ):
        payload = _auth._TokenRequest(client_id="dev-machine", client_secret="s3cr3t")
        with pytest.raises(HTTPException) as exc_info:
            await _auth.issue_token(payload, request)

    assert exc_info.value.status_code == 429
    verify_mock.assert_not_called()
    assert request.state.remote_cc_client_id == "dev-machine"


@pytest.mark.asyncio
async def test_issue_token_wrong_credentials_records_failure():
    from backend.guards import remote_cc_auth
    from backend.routers.remote_cc import _auth

    fake_settings = _mock_auth_settings()
    request = _fake_auth_request(ip="8.8.8.8")
    record_mock = AsyncMock(return_value=(1, 0.0))

    with patch.object(remote_cc_auth, "settings", fake_settings), \
         patch.object(_auth, "settings", fake_settings), \
         patch(
             "backend.store.repositories.remote_cc_auth_repo.remote_cc_auth_get_lockout",
             AsyncMock(return_value=(0, 0.0)),
         ), \
         patch("backend.store.repositories.remote_cc_auth_repo.remote_cc_auth_record_failure", record_mock):
        payload = _auth._TokenRequest(client_id="dev-machine", client_secret="wrong")
        with pytest.raises(HTTPException) as exc_info:
            await _auth.issue_token(payload, request)

    assert exc_info.value.status_code == 401
    record_mock.assert_awaited_once_with("8.8.8.8")


@pytest.mark.asyncio
async def test_issue_token_third_failure_notifies_owner():
    from backend.guards import remote_cc_auth
    from backend.routers.remote_cc import _auth

    fake_settings = _mock_auth_settings(owner_id="12345", default_language="tr")
    request = _fake_auth_request(ip="8.8.8.8")
    notify_mock = AsyncMock()

    with patch.object(remote_cc_auth, "settings", fake_settings), \
         patch.object(_auth, "settings", fake_settings), \
         patch.object(_auth, "_notify_auth_lockout", notify_mock), \
         patch(
             "backend.store.repositories.remote_cc_auth_repo.remote_cc_auth_get_lockout",
             AsyncMock(return_value=(0, 0.0)),
         ), \
         patch(
             "backend.store.repositories.remote_cc_auth_repo.remote_cc_auth_record_failure",
             AsyncMock(return_value=(3, time.time() + 900)),
         ):
        payload = _auth._TokenRequest(client_id="dev-machine", client_secret="wrong")
        with pytest.raises(HTTPException):
            await _auth.issue_token(payload, request)

    notify_mock.assert_awaited_once()
    assert notify_mock.await_args.args[0] == "8.8.8.8"


@pytest.mark.asyncio
async def test_issue_token_success_resets_lockout_and_stashes_jti():
    from backend.guards import remote_cc_auth
    from backend.routers.remote_cc import _auth

    fake_settings = _mock_auth_settings()
    request = _fake_auth_request(ip="8.8.8.8")
    reset_mock = AsyncMock()

    with patch.object(remote_cc_auth, "settings", fake_settings), \
         patch.object(_auth, "settings", fake_settings), \
         patch(
             "backend.store.repositories.remote_cc_auth_repo.remote_cc_auth_get_lockout",
             AsyncMock(return_value=(0, 0.0)),
         ), \
         patch("backend.store.repositories.remote_cc_auth_repo.remote_cc_auth_reset_lockout", reset_mock):
        payload = _auth._TokenRequest(client_id="dev-machine", client_secret="s3cr3t", scope=["chat"])
        result = await _auth.issue_token(payload, request)
        claims = remote_cc_auth.RemoteCcTokenService().verify(result.access_token)

    reset_mock.assert_awaited_once_with("8.8.8.8")
    assert request.state.remote_cc_client_id == "dev-machine"
    assert request.state.remote_cc_scope == "chat"
    assert request.state.remote_cc_param_summary == "client_id=dev-machine scope=chat"
    assert request.state.remote_cc_jti  # jwt.decode ile üretilen gerçek jti
    assert claims.jti == request.state.remote_cc_jti


def test_peek_jti_returns_dash_on_garbage_input():
    from backend.routers.remote_cc._auth import _peek_jti
    assert _peek_jti("not-a-jwt-at-all") == "-"


def test_peek_jti_ignores_token_not_signed_by_us():
    """S5659: audit satırına giden `jti` yalnız imzası doğrulanmış token'dan okunur — başka anahtarla
    imzalanmış (ya da imzasız) bir token'ın `jti`'si log'a taşınmaz."""
    import jwt as pyjwt

    from backend.routers.remote_cc._auth import _peek_jti
    forged = pyjwt.encode({"jti": "sahte-jti", "aud": "remote-cc"}, "baska-anahtar-" + "x" * 32, algorithm="HS256")
    assert _peek_jti(forged) == "-"
