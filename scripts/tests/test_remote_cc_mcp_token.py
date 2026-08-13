"""RCC-11 — uzun ömürlü MCP token testleri.

Kapsam: `RemoteCcTokenService.issue_mcp()` (token_use/gen claim'leri, scope,
TTL gün birimi), `RemoteCcMcpTokenGenerationStore` (tek-aktif-token/anında-
iptal sayacı), `remote_cc_jwt_guard`'ın generation eşleşme kontrolü,
`/cc-token-new|revoke|status` komut perm seviyeleri + execute() akışları,
ve SEC-L2 (token değeri hiçbir logger çağrısına geçmez).
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from pydantic import SecretStr
from starlette.datastructures import Headers

from backend.guards import remote_cc_auth
from backend.guards.permission import Perm
from backend.guards.remote_cc_auth import (
    RemoteCcMcpTokenGenerationStore,
    RemoteCcTokenService,
)

_JWT_SECRET = "test-mcp-jwt-secret-not-real-0123456789"


def _fake_settings(
    *,
    ttl_days: int = 90,
    mcp_scopes: frozenset[str] = frozenset({"backlog:run", "backlog:read", "git:push", "agents:read"}),
    owner_id: str = "owner-1",
) -> SimpleNamespace:
    return SimpleNamespace(
        remote_cc_jwt_secret=SecretStr(_JWT_SECRET),
        remote_cc_token_ttl_minutes=30,
        remote_cc_allowed_scopes_set={"chat", "jobs:read"} | set(mcp_scopes),
        remote_cc_mcp_token_ttl_days=ttl_days,
        remote_cc_mcp_allowed_scopes_set=set(mcp_scopes),
        owner_id=owner_id,
    )


@contextmanager
def _patched_settings(fake_settings):
    """`remote_cc_auth.settings` (modül seviyesi) + `backend.config.settings`
    (komut dosyasının her `execute()` çağrısında tazeden yaptığı lazy import)
    aynı fake nesneyle değiştirilir — ikisi de aynı senaryoda tutarlı olmalı.
    """
    with patch.object(remote_cc_auth, "settings", fake_settings), \
         patch("backend.config.settings", fake_settings):
        yield fake_settings


class _FakeSettingsRepo:
    """`user_settings` tablosunun yerini tutan basit sözlük tabanlı sahte (SRP)."""

    def __init__(self) -> None:
        self._data: dict[tuple[str, str], str] = {}

    async def get(self, sender, key, default=None):
        return self._data.get((sender, key), default)

    async def set(self, sender, key, value):
        self._data[(sender, key)] = value


@contextmanager
def _patched_settings_repo():
    fake = _FakeSettingsRepo()
    with patch("backend.store.repositories.settings_repo.user_setting_get", fake.get), \
         patch("backend.store.repositories.settings_repo.user_setting_set", fake.set):
        yield fake


def _fake_request(auth_header: str | None) -> SimpleNamespace:
    headers = Headers({"authorization": auth_header} if auth_header is not None else {})
    return SimpleNamespace(headers=headers, state=SimpleNamespace())


# ── RemoteCcTokenService.issue_mcp() ──────────────────────────────

def test_issue_mcp_round_trip_sets_token_use_and_gen():
    service = RemoteCcTokenService()
    with _patched_settings(_fake_settings()):
        token = service.issue_mcp("mcp", 3)
        claims = service.verify(token)
    assert claims is not None
    assert claims.token_use == "mcp"
    assert claims.gen == 3
    assert claims.sub == "mcp"


def test_issue_mcp_scope_is_mcp_allowed_set_only():
    service = RemoteCcTokenService()
    with _patched_settings(_fake_settings(mcp_scopes=frozenset({"backlog:run", "git:push"}))):
        token = service.issue_mcp("mcp", 1)
        claims = service.verify(token)
    assert claims is not None
    assert claims.scope == ("backlog:run", "git:push")
    assert "chat" not in claims.scope


def test_issue_mcp_uses_ttl_days_not_minutes():
    service = RemoteCcTokenService()
    with _patched_settings(_fake_settings(ttl_days=7)):
        token = service.issue_mcp("mcp", 1)
        claims = service.verify(token)
    assert claims is not None
    assert claims.exp - claims.iat == 7 * 86400


def test_issue_api_token_defaults_token_use_to_api():
    """RCC-1'in mevcut client_credentials akışı (issue()) hâlâ token_use='api' üretir."""
    service = RemoteCcTokenService()
    with _patched_settings(_fake_settings()):
        token = service.issue("dev-machine", ["chat"])
        claims = service.verify(token)
    assert claims is not None
    assert claims.token_use == "api"
    assert claims.gen is None


