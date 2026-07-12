"""`/remote/terminal` WS kanalı — xterm.js frontend'i `features/terminal.py`'ye bağlar (REMOTE-6).

RWEB-REFAC-1: `remote_client_router.py`'den ayrıştırıldı (SRP); davranış aynı.

RWEB-TERM-2: Bu dosyaya ayrıca kalıcı çoklu PTY terminal API'si eklendi
(`features/pty_sessions.py::PtySessionManager`, RWEB-TERM-1 bağımlılığı):
  - `GET/POST/PATCH/DELETE /remote/api/terminals[/{term_id}]` — oturum
    listeleme/oluşturma/yeniden adlandırma/kapatma.
  - `WS /remote/terminal/ws/{term_id}` — stdin/resize/output/scrollback/exit.
Eski tek-komutluk `/remote/terminal` WS kanalı (`terminal_ws`, REMOTE-6)
frontend geçişi (RWEB-TERM-3) tamamlanana kadar değişmeden korunur.
"""
from __future__ import annotations

import asyncio
import json
import logging

from fastapi import (
    APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ...features.pty_sessions import PtyExit, get_pty_manager
from ...guards import get_remote_auth_guard
from ...guards.runtime_state import (
    is_terminal_totp_verified,
    mark_terminal_totp_verified,
    register_remote_socket,
    touch_public_gate_activity,
    unregister_remote_socket,
)
from .._cf_guard import cf_guard_ws
from .._remote_rate_limit_guard import remote_rate_limit_guard_ws
from ._shared import _HTTP_GUARDS, _SESSION_COOKIE_NAME, _require_remote_session_id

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


# ── RWEB-TERM-2: kalıcı çoklu PTY terminal REST API ──────────────────────────

class _CreateTerminalRequest(BaseModel):
    title: str | None = None
    totp: str | None = None


class _RenameTerminalRequest(BaseModel):
    title: str


@router.get("/api/terminals", dependencies=_HTTP_GUARDS)
async def list_terminals(session_id: str = Depends(_require_remote_session_id)) -> JSONResponse:
    """Açık PTY terminal oturumlarını listeler."""
    return JSONResponse({"terminals": get_pty_manager().list()})


@router.post("/api/terminals", dependencies=_HTTP_GUARDS)
async def create_terminal(
    payload: _CreateTerminalRequest,
    session_id: str = Depends(_require_remote_session_id),
) -> JSONResponse:
    """Yeni PTY terminal oturumu açar — TOTP-once (RWEB-TERM-2).

    Bu remote-session'da daha önce doğrulama yapılmadıysa `totp` alanı boşken
    `428 {totp_required:true}` döner; istemci aynı isteği `totp` doldurarak
    tekrarlar. Doğrulama başarılı olursa `session_id` için bayrak set edilir
    ve aynı oturumdaki sonraki `create` çağrıları TOTP istemez.
    """
    if not is_terminal_totp_verified(session_id):
        if not payload.totp:
            return JSONResponse({"totp_required": True}, status_code=428)
        guard = get_remote_auth_guard()
        if not guard.verify_totp(payload.totp):
            logger.warning("remote_terminal: PTY terminal açma TOTP doğrulaması başarısız")
            return JSONResponse({"totp_required": True, "error": "invalid_totp"}, status_code=401)
        mark_terminal_totp_verified(session_id)
        _remote_audit_logger.info("pty_totp_verified: session_id=%r", session_id)

    try:
        session = await get_pty_manager().create(title=payload.title)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=429)

    return JSONResponse({"term_id": session.term_id}, status_code=201)


@router.patch("/api/terminals/{term_id}", dependencies=_HTTP_GUARDS)
async def rename_terminal(
    term_id: str,
    payload: _RenameTerminalRequest,
    session_id: str = Depends(_require_remote_session_id),
) -> JSONResponse:
    """PTY terminal oturumunu yeniden adlandırır."""
    ok = await get_pty_manager().rename(term_id, payload.title)
    if not ok:
        raise HTTPException(status_code=404, detail="Not found")
    return JSONResponse({"ok": True})


