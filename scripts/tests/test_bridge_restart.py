"""BUG-BR-9 — Bridge restart stratejisi çalışma ortamına göre seçilir.

Regresyon: `restart_bridge_service()` eskiden koşulsuz
`sudo -n systemctl restart personal-agent-bridge.service` çalıştırıyordu; Docker
ve PM2 kurulumlarında `systemctl` olmadığı için BridgeMonitor'ün otomatik
restart'ı hiçbir zaman başarılı olamıyordu.
"""
from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock, patch


def _bridge_restart():
    import backend.services.bridge_restart as mod
    return mod


# ---------------------------------------------------------------------------
# 1. Fabrika — ortam adına göre doğru strateji üretilir
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "runtime,expected_cls_name",
    [
        ("systemd", "SystemdBridgeRestarter"),
        ("docker", "DockerBridgeRestarter"),
        ("pm2", "Pm2BridgeRestarter"),
        ("unknown", "UnknownRuntimeBridgeRestarter"),
        ("", "UnknownRuntimeBridgeRestarter"),   # boş → detect_runtime'a düşer
    ],
)
def test_get_bridge_restarter_selects_strategy(runtime, expected_cls_name):
    mod = _bridge_restart()
    with patch.object(mod, "detect_runtime", return_value="unknown"):
        restarter = mod.get_bridge_restarter(runtime)
    assert type(restarter).__name__ == expected_cls_name


# ---------------------------------------------------------------------------
# 2. Komutlar — systemd ve pm2 doğru argümanlarla çalışır
# ---------------------------------------------------------------------------

def test_systemd_and_pm2_commands():
    mod = _bridge_restart()
    assert mod.SystemdBridgeRestarter._cmd == (
        "sudo", "-n", "systemctl", "restart", "personal-agent-bridge.service",
    )
    assert mod.Pm2BridgeRestarter._cmd == ("pm2", "restart", "99-bridge")


async def test_pm2_restart_spawns_pm2_not_systemctl():
    """PM2 ortamında `pm2 restart 99-bridge` çalışmalı, systemctl asla."""
    mod = _bridge_restart()

    mock_proc = AsyncMock()
    mock_proc.returncode = 0
    mock_proc.communicate = AsyncMock(return_value=(b"", b""))

    with patch.object(mod.asyncio, "create_subprocess_exec", return_value=mock_proc) as mock_exec:
        success, msg = await mod.Pm2BridgeRestarter().restart()

    assert success is True
    args = mock_exec.call_args.args
    assert args[:3] == ("pm2", "restart", "99-bridge")
    assert "systemctl" not in args


# ---------------------------------------------------------------------------
# 3. Docker — Bridge'in kendi POST /restart ucu çağrılır (systemctl yok)
# ---------------------------------------------------------------------------

def _mock_httpx(status_code: int = 200):
    mock_response = MagicMock()
    mock_response.status_code = status_code
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_response)
    patcher = patch("httpx.AsyncClient")
    mock_cls = patcher.start()
    mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
    mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    return patcher, mock_client


def _mock_settings():
    patcher = patch("backend.config.settings")
    s = patcher.start()
    s.claude_bridge_url = "http://99-bridge:8013"
    s.api_key.get_secret_value.return_value = "test-key"
    return patcher


async def test_docker_restart_posts_to_bridge_restart_endpoint():
    mod = _bridge_restart()
    settings_patcher = _mock_settings()
    httpx_patcher, mock_client = _mock_httpx(200)
    try:
        success, msg = await mod.DockerBridgeRestarter().restart()
    finally:
        httpx_patcher.stop()
        settings_patcher.stop()

    assert success is True
    url = mock_client.post.call_args.args[0]
    assert url == "http://99-bridge:8013/restart"
    assert mock_client.post.call_args.kwargs["headers"]["X-Api-Key"] == "test-key"


async def test_docker_restart_http_error_returns_false():
    mod = _bridge_restart()
    settings_patcher = _mock_settings()
    httpx_patcher, _ = _mock_httpx(401)
    try:
        success, msg = await mod.DockerBridgeRestarter().restart()
    finally:
        httpx_patcher.stop()
        settings_patcher.stop()

    assert success is False
    assert isinstance(msg, str) and len(msg) > 0


# ---------------------------------------------------------------------------
# 4. Bilinmeyen ortam — körlemesine komut denenmez
# ---------------------------------------------------------------------------

async def test_unknown_runtime_runs_no_command():
    mod = _bridge_restart()

    with patch.object(mod.asyncio, "create_subprocess_exec") as mock_exec:
        success, msg = await mod.UnknownRuntimeBridgeRestarter("weird").restart()

    assert success is False
    assert isinstance(msg, str) and len(msg) > 0
    mock_exec.assert_not_called()


# ---------------------------------------------------------------------------
# 5. Regresyon — Docker'da restart_bridge_service() systemctl ÇAĞIRMAZ
# ---------------------------------------------------------------------------

async def test_restart_bridge_service_in_docker_does_not_call_systemctl():
    """BUG-BR-9: Docker ortamında subprocess (sudo/systemctl) hiç spawn edilmemeli."""
    mod = _bridge_restart()
    from backend.services.bridge_monitor import restart_bridge_service

    settings_patcher = _mock_settings()
    httpx_patcher, mock_client = _mock_httpx(200)
    try:
        with patch.object(mod, "detect_runtime", return_value="docker"):
            with patch.object(mod.asyncio, "create_subprocess_exec") as mock_exec:
                success, _ = await restart_bridge_service()
    finally:
        httpx_patcher.stop()
        settings_patcher.stop()

    assert success is True
    mock_exec.assert_not_called()
    mock_client.post.assert_awaited_once()


async def test_restart_bridge_service_in_pm2_uses_pm2():
    """BUG-BR-9: PM2 ortamında `pm2 restart` komutu seçilmeli."""
    mod = _bridge_restart()
    from backend.services.bridge_monitor import restart_bridge_service

    mock_proc = AsyncMock()
    mock_proc.returncode = 0
    mock_proc.communicate = AsyncMock(return_value=(b"", b""))

    with patch.object(mod, "detect_runtime", return_value="pm2"):
        with patch.object(mod.asyncio, "create_subprocess_exec", return_value=mock_proc) as mock_exec:
            success, _ = await restart_bridge_service()

    assert success is True
    assert mock_exec.call_args.args[0] == "pm2"