def test_verify_defaults_token_use_for_legacy_payload_without_claim():
    """token_use claim'i taşımayan (RCC-11 öncesi) bir token 'api' varsayımıyla doğrulanmalı."""
    import jwt as pyjwt

    now = int(time.time())
    legacy_payload = {
        "sub": "dev-machine", "aud": "remote-cc", "scope": ["chat"],
        "jti": "legacy-jti", "iat": now, "exp": now + 60,
    }
    token = pyjwt.encode(legacy_payload, _JWT_SECRET, algorithm="HS256")
    service = RemoteCcTokenService()
    with _patched_settings(_fake_settings()):
        claims = service.verify(token)
    assert claims is not None
    assert claims.token_use == "api"
    assert claims.gen is None


# ── RemoteCcMcpTokenGenerationStore ───────────────────────────────

@pytest.mark.asyncio
async def test_initial_state_is_inactive_generation_zero():
    with _patched_settings(_fake_settings()), _patched_settings_repo():
        state = await RemoteCcMcpTokenGenerationStore().state()
    assert state.generation == 0
    assert state.active is False
    assert state.issued_at is None
    assert state.expires_at is None


@pytest.mark.asyncio
async def test_issue_new_increments_generation_and_activates():
    with _patched_settings(_fake_settings(ttl_days=90)), _patched_settings_repo():
        store = RemoteCcMcpTokenGenerationStore()
        state = await store.issue_new()
    assert state.generation == 1
    assert state.active is True
    assert state.issued_at is not None
    assert state.expires_at == pytest.approx(state.issued_at + 90 * 86400)


@pytest.mark.asyncio
async def test_issue_new_twice_increments_each_time():
    with _patched_settings(_fake_settings()), _patched_settings_repo():
        store = RemoteCcMcpTokenGenerationStore()
        first = await store.issue_new()
        second = await store.issue_new()
    assert first.generation == 1
    assert second.generation == 2
    assert second.active is True


@pytest.mark.asyncio
async def test_revoke_increments_generation_and_deactivates():
    with _patched_settings(_fake_settings()), _patched_settings_repo():
        store = RemoteCcMcpTokenGenerationStore()
        await store.issue_new()
        revoked = await store.revoke()
    assert revoked.generation == 2
    assert revoked.active is False


@pytest.mark.asyncio
async def test_revoke_without_prior_issue_still_increments():
    with _patched_settings(_fake_settings()), _patched_settings_repo():
        revoked = await RemoteCcMcpTokenGenerationStore().revoke()
    assert revoked.generation == 1
    assert revoked.active is False


# ── remote_cc_jwt_guard — generation eşleşme kontrolü (RCC-11) ────

@pytest.mark.asyncio
async def test_jwt_guard_accepts_mcp_token_matching_current_generation():
    from backend.routers.remote_cc import _jwt_guard

    with _patched_settings(_fake_settings()), _patched_settings_repo():
        gen_state = await RemoteCcMcpTokenGenerationStore().issue_new()
        token = RemoteCcTokenService().issue_mcp("mcp", gen_state.generation)
        claims = await _jwt_guard.remote_cc_jwt_guard(_fake_request(f"Bearer {token}"))

    assert claims.token_use == "mcp"
    assert claims.gen == gen_state.generation


