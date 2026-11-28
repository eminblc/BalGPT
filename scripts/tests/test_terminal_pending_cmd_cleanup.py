"""SEC-SKILL-P16A-005 — iptal/kilitlenen /terminal TOTP akışı saklı komutu bırakmaz.

Eskiden clear_totp() `_terminal_pending_cmd`'yi silmiyordu; tehlikeli komut için TOTP
iptal edilir ya da kilitlenirse sonraki çıplak `/terminal` komutu TOTP'siz çalıştırıyordu.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app_types import SessionState
from backend.guards.commands.terminal_cmd import TerminalCommand
from backend.guards.permission import TotpVerdict

import backend.routers._bridge_client  # noqa: F401

pytestmark = pytest.mark.asyncio

_DANGEROUS = "sudo rm -rf /tmp/x"


def _pending_session() -> SessionState:
    session = SessionState(active_context="main", awaiting_totp=False, pending_command="")
    session.set_terminal_pending(_DANGEROUS)
    session.start_totp(cmd="/terminal")
    return session


async def _bare_terminal(session: SessionState) -> AsyncMock:
    """Çıplak /terminal çalıştır; execute_command çağrılırsa mock'u döndür."""
    messenger = MagicMock()
    messenger.send_text = AsyncMock()
    run = AsyncMock()
    with patch("backend.adapters.messenger.get_messenger", return_value=messenger), \
         patch("backend.features.terminal.execute_command", run):
        await TerminalCommand().execute("905001234567", "", session)
    return run


async def test_clear_totp_drops_pending_terminal_cmd():
    session = _pending_session()
    session.clear_totp()
    assert "_terminal_pending_cmd" not in session


async def test_bare_terminal_after_cancel_runs_nothing():
    session = _pending_session()
    session.clear_totp()  # iptal sözcüğü yolu
    run = await _bare_terminal(session)
    run.assert_not_called()
    assert session.get("awaiting_terminal_cmd") is True  # komut istenir, çalışmaz


async def test_cancel_command_drops_pending_terminal_cmd():
    from backend.guards.commands.cancel_cmd import CancelCommand

    session = _pending_session()
    messenger = MagicMock()
    messenger.send_text = AsyncMock()
    with patch("backend.adapters.messenger.get_messenger", return_value=messenger):
        await CancelCommand().execute("905001234567", "", session)
    assert "_terminal_pending_cmd" not in session
    run = await _bare_terminal(session)
    run.assert_not_called()


@pytest.mark.parametrize("verdict", [TotpVerdict.REPLAY_LOCKED])
async def test_replay_lock_then_bare_terminal_runs_nothing(verdict):
    from backend.routers import _auth_flows

    session = _pending_session()
    perm = MagicMock()
    perm.verify_totp_verdict.return_value = verdict
    perm.replay_lock_remaining.return_value = 900
    messenger = AsyncMock()
    with patch("backend.routers._auth_flows.get_messenger", return_value=messenger), \
         patch("backend.store.sqlite_store.totp_get_lockout", AsyncMock(return_value=(0, None))), \
         patch("backend.routers._auth_flows.get_perm_mgr", return_value=perm), \
         patch("backend.routers._auth_flows.log_inbound"), \
         patch("backend.routers._auth_flows.log_outbound"):
        await _auth_flows.handle_totp(
            "905001234567", {"id": "m1", "type": "text", "text": {"body": "123456"}}, session
        )
    assert "_terminal_pending_cmd" not in session
    run = await _bare_terminal(session)
    run.assert_not_called()


async def test_bruteforce_lock_then_bare_terminal_runs_nothing():
    from backend.routers import _auth_flows

    session = _pending_session()
    perm = MagicMock()
    perm.verify_totp_verdict.return_value = TotpVerdict.INVALID
    messenger = AsyncMock()
    with patch("backend.routers._auth_flows.get_messenger", return_value=messenger), \
         patch("backend.store.sqlite_store.totp_get_lockout", AsyncMock(return_value=(0, None))), \
         patch("backend.store.sqlite_store.totp_record_failure",
               AsyncMock(return_value=(3, 9999999999))), \
         patch("backend.routers._auth_flows.get_perm_mgr", return_value=perm), \
         patch("backend.routers._auth_flows.log_inbound"), \
         patch("backend.routers._auth_flows.log_outbound"):
        await _auth_flows.handle_totp(
            "905001234567", {"id": "m2", "type": "text", "text": {"body": "000000"}}, session
        )
    assert "_terminal_pending_cmd" not in session
    run = await _bare_terminal(session)
    run.assert_not_called()


async def test_successful_totp_still_runs_pending_command():
    """Normal akış bozulmamalı: TOTP OK → saklı komut bir kez çalışır."""
    from backend.routers import _auth_flows

    session = _pending_session()
    perm = MagicMock()
    perm.verify_totp_verdict.return_value = TotpVerdict.OK
    messenger = AsyncMock()
    run = AsyncMock()
    with patch("backend.routers._auth_flows.get_messenger", return_value=messenger), \
         patch("backend.adapters.messenger.get_messenger", return_value=messenger), \
         patch("backend.store.sqlite_store.totp_get_lockout", AsyncMock(return_value=(0, None))), \
         patch("backend.store.sqlite_store.totp_reset_lockout", AsyncMock()), \
         patch("backend.routers._auth_flows.get_perm_mgr", return_value=perm), \
         patch("backend.features.terminal.execute_command", run), \
         patch("backend.routers._auth_flows.log_inbound"), \
         patch("backend.routers._auth_flows.log_outbound"):
        await _auth_flows.handle_totp(
            "905001234567", {"id": "m3", "type": "text", "text": {"body": "123456"}}, session
        )
    run.assert_awaited_once()
    assert run.call_args[0][0] == _DANGEROUS
