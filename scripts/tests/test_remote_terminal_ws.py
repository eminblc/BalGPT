"""`/remote/terminal` WS — oturum-bazlı TOTP testleri.

Önceden her tehlikeli komutta yeniden TOTP isteniyordu (WhatsApp `/terminal`
komutuyla aynı per-command tasarım). Gerçek bir terminal oturumunda git/
python/docker gibi çok sık kullanılan komutlar da "tehlikeli" sayıldığından
bu, sürekli TOTP istemine yol açıyordu (kullanıcı şikayeti). Artık TOTP
yalnızca bağlantı açıldıktan sonraki İLK tehlikeli komutta istenir; bir kez
doğrulanınca o WS bağlantısı boyunca tekrar sorulmaz.
"""
import json

import pytest
from fastapi import WebSocketDisconnect
from unittest.mock import AsyncMock, MagicMock, patch

from backend.routers.remote._terminal import terminal_ws


def _mock_websocket(incoming: list[str]):
    ws = MagicMock()
    ws.cookies = {"remote_session": "faketoken"}
    ws.accept = AsyncMock()
    ws.send_json = AsyncMock()
    ws.receive_text = AsyncMock(side_effect=[*incoming, WebSocketDisconnect()])
    return ws


def _mock_guard(*, session_valid: bool = True, totp_ok: bool = True):
    guard = MagicMock()
    guard.sessions.verify = MagicMock(return_value=("owner",) if session_valid else None)
    guard.verify_totp = MagicMock(return_value=totp_ok)
    return guard


@pytest.mark.asyncio
async def test_totp_verified_once_not_reasked_for_second_dangerous_command():
    ws = _mock_websocket([
        json.dumps({"cmd": "git status"}),      # tehlikeli (ilk token 'git') → TOTP istenir
        json.dumps({"totp": "123456"}),          # doğru kod → doğrulanır, komut çalışır
        json.dumps({"cmd": "git log"}),          # yine tehlikeli AMA totp_verified=True → sorulmamalı
    ])
    guard = _mock_guard(totp_ok=True)
    fake_result = MagicMock(stdout="ok", returncode=0, timed_out=False, cwd="/")

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard), \
         patch("backend.features.terminal.is_dangerous", return_value=True), \
         patch("backend.features.terminal.execute_command", AsyncMock(return_value=fake_result)):
        await terminal_ws(ws)

    sent_types = [c.args[0]["type"] for c in ws.send_json.await_args_list]
    # 1. tehlikeli komut → totp_required; TOTP doğru → totp_result(ok) + output; 2. tehlikeli komut → DOĞRUDAN output (tekrar totp_required YOK)
    assert sent_types == ["totp_required", "totp_result", "output", "output"]


@pytest.mark.asyncio
async def test_wrong_totp_does_not_mark_session_verified():
    ws = _mock_websocket([
        json.dumps({"cmd": "rm -rf /tmp/x"}),
        json.dumps({"totp": "000000"}),           # yanlış kod
        json.dumps({"cmd": "rm -rf /tmp/y"}),     # totp_verified hâlâ False → yeniden sorulmalı
    ])
    guard = _mock_guard(totp_ok=False)

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard), \
         patch("backend.features.terminal.is_dangerous", return_value=True):
        await terminal_ws(ws)

    sent_types = [c.args[0]["type"] for c in ws.send_json.await_args_list]
    assert sent_types == ["totp_required", "totp_result", "totp_required"]
    assert ws.send_json.await_args_list[1].args[0]["ok"] is False


@pytest.mark.asyncio
async def test_non_dangerous_command_never_prompts_totp():
    ws = _mock_websocket([json.dumps({"cmd": "ls"})])
    guard = _mock_guard()
    fake_result = MagicMock(stdout="a b c", returncode=0, timed_out=False, cwd="/")

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard), \
         patch("backend.features.terminal.is_dangerous", return_value=False), \
         patch("backend.features.terminal.execute_command", AsyncMock(return_value=fake_result)):
        await terminal_ws(ws)

    sent_types = [c.args[0]["type"] for c in ws.send_json.await_args_list]
    assert sent_types == ["output"]


@pytest.mark.asyncio
async def test_invalid_session_cookie_closes_connection():
    ws = MagicMock()
    ws.cookies = {}
    ws.close = AsyncMock()
    guard = _mock_guard(session_valid=False)

    with patch("backend.routers.remote._terminal.get_remote_auth_guard", return_value=guard):
        await terminal_ws(ws)

    ws.close.assert_awaited_once_with(code=4401)
