"""`/remote/api/terminals` REST API — TOTP-once + create/list/rename/kill (RWEB-TERM-2).

`PtySessionManager` (RWEB-TERM-1) mock'lanır; burada yalnızca router katmanının
TOTP-once bayrağı ve HTTP sözleşmesi (428/401/404/201) test edilir.
"""
import uuid

import pytest
from fastapi import HTTPException
from unittest.mock import AsyncMock, MagicMock, patch

from backend.guards import runtime_state
from backend.routers.remote._terminal import (
    _CreateTerminalRequest,
    _RenameTerminalRequest,
    create_terminal,
    delete_terminal,
    list_terminals,
    rename_terminal,
)


def _fresh_session_id() -> str:
    """Her testte izole bir session_id — modül-seviyesi `_terminal_totp_verified_sessions`
    set'i testler arası paylaşıldığından çakışmayı önler."""
    return uuid.uuid4().hex


def _mock_guard(*, totp_ok: bool = True):
    guard = MagicMock()
    guard.verify_totp = MagicMock(return_value=totp_ok)
    return guard


@pytest.mark.asyncio
async def test_create_terminal_requires_totp_first_time():
    session_id = _fresh_session_id()
    payload = _CreateTerminalRequest(title="t1", totp=None)

    resp = await create_terminal(payload, session_id=session_id)

    assert resp.status_code == 428
    assert not runtime_state.is_terminal_totp_verified(session_id)


@pytest.mark.asyncio
async def test_create_terminal_wrong_totp_returns_401_and_does_not_mark_verified():
    session_id = _fresh_session_id()
    payload = _CreateTerminalRequest(title="t1", totp="000000")
    guard = _mock_guard(totp_ok=False)

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard):
        resp = await create_terminal(payload, session_id=session_id)

    assert resp.status_code == 401
    assert not runtime_state.is_terminal_totp_verified(session_id)


@pytest.mark.asyncio
async def test_create_terminal_success_marks_session_verified_and_returns_term_id():
    session_id = _fresh_session_id()
    payload = _CreateTerminalRequest(title="t1", totp="123456")
    guard = _mock_guard(totp_ok=True)

    fake_session = MagicMock(term_id="abc123def456")
    manager = MagicMock()
    manager.create = AsyncMock(return_value=fake_session)

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard), \
         patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager):
        resp = await create_terminal(payload, session_id=session_id)

    assert resp.status_code == 201
    assert runtime_state.is_terminal_totp_verified(session_id)
    manager.create.assert_awaited_once_with(title="t1")


@pytest.mark.asyncio
async def test_create_terminal_second_call_same_session_skips_totp():
    session_id = _fresh_session_id()
    runtime_state.mark_terminal_totp_verified(session_id)
    payload = _CreateTerminalRequest(title="t2", totp=None)

    fake_session = MagicMock(term_id="second")
    manager = MagicMock()
    manager.create = AsyncMock(return_value=fake_session)

    with patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager):
        resp = await create_terminal(payload, session_id=session_id)

    assert resp.status_code == 201
    manager.create.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_terminal_max_sessions_returns_429():
    session_id = _fresh_session_id()
    runtime_state.mark_terminal_totp_verified(session_id)
    payload = _CreateTerminalRequest(title=None, totp=None)

    manager = MagicMock()
    manager.create = AsyncMock(side_effect=RuntimeError("Maksimum PTY terminal oturumu sayısına ulaşıldı"))

    with patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager):
        resp = await create_terminal(payload, session_id=session_id)

    assert resp.status_code == 429


@pytest.mark.asyncio
async def test_list_terminals_returns_manager_list():
    manager = MagicMock()
    manager.list = MagicMock(return_value=[{"term_id": "x"}])

    with patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager):
        resp = await list_terminals(session_id=_fresh_session_id())

    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_rename_terminal_not_found_raises_404():
    manager = MagicMock()
    manager.rename = AsyncMock(return_value=False)

    with patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager):
        with pytest.raises(HTTPException) as exc_info:
            await rename_terminal(
                "missing", _RenameTerminalRequest(title="x"), session_id=_fresh_session_id(),
            )

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_delete_terminal_not_found_raises_404():
    manager = MagicMock()
    manager.kill = AsyncMock(return_value=False)

    with patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager):
        with pytest.raises(HTTPException) as exc_info:
            await delete_terminal("missing", session_id=_fresh_session_id())

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_delete_terminal_success():
    manager = MagicMock()
    manager.kill = AsyncMock(return_value=True)

    with patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager):
        resp = await delete_terminal("abc", session_id=_fresh_session_id())

    assert resp.status_code == 200