@pytest.mark.asyncio
async def test_jwt_guard_rejects_mcp_token_with_stale_generation():
    """Eski generation'a ait bir token — yeni bir /cc-token-new sonrası anında geçersiz olmalı."""
    from backend.routers.remote_cc import _jwt_guard

    with _patched_settings(_fake_settings()), _patched_settings_repo():
        store = RemoteCcMcpTokenGenerationStore()
        old_state = await store.issue_new()
        old_token = RemoteCcTokenService().issue_mcp("mcp", old_state.generation)
        await store.issue_new()  # generation'ı bir daha artırır — eski token artık stale

        with pytest.raises(HTTPException) as exc_info:
            await _jwt_guard.remote_cc_jwt_guard(_fake_request(f"Bearer {old_token}"))
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_jwt_guard_rejects_mcp_token_after_revoke():
    from backend.routers.remote_cc import _jwt_guard

    with _patched_settings(_fake_settings()), _patched_settings_repo():
        store = RemoteCcMcpTokenGenerationStore()
        state = await store.issue_new()
        token = RemoteCcTokenService().issue_mcp("mcp", state.generation)
        await store.revoke()

        with pytest.raises(HTTPException) as exc_info:
            await _jwt_guard.remote_cc_jwt_guard(_fake_request(f"Bearer {token}"))
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_jwt_guard_rejects_mcp_token_never_activated():
    """gen=0 bir token, hiç /cc-token-new çalışmamış (generation=0, active=False) durumda
    yalnızca sayısal eşitlikle (0==0) kabul edilmemeli — active bayrağı da kontrol edilmeli."""
    from backend.routers.remote_cc import _jwt_guard

    with _patched_settings(_fake_settings()), _patched_settings_repo():
        forged = RemoteCcTokenService().issue_mcp("mcp", 0)

        with pytest.raises(HTTPException) as exc_info:
            await _jwt_guard.remote_cc_jwt_guard(_fake_request(f"Bearer {forged}"))
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_jwt_guard_api_token_bypasses_generation_check():
    """token_use='api' (client_credentials) token'lar generation kontrolüne HİÇ girmez."""
    from backend.routers.remote_cc import _jwt_guard

    with _patched_settings(_fake_settings()), _patched_settings_repo():
        api_token = RemoteCcTokenService().issue("dev-machine", ["chat"])
        claims = await _jwt_guard.remote_cc_jwt_guard(_fake_request(f"Bearer {api_token}"))

    assert claims.token_use == "api"
    assert claims.sub == "dev-machine"


# ── Komut perm seviyeleri ──────────────────────────────────────────

def test_token_new_is_owner_totp():
    from backend.guards.commands.remote_cc_token_cmd import RemoteCcTokenNewCommand
    assert RemoteCcTokenNewCommand.perm == Perm.OWNER_TOTP


def test_token_revoke_is_owner_confirm():
    """Kill-switch — TOTP'suz (PUBGATE-CONFIRM-1 ile aynı fail-safe gerekçe)."""
    from backend.guards.commands.remote_cc_token_cmd import RemoteCcTokenRevokeCommand
    assert RemoteCcTokenRevokeCommand.perm == Perm.OWNER_CONFIRM


def test_token_status_is_owner():
    from backend.guards.commands.remote_cc_token_cmd import RemoteCcTokenStatusCommand
    assert RemoteCcTokenStatusCommand.perm == Perm.OWNER


# ── Komut execute() akışları ───────────────────────────────────────

@pytest.mark.asyncio
async def test_new_command_sends_token_and_activates_generation():
    from backend.guards.commands.remote_cc_token_cmd import RemoteCcTokenNewCommand

    mock_msg = AsyncMock()
    with _patched_settings(_fake_settings()), _patched_settings_repo(), \
         patch("backend.adapters.messenger.get_messenger", return_value=mock_msg):
        await RemoteCcTokenNewCommand().execute("owner-1", "", {"lang": "tr"})
        state = await RemoteCcMcpTokenGenerationStore().state()

    assert state.active is True
    assert state.generation == 1
    mock_msg.send_text.assert_awaited_once()
    sent_text = mock_msg.send_text.call_args[0][1]
    assert "nesil #1" in sent_text or "generation #1" in sent_text


@pytest.mark.asyncio
async def test_new_command_never_logs_token_value(caplog):
    from backend.guards.commands.remote_cc_token_cmd import RemoteCcTokenNewCommand

    mock_msg = AsyncMock()
    with _patched_settings(_fake_settings()), _patched_settings_repo(), \
         patch("backend.adapters.messenger.get_messenger", return_value=mock_msg), \
         caplog.at_level("DEBUG"):
        await RemoteCcTokenNewCommand().execute("owner-1", "", {"lang": "tr"})

    sent_token = mock_msg.send_text.call_args[0][1]
    # Mesajın kendisinden JWT'yi çıkar (SEC-L2: yalnızca messenger yanıtında görünmeli)
    token_value = sent_token.split("Token:\n")[1].split("\n\n")[0].strip()
    assert len(token_value) > 20  # sağlık kontrolü — gerçekten bir JWT yakaladık
    for record in caplog.records:
        assert token_value not in record.getMessage()


