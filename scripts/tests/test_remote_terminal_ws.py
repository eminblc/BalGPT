"""`/remote/terminal/ws/{term_id}` — kalıcı çoklu PTY WS kanalı testleri (RWEB-TERM-3).

Eski tek-komutluk `/remote/terminal` WS kanalı (`terminal_ws`, REMOTE-6) frontend
geçişiyle (sekmeli xterm.js — `static/remote/app/js/views/terminal.js`) birlikte
kaldırıldı; bu dosya artık RWEB-TERM-2'nin kalıcı PTY tabanlı WS protokolünü
(`terminal_pty_ws`) test eder: session-cookie doğrulama, bilinmeyen term_id,
attach anında scrollback gönderimi + exit yayını, ve istemciden gelen
stdin/resize mesajlarının `PtySessionManager`'a iletilmesi.
"""
import asyncio
import json

import pytest
from fastapi import WebSocketDisconnect
from unittest.mock import AsyncMock, MagicMock, patch

from backend.features.pty_sessions import PtyExit
from backend.routers.remote._terminal import (
    _pty_ws_pump_output,
    _pty_ws_recv_loop,
    terminal_pty_ws,
)


def _mock_websocket(incoming: list[str], *, cookie: str | None = "faketoken"):
    ws = MagicMock()
    ws.cookies = {"remote_session": cookie} if cookie else {}
    ws.accept = AsyncMock()
    ws.close = AsyncMock()
    ws.send_json = AsyncMock()
    ws.receive_text = AsyncMock(side_effect=[*incoming, WebSocketDisconnect()])
    return ws


def _mock_guard(*, session_valid: bool = True, session_id: str = "owner"):
    guard = MagicMock()
    guard.sessions.verify = MagicMock(
        return_value=(session_id, 0.0, 0.0) if session_valid else None
    )
    return guard


def _totp_verified(verified: bool = True):
    """RWEB-TERM-SEC-1: attach artık PTY TOTP-once bayrağına da bakıyor."""
    return patch(
        "backend.routers.remote._terminal.is_terminal_totp_verified",
        return_value=verified,
    )


@pytest.mark.asyncio
async def test_invalid_session_cookie_closes_connection():
    ws = _mock_websocket([], cookie=None)
    guard = _mock_guard(session_valid=False)

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard):
        await terminal_pty_ws(ws, "abc123")

    ws.close.assert_awaited_once_with(code=4401)
    ws.accept.assert_not_awaited()


@pytest.mark.asyncio
async def test_totp_unverified_session_cannot_attach():
    """RWEB-TERM-SEC-1: geçerli cookie tek başına yetmez — attach da TOTP-once kapısında."""
    ws = _mock_websocket([])
    guard = _mock_guard()
    manager = MagicMock()
    manager.attach = MagicMock()

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard), \
         patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager), \
         _totp_verified(False):
        await terminal_pty_ws(ws, "abc123")

    ws.close.assert_awaited_once_with(code=4403)
    ws.accept.assert_not_awaited()
    manager.attach.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_term_id_closes_with_4404():
    ws = _mock_websocket([])
    guard = _mock_guard()
    manager = MagicMock()
    manager.attach = MagicMock(return_value=None)

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard), \
         patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager), \
         _totp_verified():
        await terminal_pty_ws(ws, "missing")

    ws.close.assert_awaited_once_with(code=4404)
    ws.accept.assert_not_awaited()


@pytest.mark.asyncio
async def test_attach_sends_scrollback_and_detaches_on_disconnect():
    # Boş kuyruk -> pump_task gerçekten askıya alınır (queue.get() bloklar),
    # bu yüzden recv_task'ın hemen fırlattığı WebSocketDisconnect FIRST_COMPLETED
    # olur ve pump_task iptal edilir — race koşulu yok.
    ws = _mock_websocket([])
    guard = _mock_guard()
    queue: asyncio.Queue = asyncio.Queue()
    manager = MagicMock()
    manager.attach = MagicMock(return_value=(b"onceki cikti", queue))
    manager.detach = MagicMock()

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard), \
         patch("backend.routers.remote._terminal.get_pty_manager", return_value=manager), \
         _totp_verified():
        await terminal_pty_ws(ws, "abc123")

    ws.accept.assert_awaited_once()
    ws.send_json.assert_awaited_once_with({"type": "scrollback", "data": "onceki cikti"})
    manager.detach.assert_called_once_with("abc123", queue)


@pytest.mark.asyncio
async def test_pty_ws_pump_output_sends_output_then_exit():
    queue: asyncio.Queue = asyncio.Queue()
    await queue.put(b"hello")
    await queue.put(PtyExit(5))
    ws = MagicMock()
    ws.send_json = AsyncMock()

    await _pty_ws_pump_output(ws, queue)

    assert ws.send_json.await_args_list[0].args[0] == {"type": "output", "data": "hello"}
    assert ws.send_json.await_args_list[1].args[0] == {"type": "exit", "code": 5}


@pytest.mark.asyncio
async def test_pty_ws_recv_loop_forwards_stdin_and_resize_to_manager():
    ws = _mock_websocket([
        json.dumps({"type": "stdin", "data": "ls\n"}),
        json.dumps({"type": "resize", "cols": 80, "rows": 24}),
    ])
    manager = MagicMock()
    manager.write_stdin = AsyncMock()
    manager.resize = AsyncMock()

    with pytest.raises(WebSocketDisconnect):
        await _pty_ws_recv_loop(ws, manager, "abc123")

    manager.write_stdin.assert_awaited_once_with("abc123", "ls\n")
    manager.resize.assert_awaited_once_with("abc123", 80, 24)


@pytest.mark.asyncio
async def test_pty_ws_recv_loop_ignores_invalid_json_and_unknown_type():
    ws = _mock_websocket([
        "not-json",
        json.dumps({"type": "unknown"}),
    ])
    manager = MagicMock()
    manager.write_stdin = AsyncMock()
    manager.resize = AsyncMock()

    with pytest.raises(WebSocketDisconnect):
        await _pty_ws_recv_loop(ws, manager, "abc123")

    manager.write_stdin.assert_not_awaited()
    manager.resize.assert_not_awaited()
