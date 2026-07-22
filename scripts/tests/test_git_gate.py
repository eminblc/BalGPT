"""GITGATE-4 — git.example.invalid aç/kapat kapısı testleri.

Kapsam: runtime_state bayrağı, git_gate_guard (503 davranışı), GitGateService
durum makinesi (fake SSHTunnelProvider ile — Protocol sayesinde kolay
mock'lanabilir, bkz. `features/git_gate/ssh_tunnel.py`), komut perm
seviyeleri ve NgrokSSHTunnelProvider'ın ngrok yerel API çağrı şekli.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from backend.guards import runtime_state
from backend.guards.permission import Perm


@pytest.fixture(autouse=True)
def _reset_git_gate():
    runtime_state.set_git_gate_open(False)
    yield
    runtime_state.set_git_gate_open(False)


# ── runtime_state ─────────────────────────────────────────────────

def test_git_gate_default_closed():
    assert runtime_state.is_git_gate_open() is False


def test_git_gate_toggle():
    runtime_state.set_git_gate_open(True)
    assert runtime_state.is_git_gate_open() is True
    runtime_state.set_git_gate_open(False)
    assert runtime_state.is_git_gate_open() is False


# ── git_gate_guard — 503 davranışı ────────────────────────────────

@pytest.mark.asyncio
async def test_guard_raises_503_when_closed():
    from backend.routers._git_gate_guard import git_gate_guard

    with pytest.raises(HTTPException) as exc_info:
        await git_gate_guard()
    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_guard_passes_when_open():
    from backend.routers._git_gate_guard import git_gate_guard

    runtime_state.set_git_gate_open(True)
    await git_gate_guard()  # raise etmemeli


# ── GitGateService — fake SSHTunnelProvider ile durum makinesi ────

class _FakeSSHProvider:
    def __init__(self, open_url: str | None = "tcp://4.tcp.eu.ngrok.io:21992") -> None:
        self._open_url = open_url
        self.open_called = False
        self.close_called = False

    async def open(self) -> str | None:
        self.open_called = True
        return self._open_url

    async def close(self) -> None:
        self.close_called = True


@pytest.mark.asyncio
async def test_service_open_sets_gate_and_returns_ssh_url():
    from backend.features.git_gate.service import GitGateService

    provider = _FakeSSHProvider()
    service = GitGateService(provider)

    result = await service.open()

    assert result == {"http_open": True, "ssh_url": "tcp://4.tcp.eu.ngrok.io:21992"}
    assert runtime_state.is_git_gate_open() is True
    assert provider.open_called is True


@pytest.mark.asyncio
async def test_service_open_with_ssh_failure_still_opens_http():
    from backend.features.git_gate.service import GitGateService

    provider = _FakeSSHProvider(open_url=None)
    service = GitGateService(provider)

    result = await service.open()

    assert result == {"http_open": True, "ssh_url": None}
    assert runtime_state.is_git_gate_open() is True


@pytest.mark.asyncio
async def test_service_close_clears_gate_and_ssh_url():
    from backend.features.git_gate.service import GitGateService

    provider = _FakeSSHProvider()
    service = GitGateService(provider)
    await service.open()

    await service.close()

    assert runtime_state.is_git_gate_open() is False
    assert provider.close_called is True
    assert service.status() == {"http_open": False, "ssh_url": None}


@pytest.mark.asyncio
async def test_service_status_reflects_current_state():
    from backend.features.git_gate.service import GitGateService

    provider = _FakeSSHProvider()
    service = GitGateService(provider)

    assert service.status() == {"http_open": False, "ssh_url": None}
    await service.open()
    assert service.status() == {"http_open": True, "ssh_url": "tcp://4.tcp.eu.ngrok.io:21992"}


# ── Komut perm seviyeleri ──────────────────────────────────────────

def test_git_on_is_owner_totp():
    from backend.guards.commands.git_gate_cmd import GitGateOnCommand
    assert GitGateOnCommand.perm == Perm.OWNER_TOTP


def test_git_off_is_owner_confirm():
    """Kill-switch — TOTP'suz (PUBGATE-CONFIRM-1 ile aynı fail-safe gerekçe)."""
    from backend.guards.commands.git_gate_cmd import GitGateOffCommand
    assert GitGateOffCommand.perm == Perm.OWNER_CONFIRM


def test_git_status_is_owner():
    from backend.guards.commands.git_gate_cmd import GitGateStatusCommand
    assert GitGateStatusCommand.perm == Perm.OWNER


# ── NgrokSSHTunnelProvider — ngrok yerel API çağrı şekli ──────────

def _mock_async_client(post_return=None, delete_return=None):
    """`async with httpx.AsyncClient(...) as client` bloğunu mock'lar."""
    client = MagicMock()
    if post_return is not None:
        client.post = AsyncMock(return_value=post_return)
    if delete_return is not None:
        client.delete = AsyncMock(return_value=delete_return)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


@pytest.mark.asyncio
async def test_ngrok_provider_open_posts_correct_payload():
    from backend.features.git_gate.ssh_tunnel import NgrokSSHTunnelProvider

    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {"public_url": "tcp://4.tcp.eu.ngrok.io:21992"}
    ctx = _mock_async_client(post_return=fake_resp)

    provider = NgrokSSHTunnelProvider("http://localhost:4040", 2222)
    with patch("backend.features.git_gate.ssh_tunnel.httpx.AsyncClient", return_value=ctx):
        result = await provider.open()

    assert result == "tcp://4.tcp.eu.ngrok.io:21992"
    ctx.__aenter__.return_value.post.assert_awaited_once_with(
        "http://localhost:4040/api/tunnels",
        json={"name": "gitea-ssh", "addr": "2222", "proto": "tcp"},
    )


@pytest.mark.asyncio
async def test_ngrok_provider_open_returns_none_on_error():
    """ngrok yerel API'ye ulaşılamazsa (agent kapalı/istek hatası) None döner, exception yükselmez."""
    from backend.features.git_gate.ssh_tunnel import NgrokSSHTunnelProvider

    client = MagicMock()
    client.post = AsyncMock(side_effect=Exception("connection refused"))
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)

    provider = NgrokSSHTunnelProvider("http://localhost:4040", 2222)
    with patch("backend.features.git_gate.ssh_tunnel.httpx.AsyncClient", return_value=ctx):
        result = await provider.open()

    assert result is None


@pytest.mark.asyncio
async def test_ngrok_provider_close_deletes_by_name():
    from backend.features.git_gate.ssh_tunnel import NgrokSSHTunnelProvider

    fake_resp = MagicMock(status_code=204)
    ctx = _mock_async_client(delete_return=fake_resp)

    provider = NgrokSSHTunnelProvider("http://localhost:4040", 2222)
    with patch("backend.features.git_gate.ssh_tunnel.httpx.AsyncClient", return_value=ctx):
        await provider.close()

    ctx.__aenter__.return_value.delete.assert_awaited_once_with(
        "http://localhost:4040/api/tunnels/gitea-ssh"
    )
