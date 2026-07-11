"""Remote web client router — REMOTE-2.

Login sayfası + chat WebSocket kanalı sunar. `/remote/*` altındaki **tüm**
route'lara router seviyesinde `Depends(cf_guard)` uygulanır (REMOTE-CF-2) —
Cloudflare Access üzerinden geçmeyen istekler jenerik 403 alır. Ardından
`Depends(public_gate_guard)` uygulanır (REMOTE-CF-4) — kill-switch kapalıyken
jenerik 503 alır. Kimlik doğrulama (parola + TOTP + ban + session)
`RemoteAuthGuard`'a devredilir (REMOTE-CF-3).

Kapsam notu: WS `/remote/ws` kanalının GuardChain + Bridge entegrasyonu
REMOTE-4/REMOTE-5'te tamamlanacak (bkz. BACKLOG.md). Bu router yalnızca
oturumu (session cookie) doğrular ve bağlantıyı canlı tutar; mesaj içeriği
henüz Bridge'e yönlendirilmez.
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from ..guards import get_remote_auth_guard
from ..guards.runtime_state import (
    register_remote_socket,
    touch_public_gate_activity,
    unregister_remote_socket,
)
from ._cf_guard import cf_guard
from ._public_gate_guard import public_gate_guard

logger = logging.getLogger(__name__)

_STATIC_DIR = Path(__file__).resolve().parent.parent / "static" / "remote"
_SESSION_COOKIE_NAME = "remote_session"

router = APIRouter(
    prefix="/remote", dependencies=[Depends(cf_guard), Depends(public_gate_guard)]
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

    REMOTE-4/REMOTE-5 tamamlanana kadar mesajlar GuardChain/Bridge'e
    yönlendirilmez (bkz. modül docstring'i).
    """
    guard = get_remote_auth_guard()
    token = websocket.cookies.get(_SESSION_COOKIE_NAME)
    if not token or guard.sessions.verify(token) is None:
        await websocket.close(code=4401)
        return

    await websocket.accept()
    register_remote_socket(websocket)
    try:
        while True:
            await websocket.receive_text()
            touch_public_gate_activity()
    except WebSocketDisconnect:
        logger.info("remote_client_router: WS bağlantısı kapandı")
    finally:
        unregister_remote_socket(websocket)