@pytest.mark.asyncio
async def test_revoke_command_deactivates_and_notifies():
    from backend.guards.commands.remote_cc_token_cmd import (
        RemoteCcTokenNewCommand,
        RemoteCcTokenRevokeCommand,
    )

    mock_msg = AsyncMock()
    with _patched_settings(_fake_settings()), _patched_settings_repo(), \
         patch("backend.adapters.messenger.get_messenger", return_value=mock_msg):
        await RemoteCcTokenNewCommand().execute("owner-1", "", {"lang": "tr"})
        await RemoteCcTokenRevokeCommand().execute("owner-1", "", {"lang": "tr"})
        state = await RemoteCcMcpTokenGenerationStore().state()

    assert state.active is False
    assert state.generation == 2
    assert mock_msg.send_text.await_count == 2


@pytest.mark.asyncio
async def test_status_command_reports_inactive_when_never_issued():
    from backend.guards.commands.remote_cc_token_cmd import RemoteCcTokenStatusCommand

    mock_msg = AsyncMock()
    with _patched_settings(_fake_settings()), _patched_settings_repo(), \
         patch("backend.adapters.messenger.get_messenger", return_value=mock_msg):
        await RemoteCcTokenStatusCommand().execute("owner-1", "", {"lang": "tr"})

    sent_text = mock_msg.send_text.call_args[0][1]
    assert "Aktif MCP token yok" in sent_text


@pytest.mark.asyncio
async def test_status_command_reports_active_with_remaining_days():
    from backend.guards.commands.remote_cc_token_cmd import (
        RemoteCcTokenNewCommand,
        RemoteCcTokenStatusCommand,
    )

    mock_msg = AsyncMock()
    with _patched_settings(_fake_settings(ttl_days=10)), _patched_settings_repo(), \
         patch("backend.adapters.messenger.get_messenger", return_value=mock_msg):
        await RemoteCcTokenNewCommand().execute("owner-1", "", {"lang": "tr"})
        await RemoteCcTokenStatusCommand().execute("owner-1", "", {"lang": "tr"})

    sent_text = mock_msg.send_text.call_args[0][1]
    assert "AKTİF" in sent_text
    assert "nesil #1" in sent_text


@pytest.mark.asyncio
async def test_new_then_revoke_then_status_end_to_end():
    """Tam akış: new → status(aktif) → revoke → status(inaktif) — anında iptal doğrulaması."""
    from backend.guards.commands.remote_cc_token_cmd import (
        RemoteCcTokenNewCommand,
        RemoteCcTokenRevokeCommand,
        RemoteCcTokenStatusCommand,
    )

    mock_msg = AsyncMock()
    with _patched_settings(_fake_settings()), _patched_settings_repo(), \
         patch("backend.adapters.messenger.get_messenger", return_value=mock_msg):
        await RemoteCcTokenNewCommand().execute("owner-1", "", {"lang": "tr"})
        await RemoteCcTokenStatusCommand().execute("owner-1", "", {"lang": "tr"})
        assert "AKTİF" in mock_msg.send_text.call_args[0][1]

        await RemoteCcTokenRevokeCommand().execute("owner-1", "", {"lang": "tr"})
        await RemoteCcTokenStatusCommand().execute("owner-1", "", {"lang": "tr"})
        assert "Aktif MCP token yok" in mock_msg.send_text.call_args[0][1]


# ── config.py — remote_cc_mcp_allowed_scopes_set ──────────────────

def test_mcp_allowed_scopes_excludes_chat():
    from backend.config import Settings

    s = Settings(remote_cc_allowed_scopes="chat,jobs:read,backlog:run,backlog:read")
    assert s.remote_cc_mcp_allowed_scopes_set == {"jobs:read", "backlog:run", "backlog:read"}
    assert "chat" not in s.remote_cc_mcp_allowed_scopes_set


def test_mcp_allowed_scopes_empty_when_only_chat_allowed():
    from backend.config import Settings

    s = Settings(remote_cc_allowed_scopes="chat")
    assert s.remote_cc_mcp_allowed_scopes_set == set()


