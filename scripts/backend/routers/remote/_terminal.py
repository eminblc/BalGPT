"""`/remote/terminal` WS kanalı — xterm.js frontend'i `features/terminal.py`'ye bağlar (REMOTE-6).

RWEB-REFAC-1: `remote_client_router.py`'den ayrıştırıldı (SRP); davranış aynı.
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect

from ...guards import get_remote_auth_guard
from ...guards.runtime_state import (
    register_remote_socket,
    touch_public_gate_activity,
    unregister_remote_socket,
)
from .._cf_guard import cf_guard_ws
from .._remote_rate_limit_guard import remote_rate_limit_guard_ws
from ._shared import _SESSION_COOKIE_NAME

logger = logging.getLogger(__name__)
# REMOTE-6: `/remote/terminal` komut denetim kaydı — ayrı dosya (outputs/logs/remote_audit.log)
_remote_audit_logger = logging.getLogger("backend.routers.remote_terminal_audit")

router = APIRouter(prefix="/remote")


@router.websocket("/terminal", dependencies=[Depends(remote_rate_limit_guard_ws), Depends(cf_guard_ws)])
async def terminal_ws(websocket: WebSocket) -> None:
    """Web terminal WS kanalı — xterm.js frontend'i `features/terminal.py`'ye bağlar (REMOTE-6).

    Protokol — JSON satırları:
      İstemci → sunucu: `{"cmd": "<komut>"}`; tehlikeli komut sonrası bekleyen
                         TOTP adımında `{"totp": "<6 haneli kod>"}`.
      Sunucu → istemci:
        `{"type": "output", "text": ..., "returncode": int, "timed_out": bool}`
        `{"type": "totp_required", "cmd_preview": "..."}`
        `{"type": "totp_result", "ok": bool}`

    Güvenlik: `/remote/ws` ile aynı session-cookie doğrulaması kullanılır.
    GUARDRAILS tehlikeli komut kontrolü (`features.terminal.is_dangerous`)
    korunur, ancak TOTP yalnızca bağlantı açıldıktan sonraki İLK tehlikeli
    komutta istenir — bir kez doğrulandıktan sonra o WS bağlantısı boyunca
    (`totp_verified`, bağlantıya özel state) tekrar sorulmaz. Yeni bir
    bağlantı (terminali yeniden açmak) durumu sıfırlar. Önceki tasarım her
    tehlikeli komutta yeniden soruyordu — `git`/`python`/`docker` gibi çok
    sık kullanılan komutlar dahi "tehlikeli" sayıldığından bu, gerçek bir
    terminal oturumunda sürekli TOTP istemine yol açıyordu (kullanıcı
    şikayeti üzerine değiştirildi).
    """
    guard = get_remote_auth_guard()
    token = websocket.cookies.get(_SESSION_COOKIE_NAME)
    if not token or guard.sessions.verify(token) is None:
        await websocket.close(code=4401)
        return

    await websocket.accept()
    register_remote_socket(websocket, "terminal")
    pending_cmd: str | None = None
    totp_verified = False
    try:
        while True:
            raw = await websocket.receive_text()
            touch_public_gate_activity()
            try:
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    payload = {}
            except ValueError:
                payload = {"cmd": raw}

            if pending_cmd is not None:
                code = str(payload.get("totp") or payload.get("cmd") or "").strip()
                cmd = pending_cmd
                pending_cmd = None
                if guard.verify_totp(code):
                    totp_verified = True
                    await websocket.send_json({"type": "totp_result", "ok": True})
                    await _run_remote_terminal_cmd(websocket, cmd, dangerous=True)
                else:
                    logger.warning(
                        "remote_client_router: /remote/terminal TOTP doğrulaması başarısız"
                    )
                    await websocket.send_json({"type": "totp_result", "ok": False})
                continue

            cmd = str(payload.get("cmd", "")).strip()
            if not cmd:
                continue

            from ...features.terminal import is_dangerous
            dangerous = is_dangerous(cmd)
            if dangerous and not totp_verified:
                pending_cmd = cmd
                logger.warning(
                    "remote_client_router: /remote/terminal tehlikeli komut — TOTP istendi: %r",
                    cmd[:80],
                )
                await websocket.send_json({"type": "totp_required", "cmd_preview": cmd[:200]})
                continue

            await _run_remote_terminal_cmd(websocket, cmd, dangerous=dangerous)
    except WebSocketDisconnect:
        logger.info("remote_client_router: /remote/terminal WS bağlantısı kapandı")
    finally:
        unregister_remote_socket(websocket)


async def _run_remote_terminal_cmd(websocket: WebSocket, cmd: str, *, dangerous: bool) -> None:
    """Komutu `features/terminal.execute_command` ile çalıştırır, sonucu WS'ye gönderir ve audit loga yazar."""
    from ...constants import TERMINAL_CMD_TIMEOUT
    from ...features.terminal import execute_command

    result = await execute_command(cmd, timeout=TERMINAL_CMD_TIMEOUT)
    await websocket.send_json({
        "type": "output",
        "text": result.stdout,
        "returncode": result.returncode,
        "timed_out": result.timed_out,
    })
    _remote_audit_logger.info(
        "remote_terminal: cmd=%r dangerous=%s returncode=%s timed_out=%s cwd=%r",
        cmd[:300], dangerous, result.returncode, result.timed_out, result.cwd,
    )
