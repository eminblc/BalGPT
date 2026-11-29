"""`/remote/api/terminals` REST API — TOTP-once + create/list/rename/kill (RWEB-TERM-2).

`PtySessionManager` (RWEB-TERM-1) mock'lanır; burada yalnızca router katmanının
TOTP-once bayrağı ve HTTP sözleşmesi (428/401/404/201) test edilir.
"""
import json
import uuid

import pytest
from fastapi import HTTPException
from unittest.mock import AsyncMock, MagicMock, patch

from backend.guards import runtime_state
from backend.guards.permission import TotpVerdict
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
    guard.verify_totp_verdict = MagicMock(
        return_value=TotpVerdict.OK if totp_ok else TotpVerdict.INVALID,
    )
    return guard


def _fake_request(ip: str = "203.0.113.1"):
    request = MagicMock()
    request.headers = {"cf-connecting-ip": ip}
    request.client = MagicMock(host=ip)
    return request


def _patch_ban_primitives(get_return=(0, 0.0)):
    """BUG-BE-003: `create_terminal` artık login akışındaki escalating lockout
    primitiflerini (`remote_ban_get`/`remote_ban_record_failure`/`remote_ban_reset`)
    kullanıyor — gerçek DB'ye dokunmamak için mock'lanır."""
    return (
        patch("backend.store.sqlite_store.remote_ban_get", AsyncMock(return_value=get_return)),
        patch("backend.store.sqlite_store.remote_ban_record_failure", AsyncMock(return_value=(1, 0.0))),
        patch("backend.store.sqlite_store.remote_ban_reset", AsyncMock(return_value=None)),
    )


@pytest.mark.asyncio
async def test_create_terminal_requires_totp_first_time():
    session_id = _fresh_session_id()
    payload = _CreateTerminalRequest(title="t1", totp=None)
    p_get, p_fail, p_reset = _patch_ban_primitives()

    with p_get, p_fail, p_reset:
        resp = await create_terminal(payload, _fake_request(), session_id=session_id)

    assert resp.status_code == 428
    assert not runtime_state.is_terminal_totp_verified(session_id)


@pytest.mark.asyncio
async def test_create_terminal_records_failure_on_wrong_totp():
    """BUG-BE-003: yanlış TOTP denemesi `remote_ban_record_failure` ile IP bazlı sayaca işlenir."""
    session_id = _fresh_session_id()
    payload = _CreateTerminalRequest(title="t1", totp="000000")
    guard = _mock_guard(totp_ok=False)
    p_get, p_fail, p_reset = _patch_ban_primitives()

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard), \
         p_get as mock_get, p_fail as mock_fail, p_reset as mock_reset:
        resp = await create_terminal(payload, _fake_request("198.51.100.9"), session_id=session_id)

    assert resp.status_code == 401
    mock_get.assert_awaited_once_with("pty_totp:198.51.100.9")
    mock_fail.assert_awaited_once_with("pty_totp:198.51.100.9")
    mock_reset.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_terminal_replayed_totp_does_not_record_ban_failure():
    """SEC-REMOTE-TOTP-REPLAY-1: tüketilmiş kod 401 döner ama IP ban sayacına yazılmaz."""
    session_id = _fresh_session_id()
    payload = _CreateTerminalRequest(title="t1", totp="123456")
    guard = MagicMock()
    guard.verify_totp_verdict = MagicMock(return_value=TotpVerdict.REPLAY)
    p_get, p_fail, p_reset = _patch_ban_primitives()

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard), \
         p_get, p_fail as mock_fail, p_reset as mock_reset:
        resp = await create_terminal(payload, _fake_request("198.51.100.9"), session_id=session_id)

    assert resp.status_code == 401
    assert json.loads(resp.body) == {"totp_required": True, "error": "totp_replay"}
    assert not runtime_state.is_terminal_totp_verified(session_id)
    mock_fail.assert_not_awaited()
    mock_reset.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_terminal_banned_ip_returns_403_without_verifying_totp():
    """BUG-BE-003: aktif ban varsa TOTP hiç doğrulanmadan 403 döner (brute-force kilidi)."""
    session_id = _fresh_session_id()
    payload = _CreateTerminalRequest(title="t1", totp="123456")
    guard = _mock_guard(totp_ok=True)
    p_get, p_fail, p_reset = _patch_ban_primitives(get_return=(3, 9999999999.0))

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard), \
         p_get, p_fail as mock_fail, p_reset as mock_reset:
        resp = await create_terminal(payload, _fake_request("198.51.100.9"), session_id=session_id)

    assert resp.status_code == 403
    assert not runtime_state.is_terminal_totp_verified(session_id)
    guard.verify_totp_verdict.assert_not_called()
    mock_fail.assert_not_awaited()
    mock_reset.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_terminal_wrong_totp_returns_401_and_does_not_mark_verified():
    session_id = _fresh_session_id()
    payload = _CreateTerminalRequest(title="t1", totp="000000")
    guard = _mock_guard(totp_ok=False)
    p_get, p_fail, p_reset = _patch_ban_primitives()

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard), \
         p_get, p_fail, p_reset:
        resp = await create_terminal(payload, _fake_request(), session_id=session_id)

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
    p_get, p_fail, p_reset = _patch_ban_primitives()

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard), \
         patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager), \
         p_get, p_fail, p_reset:
        resp = await create_terminal(payload, _fake_request(), session_id=session_id)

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
        resp = await create_terminal(payload, _fake_request(), session_id=session_id)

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
        resp = await create_terminal(payload, _fake_request(), session_id=session_id)

    assert resp.status_code == 429


@pytest.mark.asyncio
async def test_list_terminals_returns_manager_list_for_verified_session():
    session_id = _fresh_session_id()
    runtime_state.mark_terminal_totp_verified(session_id)
    manager = MagicMock()
    manager.list = MagicMock(return_value=[{"term_id": "x"}])

    with patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager):
        resp = await list_terminals(session_id=session_id)

    assert resp.status_code == 200
    assert json.loads(resp.body) == {"terminals": [{"term_id": "x"}]}


@pytest.mark.asyncio
async def test_list_terminals_hides_terminals_from_totp_unverified_session():
    """RWEB-TERM-SEC-1: TOTP geçmemiş oturum çalışan terminalleri/`term_id`leri sayamamalı."""
    manager = MagicMock()
    manager.list = MagicMock(return_value=[{"term_id": "gizli"}])

    with patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager):
        resp = await list_terminals(session_id=_fresh_session_id())

    assert resp.status_code == 200
    assert json.loads(resp.body) == {"terminals": [], "totp_required": True}
    manager.list.assert_not_called()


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
