"""Remote web client router — REMOTE-2.

Login sayfası + chat WebSocket kanalı sunar. `/remote/*` altındaki **tüm**
route'lara router seviyesinde önce `Depends(remote_rate_limit_guard)`
(REMOTE-7 — IP-bazlı rate limit + global circuit breaker + REMOTE-CF-3 ban
listesiyle koordineli brute-force koruması), sonra `Depends(cf_guard)`
uygulanır (REMOTE-CF-2) — Cloudflare Access üzerinden geçmeyen istekler
jenerik 403 alır. Ardından `Depends(public_gate_guard)` uygulanır
(REMOTE-CF-4) — kill-switch kapalıyken jenerik 503 alır. Kimlik doğrulama
(parola + TOTP + ban + session) `RemoteAuthGuard`'a devredilir (REMOTE-CF-3).

REMOTE-4: `/remote/ws` üzerinden gelen metinler WhatsApp/Telegram ile simetrik
şekilde GuardChain'den (dedup → blacklist → permission → rate_limit →
capability) geçirilip `_dispatcher.handle_common_message` üzerinden Bridge'e
yönlendirilir (bkz. `_process_remote_message`). Yanıtın WS üzerinden istemciye
geri dönmesi (WebMessenger adapter) REMOTE-5 kapsamındadır.

REMOTE-6: `/remote/terminal` — xterm.js frontend'i (`static/remote/terminal.html`)
`features/terminal.py`'ye bağlayan ayrı bir WS kanalı (bkz. `terminal_ws`).
Aynı session-cookie doğrulamasını kullanır; GUARDRAILS tehlikeli komut kontrolü
(`is_dangerous`) korunur — tehlikeli komutlarda oturum içi TOTP yeniden istenir
(`RemoteAuthGuard.verify_totp`). Her komut `outputs/logs/remote_audit.log`'a yazılır.
"""
from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from ..config import settings
from ..adapters.messenger.messenger_factory import get_messenger
from ..app_types import InboundMessage
from ..guards import (
    blacklist_mgr, capability_guard, dedup, get_remote_auth_guard,
    get_session_mgr, perm_mgr, rate_limiter,
)
from ..guards.guard_chain import GuardChain, GuardContext as _GuardContext
from ..guards.message_guards import (
    BlacklistMessageGuard, DedupMessageGuard, OwnerPermissionGuard, RateLimitMessageGuard,
)
from ..guards.runtime_state import (
    register_remote_socket,
    touch_public_gate_activity,
    unregister_remote_socket,
)
from . import _dispatcher
from ._cf_guard import cf_guard
from ._public_gate_guard import public_gate_guard
from ._remote_rate_limit_guard import remote_rate_limit_guard

logger = logging.getLogger(__name__)
# REMOTE-6: `/remote/terminal` komut denetim kaydı — ayrı dosya (outputs/logs/remote_audit.log)
_remote_audit_logger = logging.getLogger("backend.routers.remote_terminal_audit")

# OCP-1: WhatsApp/Telegram router'larıyla simetrik guard zinciri (REMOTE-4).
# notification_target verilmez → default settings.owner_id kullanılır.
_guard_chain = GuardChain([
    DedupMessageGuard(dedup),
    BlacklistMessageGuard(blacklist_mgr),
    OwnerPermissionGuard(perm_mgr, settings, get_messenger),
    RateLimitMessageGuard(rate_limiter, get_messenger),
    capability_guard,   # FEAT-3: yetenek kısıtlamaları (owner doğrulandıktan sonra)
])

_STATIC_DIR = Path(__file__).resolve().parent.parent / "static" / "remote"
_SESSION_COOKIE_NAME = "remote_session"

router = APIRouter(
    prefix="/remote",
    # REMOTE-7: rate limit guard EN ÖNCE — ban'lı/floodlayan IP'ler için
    # pahalı CF JWT doğrulaması (cf_guard) hiç çalışmasın.
    dependencies=[
        Depends(remote_rate_limit_guard), Depends(cf_guard), Depends(public_gate_guard),
    ],
)


class _LoginRequest(BaseModel):
    username: str
    password: str
    totp_code: str


def _client_ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else "?"
    )


@router.get("")
async def login_page() -> FileResponse:
    """Login sayfası — statik HTML, `static/remote/index.html`."""
    return FileResponse(_STATIC_DIR / "index.html")


@router.get("/terminal")
async def terminal_page() -> FileResponse:
    """Web terminal sayfası — xterm.js frontend, `static/remote/terminal.html` (REMOTE-6)."""
    return FileResponse(_STATIC_DIR / "terminal.html")


@router.get("/status")
async def gate_status(remaining: float = Depends(public_gate_guard)) -> JSONResponse:
    """REMOTE-CF-5: Nötr oturum-süresi bilgisi (kanal/komut adı içermez).

    `remaining`, router seviyesindeki `Depends(public_gate_guard)` çağrısının
    (aynı istek içinde cache'lenmiş) dönüş değeridir — touch'tan ÖNCEki kalan
    saniye. Frontend bunu sayfa yüklenirken TEK sefer okuyup yerel bir
    countdown ile "yakında sona erebilir" banner'ını gösterir; sürekli
    polling yapmaz (aksi halde her istek idle sayacını sıfırlar).
    """
    return JSONResponse({"remaining_seconds": max(0, int(remaining))})


