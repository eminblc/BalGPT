"""`/remote/api/notifications*` + `/remote/ws/notifications` — RWEB-NOTIF-1.

Web paneli bildirim aynası: `MirroringMessenger` (bkz.
`adapters/messenger/mirroring_messenger.py`) her giden owner mesajını
`NotificationStore` ring buffer'ına yazar. Bu modül geçmişi REST ile sunar
(panel ilk açılışta) ve yeni bildirimleri WS ile canlı push eder (zil +
toast). WS bağlantısı `main.js` tarafında uygulama kabuğu başlangıcında
kurulur — chat WS'in aksine belirli bir route'a bağlı değildir, tüm sayfalarda
açık kalır ki bildirimler her yerden görülebilsin.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from ...adapters.messenger.notification_store import get_notification_store
from ...guards import get_remote_auth_guard
from ...guards.runtime_state import (
    register_remote_socket,
    touch_public_gate_activity,
    unregister_remote_socket,
)
from .._cf_guard import cf_guard_ws
from .._remote_origin_guard import remote_origin_guard_ws
from .._remote_rate_limit_guard import remote_rate_limit_guard_ws
from ._shared import _API_GUARDS, _SESSION_COOKIE_NAME

logger = logging.getLogger(__name__)

_NOTIFICATION_SOCKET_KIND = "notification"

router = APIRouter(prefix="/remote")


@router.get("/api/notifications", dependencies=_API_GUARDS)
async def list_notifications() -> JSONResponse:
    """Panel ilk açılışta geçmişi + okunmamış sayacı çeker."""
    store = get_notification_store()
    return JSONResponse({
        "notifications": store.list_recent(),
        "unread_count": store.unread_count(),
    })


@router.post("/api/notifications/read", dependencies=_API_GUARDS)
async def mark_notifications_read() -> JSONResponse:
    """Zil paneli açıldığında tüm bildirimleri okunmuş işaretler."""
    get_notification_store().mark_all_read()
    return JSONResponse({"ok": True})


@router.websocket(
    "/ws/notifications",
    dependencies=[Depends(remote_rate_limit_guard_ws), Depends(cf_guard_ws), Depends(remote_origin_guard_ws)],
)
async def notifications_ws(websocket: WebSocket) -> None:
    """Yalnızca sunucu → istemci push kanalı — istemciden gelen içerik işlenmez.

    Aynı oturum-cookie doğrulaması `chat_ws`/`terminal_ws` ile birebir aynı
    (bkz. `_chat.py`). Bağlantı, gate kapanınca diğer remote soketlerle
    birlikte `pop_active_remote_sockets()` üzerinden zorla kapatılır.
    """
    guard = get_remote_auth_guard()
    token = websocket.cookies.get(_SESSION_COOKIE_NAME)
    if not token or guard.sessions.verify(token) is None:
        await websocket.close(code=4401)
        return

    await websocket.accept()
    register_remote_socket(websocket, _NOTIFICATION_SOCKET_KIND)
    try:
        while True:
            await websocket.receive_text()
            touch_public_gate_activity()
    except WebSocketDisconnect:
        logger.info("remote notifications_ws: bağlantı kapandı")
    finally:
        unregister_remote_socket(websocket)
