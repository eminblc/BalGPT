"""PUBGATE-CONFIRM-1 — /public-off OWNER_CONFIRM akışı testleri.

/public-off kill-switch'i TOTP istememeli: TOTP brute-force kilidi acil
kapatmayı engellememeli (2026-07-13 olayı). Yalnızca owner + evet/hayır
onayı yeterli. /public-on ve /public-extend OWNER_TOTP kalmaya devam eder.
"""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from backend.app_types import SessionState
from backend.guards.permission import Perm


# ── Yardımcılar ───────────────────────────────────────────────────

def _make_session(**kwargs) -> SessionState:
    defaults = dict(
        active_context="main",
        awaiting_totp=False,
        awaiting_math_challenge=False,
        awaiting_guardrail_confirm=False,
        awaiting_confirm_command=False,
        pending_command="",
        menu_page=0,
    )
    defaults.update(kwargs)
    return SessionState(**defaults)


def _mock_lock_mgr():
    mock_lock = MagicMock()
    mock_lock.__aenter__ = AsyncMock(return_value=None)
    mock_lock.__aexit__ = AsyncMock(return_value=False)
    mgr = MagicMock()
    mgr.lock.return_value = mock_lock
    return mgr


# ── Perm seviyeleri ───────────────────────────────────────────────

def test_public_off_is_owner_confirm():
    """/public-off TOTP'suz onay ister (kill-switch fail-safe)."""
    from backend.guards.commands.public_gate_cmd import PublicGateOffCommand
    assert PublicGateOffCommand.perm == Perm.OWNER_CONFIRM


def test_public_on_and_extend_still_require_totp():
    """Kapıyı açan/uzatan komutlar OWNER_TOTP kalmalı (fail-open yön)."""
    from backend.guards.commands.public_gate_cmd import (
        PublicGateExtendCommand,
        PublicGateOnCommand,
    )
    assert PublicGateOnCommand.perm == Perm.OWNER_TOTP
    assert PublicGateExtendCommand.perm == Perm.OWNER_TOTP


def test_owner_confirm_enum_value():
    assert Perm.OWNER_CONFIRM.value == "owner_confirm"


# ── SessionState state yönetimi ───────────────────────────────────

def test_start_confirm_command_sets_state():
    session = _make_session()
    session.start_confirm_command("/public-off")
    assert session.get("awaiting_confirm_command") is True
    assert session.get("pending_command") == "/public-off"


def test_clear_confirm_command_resets_state():
    session = _make_session()
    session.start_confirm_command("/public-off")
    session.clear_confirm_command()
    assert session.get("awaiting_confirm_command") is False
    assert session.get("pending_command") is None


def test_registry_includes_confirm_key():
    from backend.routers._auth_dispatcher import _AUTH_FLOW_REGISTRY
    assert "awaiting_confirm_command" in _AUTH_FLOW_REGISTRY


# ── _handle_command_confirm handler ───────────────────────────────

@pytest.mark.asyncio
async def test_confirm_yes_executes_pending_command():
    """'evet' → registry'deki komut TOTP'suz çalıştırılır."""
    from backend.routers._auth_dispatcher import _handle_command_confirm

    session = _make_session()
    session.start_confirm_command("/public-off")

    fake_cmd = MagicMock()
    fake_cmd.execute = AsyncMock()
    mock_registry = MagicMock()
    mock_registry.get.return_value = fake_cmd
    mock_msg = AsyncMock()

    with patch("backend.routers._auth_dispatcher.get_session_mgr",
               return_value=_mock_lock_mgr()), \
         patch("backend.guards.commands.registry", mock_registry), \
         patch("backend.routers._auth_dispatcher.log_outbound"):
        await _handle_command_confirm(
            "905001234567", "evet", "text", "msg-001", session, mock_msg
        )

    mock_registry.get.assert_called_once_with("/public-off")
    fake_cmd.execute.assert_awaited_once()
    # execute(sender, arg, session)
    args = fake_cmd.execute.call_args[0]
    assert args[0] == "905001234567"
    assert args[1] == ""
    assert session.get("awaiting_confirm_command") is False


@pytest.mark.asyncio
async def test_confirm_no_cancels():
    """'hayır' → state temizlenir, komut çalışmaz."""
    from backend.routers._auth_dispatcher import _handle_command_confirm

    session = _make_session()
    session.start_confirm_command("/public-off")
    mock_msg = AsyncMock()

    with patch("backend.routers._auth_dispatcher.get_session_mgr",
               return_value=_mock_lock_mgr()), \
         patch("backend.routers._auth_dispatcher.log_outbound"):
        await _handle_command_confirm(
            "905001234567", "hayır", "text", "msg-001", session, mock_msg
        )

    assert session.get("awaiting_confirm_command") is False
    assert session.get("pending_command") is None
    mock_msg.send_text.assert_awaited_once()
    assert "iptal" in mock_msg.send_text.call_args[0][1].lower()


@pytest.mark.asyncio
async def test_confirm_cancel_word_cancels():
    """/cancel → state temizlenir."""
    from backend.routers._auth_dispatcher import _handle_command_confirm

    session = _make_session()
    session.start_confirm_command("/public-off")
    mock_msg = AsyncMock()

    with patch("backend.routers._auth_dispatcher.get_session_mgr",
               return_value=_mock_lock_mgr()), \
         patch("backend.routers._auth_dispatcher.log_outbound"):
        await _handle_command_confirm(
            "905001234567", "/cancel", "text", "msg-001", session, mock_msg
        )

    assert session.get("awaiting_confirm_command") is False
    mock_msg.send_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirm_ambiguous_reprompts():
    """Belirsiz yanıt → evet/hayır tekrar sorulur, state korunur."""
    from backend.routers._auth_dispatcher import _handle_command_confirm

    session = _make_session()
    session.start_confirm_command("/public-off")
    mock_msg = AsyncMock()

    with patch("backend.routers._auth_dispatcher.get_session_mgr",
               return_value=_mock_lock_mgr()), \
         patch("backend.routers._auth_dispatcher.log_outbound"):
        await _handle_command_confirm(
            "905001234567", "belki", "text", "msg-001", session, mock_msg
        )

    assert session.get("awaiting_confirm_command") is True
    assert session.get("pending_command") == "/public-off"
    mock_msg.send_text.assert_awaited_once()
    sent = mock_msg.send_text.call_args[0][1].lower()
    assert "evet" in sent


# ── PublicGateOffCommand.execute — TOTP'suz kapı kapatma ──────────

@pytest.mark.asyncio
async def test_public_off_execute_closes_gate_without_totp():
    """execute() doğrudan kapıyı kapatır: TOTP doğrulaması yok."""
    from backend.guards.commands.public_gate_cmd import PublicGateOffCommand

    session = _make_session()
    mock_msg = AsyncMock()
    mock_set_gate = MagicMock()
    mock_setting_set = AsyncMock()

    with patch("backend.adapters.messenger.get_messenger", return_value=mock_msg), \
         patch("backend.guards.runtime_state.set_public_gate_open", mock_set_gate), \
         patch("backend.guards.runtime_state.pop_active_remote_sockets", return_value=[]), \
         patch("backend.store.repositories.settings_repo.user_setting_set", mock_setting_set):
        await PublicGateOffCommand().execute("905001234567", "", session)

    mock_set_gate.assert_called_once_with(False)
    mock_setting_set.assert_awaited_once()
    assert mock_setting_set.call_args[0][1:] == ("public_gate_open", "0")
    mock_msg.send_text.assert_awaited_once()