# ══════════════════════════════════════════════════════════════════
# RCC-MCPCHAT-1 — "MCP token asla chat taşımaz" garantisi
#
# `config.py::_REMOTE_CC_MCP_EXCLUDED_SCOPES` bu garantinin TEK dayanağı ve
# kodda korumasızdı: sabiti boşaltan / property'yi sadeleştiren / `.env`'e
# yeni bir MCP scope alanı ekleyen bir değişiklik, uzun ömürlü token'a
# serbest görev (`POST /remote-cc/chat`) yeteneği kazandırır ve hiçbir test
# uyarmazdı. Aşağıdaki testler zinciri uçtan uca sabitler:
#   sabit → config property → issue_mcp() → /chat route guard'ı.
# ══════════════════════════════════════════════════════════════════

def test_mcp_excluded_scopes_constant_contains_chat():
    """Sabitin kendisi — drift'in en sessiz noktası."""
    from backend.config import _REMOTE_CC_MCP_EXCLUDED_SCOPES

    assert "chat" in _REMOTE_CC_MCP_EXCLUDED_SCOPES


def test_live_settings_cannot_grant_chat_over_mcp():
    """Çalışan config nesnesi — `.env` ne derse desin MCP tarafında chat yok."""
    from backend.config import settings

    assert "chat" not in settings.remote_cc_mcp_allowed_scopes_set


def test_issue_mcp_has_no_scope_parameter():
    """`issue_mcp(subject, generation)` — scope İSTEMCİDEN gelmez.

    Bir `scope` parametresi eklenirse çağıran taraf (`/cc-token-new`) veya
    ileride bir HTTP yolu `chat` isteyebilir hale gelirdi.
    """
    import inspect

    params = list(inspect.signature(RemoteCcTokenService.issue_mcp).parameters)
    assert params == ["self", "subject", "generation"]


def test_issue_mcp_drops_chat_even_when_admin_allows_it():
    """`.env`'de `REMOTE_CC_ALLOWED_SCOPES=chat,...` olsa bile token'a girmez.

    Burada `_fake_settings` yerine GERÇEK `Settings` kullanılır — sahte
    settings kendi `remote_cc_mcp_allowed_scopes_set`'ini taşıdığı için
    config.py'deki çıkarma mantığını atlar, yani drift'i yakalamaz.
    """
    from backend.config import Settings

    real_settings = Settings(
        remote_cc_allowed_scopes="chat,jobs:read,backlog:run",
        remote_cc_jwt_secret=SecretStr(_JWT_SECRET),
        remote_cc_mcp_token_ttl_days=90,
    )
    service = RemoteCcTokenService()
    with _patched_settings(real_settings):
        token = service.issue_mcp("mcp", 1)
        claims = service.verify(token)

    assert claims is not None
    assert "chat" not in claims.scope
    assert set(claims.scope) == {"jobs:read", "backlog:run"}


@pytest.mark.asyncio
async def test_mcp_token_is_rejected_by_chat_route_guard():
    """Zincirin sonu: MCP token'ıyla `POST /remote-cc/chat` 403 alır."""
    from backend.config import Settings
    from backend.routers.remote_cc._chat import _require_chat_scope

    real_settings = Settings(
        remote_cc_allowed_scopes="chat,jobs:read,backlog:run",
        remote_cc_jwt_secret=SecretStr(_JWT_SECRET),
        remote_cc_mcp_token_ttl_days=90,
    )
    service = RemoteCcTokenService()
    with _patched_settings(real_settings):
        token = service.issue_mcp("mcp", 1)
        claims = service.verify(token)

    with pytest.raises(HTTPException) as exc_info:
        await _require_chat_scope(claims)
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_client_credentials_token_still_reaches_chat():
    """Karşı kontrol — kısıt yalnızca MCP token'ına özgü, chat kanalı kapanmadı."""
    from backend.config import Settings
    from backend.routers.remote_cc._chat import _require_chat_scope

    real_settings = Settings(
        remote_cc_allowed_scopes="chat,jobs:read",
        remote_cc_jwt_secret=SecretStr(_JWT_SECRET),
    )
    service = RemoteCcTokenService()
    with _patched_settings(real_settings):
        token = service.issue("dev-machine", ["chat"])
        claims = service.verify(token)

    assert await _require_chat_scope(claims) is claims