@router.post("/login")
async def login(payload: _LoginRequest, request: Request, response: Response) -> JSONResponse:
    """Parola + TOTP doğrulaması (REMOTE-CF-3) — başarılıysa session cookie set eder."""
    guard = get_remote_auth_guard()
    ip = _client_ip(request)
    user_agent = request.headers.get("user-agent", "")

    result = await guard.login(
        payload.username, payload.password, payload.totp_code, ip, user_agent
    )
    if not result.success or not result.session_token:
        return JSONResponse({"success": False}, status_code=401)

    resp = JSONResponse({"success": True})
    guard.sessions.set_cookie(resp, result.session_token)
    return resp


@router.websocket("/ws")
async def chat_ws(websocket: WebSocket) -> None:
    """Chat WebSocket kanalı — yalnızca geçerli session cookie ile bağlanılabilir.

    Gelen her metin `_process_remote_message` ile GuardChain'den geçirilip
    dispatcher üzerinden Bridge'e yönlendirilir (REMOTE-4). Yanıtın WS'ye geri
    push edilmesi REMOTE-5 (WebMessenger adapter) kapsamındadır.
    """
    guard = get_remote_auth_guard()
    token = websocket.cookies.get(_SESSION_COOKIE_NAME)
    if not token or guard.sessions.verify(token) is None:
        await websocket.close(code=4401)
        return

    await websocket.accept()
    register_remote_socket(websocket)
    s_mgr = get_session_mgr()
    try:
        while True:
            text = await websocket.receive_text()
            touch_public_gate_activity()
            await _process_remote_message(text, s_mgr=s_mgr)
    except WebSocketDisconnect:
        logger.info("remote_client_router: WS bağlantısı kapandı")
    finally:
        unregister_remote_socket(websocket)


@router.websocket("/terminal")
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
    korunur — tehlikeli komutlarda oturum içi TOTP yeniden istenir
    (`RemoteAuthGuard.verify_totp`, WhatsApp `/terminal` komutundaki owner
    TOTP akışının WS karşılığı). Her komut `outputs/logs/remote_audit.log`'a
    yazılır (bkz. `_run_remote_terminal_cmd`).
    """
    guard = get_remote_auth_guard()
    token = websocket.cookies.get(_SESSION_COOKIE_NAME)
    if not token or guard.sessions.verify(token) is None:
        await websocket.close(code=4401)
        return

    await websocket.accept()
    register_remote_socket(websocket)
    pending_cmd: str | None = None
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

            from ..features.terminal import is_dangerous
            if is_dangerous(cmd):
                pending_cmd = cmd
                logger.warning(
                    "remote_client_router: /remote/terminal tehlikeli komut — TOTP istendi: %r",
                    cmd[:80],
                )
                await websocket.send_json({"type": "totp_required", "cmd_preview": cmd[:200]})
                continue

            await _run_remote_terminal_cmd(websocket, cmd, dangerous=False)
    except WebSocketDisconnect:
        logger.info("remote_client_router: /remote/terminal WS bağlantısı kapandı")
    finally:
        unregister_remote_socket(websocket)


async def _run_remote_terminal_cmd(websocket: WebSocket, cmd: str, *, dangerous: bool) -> None:
    """Komutu `features/terminal.execute_command` ile çalıştırır, sonucu WS'ye gönderir ve audit loga yazar."""
    from ..constants import TERMINAL_CMD_TIMEOUT
    from ..features.terminal import execute_command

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


async def _process_remote_message(text: str, *, s_mgr) -> None:
    """WS metnini GuardChain'den geçirip `_dispatcher`'a iletir (REMOTE-4).

    sender = settings.owner_id: remote istemci zaten `RemoteAuthGuard`
    (parola + TOTP + ban + session) ile doğrulanmış tek owner'ı temsil eder;
    aynı kimlik kullanılarak WhatsApp/Telegram router'larıyla simetrik
    `OwnerPermissionGuard` kontrolü yapılabilir ve lang/active_context gibi
    oturum durumu diğer kanallarla paylaşılır. Platform-özel iş mantığı
    (komut yönlendirme, Bridge forward, audit log) burada değil
    `_dispatcher.handle_common_message` içinde kalır (SRP).
    """
    sender = settings.owner_id
    msg_id = f"remote_{uuid.uuid4().hex}"
    session = s_mgr.get(sender)
    lang = session.get("lang", "tr") if session else "tr"

    ctx = _GuardContext(
        sender=sender, msg_id=msg_id, msg_type="text",
        msg={"text": {"body": text}},
        lang=lang,
    )
    if not (await _guard_chain.check(ctx)).passed:
        return

    await _dispatcher.handle_common_message(
        sender, msg_id, "text", session,
        InboundMessage(text=text, reply_id="", extra_desc="", raw_payload=None),
    )