@router.delete("/api/terminals/{term_id}", dependencies=_HTTP_GUARDS)
async def delete_terminal(
    term_id: str,
    session_id: str = Depends(_require_remote_session_id),
) -> JSONResponse:
    """PTY terminal oturumunu sonlandırır (kill)."""
    ok = await get_pty_manager().kill(term_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Not found")
    return JSONResponse({"ok": True})


# ── RWEB-TERM-2: kalıcı çoklu PTY terminal WS kanalı ─────────────────────────

async def _pty_ws_pump_output(websocket: WebSocket, queue: asyncio.Queue) -> None:
    """PTY pump task'ından gelen çıktı/exit olaylarını WS'ye yayınlar."""
    while True:
        item = await queue.get()
        if isinstance(item, PtyExit):
            await websocket.send_json({"type": "exit", "code": item.code})
            return
        await websocket.send_json({"type": "output", "data": item.decode(errors="replace")})


async def _pty_ws_recv_loop(websocket: WebSocket, manager, term_id: str) -> None:
    """İstemciden gelen `stdin`/`resize` mesajlarını PTY oturumuna uygular."""
    while True:
        raw = await websocket.receive_text()
        touch_public_gate_activity()
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue

        msg_type = payload.get("type")
        if msg_type == "stdin":
            data = payload.get("data")
            if isinstance(data, str) and data:
                await manager.write_stdin(term_id, data)
        elif msg_type == "resize":
            cols, rows = payload.get("cols"), payload.get("rows")
            if isinstance(cols, int) and isinstance(rows, int) and cols > 0 and rows > 0:
                await manager.resize(term_id, cols, rows)


@router.websocket(
    "/terminal/ws/{term_id}",
    dependencies=[Depends(remote_rate_limit_guard_ws), Depends(cf_guard_ws)],
)
async def terminal_pty_ws(websocket: WebSocket, term_id: str) -> None:
    """Kalıcı çoklu PTY terminal WS kanalı (RWEB-TERM-2) — `PtySessionManager`'a bağlanır.

    Protokol — JSON mesajları:
      İstemci → sunucu: `{"type":"stdin","data":"…"}`, `{"type":"resize","cols":N,"rows":N}`
      Sunucu → istemci: `{"type":"scrollback","data":"…"}` (attach anında),
                         `{"type":"output","data":"…"}`, `{"type":"exit","code":N}`

    Aynı terminale birden çok attach serbesttir (çıktı hepsine yayınlanır).
    WS bağlantısı kopsa da PTY süreci yaşamaya devam eder — `detach` yalnızca
    dinleyici kaydını siler (bkz. `features/pty_sessions.py`).
    """
    guard = get_remote_auth_guard()
    token = websocket.cookies.get(_SESSION_COOKIE_NAME)
    if not token or guard.sessions.verify(token) is None:
        await websocket.close(code=4401)
        return

    manager = get_pty_manager()
    attached = manager.attach(term_id)
    if attached is None:
        await websocket.close(code=4404)
        return
    scrollback, queue = attached

    await websocket.accept()
    register_remote_socket(websocket, "terminal_pty")
    try:
        if scrollback:
            await websocket.send_json({"type": "scrollback", "data": scrollback.decode(errors="replace")})

        recv_task = asyncio.create_task(_pty_ws_recv_loop(websocket, manager, term_id))
        pump_task = asyncio.create_task(_pty_ws_pump_output(websocket, queue))
        done, pending = await asyncio.wait(
            {recv_task, pump_task}, return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, WebSocketDisconnect):
                raise exc
    except WebSocketDisconnect:
        logger.info("remote_terminal_ws: /remote/terminal/ws/%s bağlantısı kapandı", term_id)
    finally:
        manager.detach(term_id, queue)
        unregister_remote_socket(websocket)
