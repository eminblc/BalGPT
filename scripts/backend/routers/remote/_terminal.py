"""`/remote/terminal/*` — kalıcı çoklu PTY terminal REST+WS API'si.

RWEB-REFAC-1: `remote_client_router.py`'den ayrıştırıldı (SRP); davranış aynı.

RWEB-TERM-2: `features/pty_sessions.py::PtySessionManager` (RWEB-TERM-1
bağımlılığı) üzerine kurulu API:
  - `GET/POST/PATCH/DELETE /remote/api/terminals[/{term_id}]` — oturum
    listeleme/oluşturma/yeniden adlandırma/kapatma.
  - `WS /remote/terminal/ws/{term_id}` — stdin/resize/output/scrollback/exit.

RWEB-TERM-3: Eski tek-komutluk `/remote/terminal` WS kanalı (`terminal_ws`,
REMOTE-6, `static/remote/terminal.html`) kaldırıldı — sekmeli xterm.js
frontend'i (`static/remote/app/js/views/terminal.js`) artık doğrudan bu
dosyadaki kalıcı PTY WS kanalına bağlanıyor. Tek komutluk düz terminal
çalıştırma ihtiyacı (`features/terminal.py::execute_command`/`is_dangerous`)
WhatsApp `/terminal` komutu (`guards/commands/terminal_cmd.py`) ve
`/internal/terminal` (`routers/terminal_router.py`) üzerinden değişmeden
kullanılmaya devam ediyor — bu dosyayla ilgisi yok.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi import (
    APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ...features.pty_sessions import PtyExit, get_pty_manager
from ...guards import get_remote_auth_guard
from ...guards.permission import TotpVerdict
from ...guards.runtime_state import (
    is_terminal_totp_verified,
    mark_terminal_totp_verified,
    register_remote_socket,
    touch_public_gate_activity,
    unregister_remote_socket,
)
from .._cf_guard import cf_guard_ws
from .._remote_origin_guard import remote_origin_guard_ws
from .._remote_rate_limit_guard import remote_rate_limit_guard_ws
from ._shared import _API_GUARDS, _SESSION_COOKIE_NAME, _require_remote_session_id

logger = logging.getLogger(__name__)
# RWEB-TERM-2: PTY oturum aç/kapa/attach denetim kaydı — ayrı dosya (outputs/logs/remote_audit.log)
_remote_audit_logger = logging.getLogger("backend.routers.remote_terminal_audit")

router = APIRouter(prefix="/remote")


# ── RWEB-TERM-2: kalıcı çoklu PTY terminal REST API ──────────────────────────

class _CreateTerminalRequest(BaseModel):
    title: str | None = None
    totp: str | None = None


class _RenameTerminalRequest(BaseModel):
    title: str


def _client_ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else "?"
    )


@router.get("/api/terminals", dependencies=_API_GUARDS)
async def list_terminals(session_id: str = Depends(_require_remote_session_id)) -> JSONResponse:
    """Açık PTY terminal oturumlarını listeler — TOTP-once kapısının arkasında.

    RWEB-TERM-SEC-1: bu endpoint eskiden filtresiz `manager.list()` döndürüyordu;
    yalnızca oturum cookie'si taşıyan (ama bu remote-session'da PTY TOTP'sini
    hiç geçmemiş) bir istemci çalışan tüm terminalleri ve `term_id`'lerini
    sayabiliyordu. `term_id` WS attach'in tek adresi olduğundan bu, TOTP
    kapısının etrafından dolaşmanın ilk adımıydı. Artık doğrulanmamış oturum
    boş liste + `totp_required` alır (frontend `data.terminals || []` beklediği
    için 200 korunur; sekme listesi boş görünür ve "yeni sekme" akışı zaten
    TOTP ister).

    Doğrulanmış oturum TÜM terminalleri görür — remote-session başına
    filtrelemek, yeniden login sonrası hâlâ çalışan terminalleri görünmez ve
    kapatılamaz hale getirip `remote_term_max_sessions` kotasını kalıcı olarak
    tüketirdi (tek kullanıcılı sistemde tüm oturumlar zaten aynı kişiye ait).
    """
    if not is_terminal_totp_verified(session_id):
        return JSONResponse({"terminals": [], "totp_required": True})
    return JSONResponse({"terminals": get_pty_manager().list()})


@router.post("/api/terminals", dependencies=_API_GUARDS)
async def create_terminal(
    payload: _CreateTerminalRequest,
    request: Request,
    session_id: str = Depends(_require_remote_session_id),
) -> JSONResponse:
    """Yeni PTY terminal oturumu açar — TOTP-once (RWEB-TERM-2).

    Bu remote-session'da daha önce doğrulama yapılmadıysa `totp` alanı boşken
    `428 {totp_required:true}` döner; istemci aynı isteği `totp` doldurarak
    tekrarlar. Doğrulama başarılı olursa `session_id` için bayrak set edilir
    ve aynı oturumdaki sonraki `create` çağrıları TOTP istemez.

    BUG-BE-003: Login akışındaki (`_auth.py`) escalating lockout primitifi
    (`remote_ban_record_failure`/`remote_ban_reset`) burada da IP bazlı
    `pty_totp:{ip}` anahtarıyla yeniden kullanılır — art arda 3 başarısız
    TOTP denemesinde 15 dk (3. ban ve sonrasında 24 saat) kilit uygulanır.
    """
    ip = _client_ip(request)
    ban_key = f"pty_totp:{ip}"

    if not is_terminal_totp_verified(session_id):
        from ...store.sqlite_store import remote_ban_get, remote_ban_record_failure, remote_ban_reset

        _ban_count, banned_until = await remote_ban_get(ban_key)
        if banned_until > time.time():
            logger.warning("remote_terminal: PTY terminal açma denemesi banlı IP'den: ip=%s", ip)
            return JSONResponse({"totp_required": True, "error": "banned"}, status_code=403)

        if not payload.totp:
            return JSONResponse({"totp_required": True}, status_code=428)
        guard = get_remote_auth_guard()
        verdict = guard.verify_totp_verdict(payload.totp)
        if verdict is not TotpVerdict.OK:
            # SEC-REMOTE-TOTP-REPLAY-1: tüketilmiş (doğru) kod IP ban sayacına
            # yazılmaz — replay'in kendi sayacı `RemoteAuthGuard`'da (AUDIT-009).
            if verdict is TotpVerdict.INVALID:
                await remote_ban_record_failure(ban_key)
                error = "invalid_totp"
            else:
                error = "totp_replay"
            logger.warning("remote_terminal: PTY terminal açma TOTP doğrulaması başarısız: %s", verdict.value)
            return JSONResponse({"totp_required": True, "error": error}, status_code=401)
        await remote_ban_reset(ban_key)
        mark_terminal_totp_verified(session_id)
        _remote_audit_logger.info("pty_totp_verified: session_id=%r", session_id)

    try:
        session = await get_pty_manager().create(title=payload.title)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=429)

    return JSONResponse({"term_id": session.term_id}, status_code=201)


@router.patch("/api/terminals/{term_id}", dependencies=_API_GUARDS)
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


@router.delete("/api/terminals/{term_id}", dependencies=_API_GUARDS)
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
    dependencies=[Depends(remote_rate_limit_guard_ws), Depends(cf_guard_ws), Depends(remote_origin_guard_ws)],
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

    Kapanış kodları: 4401 (oturum cookie'si yok/geçersiz), 4403 (bu
    remote-session'da PTY TOTP'si geçilmemiş), 4404 (bilinmeyen `term_id`).
    """
    guard = get_remote_auth_guard()
    token = websocket.cookies.get(_SESSION_COOKIE_NAME)
    verified = guard.sessions.verify(token) if token else None
    if verified is None:
        await websocket.close(code=4401)
        return

    # RWEB-TERM-SEC-1: attach yalnızca oturum cookie'sine bakıyordu — terminal
    # AÇMAK TOTP istiyor, ama açık bir terminale BAĞLANMAK istemiyordu; geçerli
    # bir cookie ele geçiren taraf `term_id`yi bilirse tam yetkili kabuğa
    # doğrudan girebiliyordu (kabuk stdin/stdout, GUARDRAILS filtresi yok).
    # Oturum ömrü 30 dk'dan 8 saate çıktığı için bu pencere 16 katına çıkıyor;
    # attach de aynı TOTP-once kapısına alındı.
    if not is_terminal_totp_verified(verified[0]):
        _remote_audit_logger.warning(
            "pty_attach_denied: term_id=%r reason=totp_unverified", term_id,
        )
        await websocket.close(code=4403)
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
