"""`/remote/ws` chat kanalı + `/remote/api/sessions*` + model/thinking/effort — Part C.

REMOTE-4: `/remote/ws` üzerinden gelen metinler WhatsApp/Telegram ile simetrik
şekilde GuardChain'den (dedup → blacklist → permission → rate_limit →
capability) geçirilip `_dispatcher.handle_common_message` üzerinden Bridge'e
yönlendirilir (bkz. `_process_remote_message`). Yanıtın WS üzerinden istemciye
geri dönmesi (WebMessenger adapter) REMOTE-5 kapsamındadır.

RWEB-REFAC-1: `remote_client_router.py`'den ayrıştırıldı (SRP); davranış aynı.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ...adapters.messenger.messenger_factory import get_messenger, get_web_messenger
from ...app_types import InboundMessage
from ...config import settings
from ...guards import (
    blacklist_mgr, capability_guard, dedup, get_remote_auth_guard,
    get_session_mgr, perm_mgr, rate_limiter, unauthorized_notify_limiter,
)
from ...guards.guard_chain import GuardChain, GuardContext as _GuardContext
from ...guards.message_guards import (
    BlacklistMessageGuard, DedupMessageGuard, OwnerPermissionGuard, RateLimitMessageGuard,
)
from ...guards.runtime_state import (
    get_active_effort,
    get_active_model,
    get_active_thinking,
    register_remote_socket,
    touch_public_gate_activity,
    unregister_remote_socket,
    web_channel_context,
)
from .. import _dispatcher
from .._cf_guard import cf_guard_ws
from .._remote_origin_guard import remote_origin_guard_ws
from .._remote_rate_limit_guard import remote_rate_limit_guard_ws
from ._shared import _API_GUARDS, _SESSION_COOKIE_NAME

logger = logging.getLogger(__name__)

_CONV_HISTORY_DIR = Path(__file__).resolve().parent.parent.parent.parent.parent / "data" / "conv_history"
_WEB_SESSION_ID_RE = re.compile(r"^web_[a-f0-9]{32}$")
_SESSION_LIST_LIMIT = 50  # Sidebar'da tek seferde gösterilecek maksimum geçmiş sohbet

# OCP-1: WhatsApp/Telegram router'larıyla simetrik guard zinciri (REMOTE-4).
# notification_target verilmez → default settings.owner_id kullanılır.
_guard_chain = GuardChain([
    DedupMessageGuard(dedup),
    BlacklistMessageGuard(blacklist_mgr),
    # SEC-AUTH-1: yetkisiz gönderen RateLimitMessageGuard'a ulaşmadan zincir kesilir.
    OwnerPermissionGuard(perm_mgr, settings, get_messenger,
                         notify_limiter=unauthorized_notify_limiter),
    RateLimitMessageGuard(rate_limiter, get_messenger),
    capability_guard,   # FEAT-3: yetenek kısıtlamaları (owner doğrulandıktan sonra)
])

router = APIRouter(prefix="/remote")


@router.get("/api/sessions", dependencies=_API_GUARDS)
async def list_chat_sessions() -> JSONResponse:
    """Web chat'e özel geçmiş sohbetleri listeler (Part C).

    Bridge'in zaten yazdığı `data/conv_history/web_*.json` dosyaları okunur —
    ayrı bir depolama eklenmedi. Başlık, ilk kullanıcı mesajından türetilir.
    """
    if not _CONV_HISTORY_DIR.is_dir():
        return JSONResponse({"sessions": []})

    files = sorted(
        _CONV_HISTORY_DIR.glob("web_*.json"),
        key=lambda p: p.stat().st_mtime, reverse=True,
    )[:_SESSION_LIST_LIMIT]

    sessions = []
    for f in files:
        try:
            turns = json.loads(f.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        title = next((turn.get("content", "") for turn in turns if turn.get("role") == "user"), "")
        sessions.append({
            "session_id": f.stem,
            "title": (title[:40] or f.stem),
            "updated_at": f.stat().st_mtime,
        })
    return JSONResponse({"sessions": sessions})


@router.post("/api/sessions", dependencies=_API_GUARDS)
async def create_chat_session() -> JSONResponse:
    """Yeni bir web chat oturumu ID'si üretir (dosya ilk mesajda Bridge tarafından oluşturulur)."""
    return JSONResponse({"session_id": f"web_{uuid.uuid4().hex}"})


@router.get("/api/sessions/{session_id}", dependencies=_API_GUARDS)
async def get_chat_session(session_id: str) -> JSONResponse:
    """Bir web chat oturumunun tam turn geçmişini döner."""
    if not _WEB_SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="Invalid session_id")
    f = _CONV_HISTORY_DIR / f"{session_id}.json"
    if not f.is_file():
        return JSONResponse({"session_id": session_id, "turns": []})
    try:
        turns = json.loads(f.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        turns = []
    return JSONResponse({"session_id": session_id, "turns": turns})


@router.post("/api/sessions/{session_id}/compact", dependencies=_API_GUARDS)
async def compact_chat_session(session_id: str) -> JSONResponse:
    """Bridge'e `/compact` gönderir — CLI kendi native compact'ını çalıştırır (Part C).

    Bridge slash-komutlarını intercept etmez; `/compact` mesajı olduğu gibi
    CLI subprocess'ine iletilir (bkz. plan araştırması). Yanıt normal chat
    akışıyla aynı şekilde (WS üzerinden) kullanıcıya döner.
    """
    if not _WEB_SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="Invalid session_id")

    from ...guards import get_session_mgr as _get_session_mgr
    s_mgr = _get_session_mgr()
    await _process_remote_message({"type": "text", "text": "/compact"}, s_mgr=s_mgr, session_id=session_id)
    return JSONResponse({"ok": True})


@router.get("/api/models", dependencies=_API_GUARDS)
async def list_models() -> JSONResponse:
    """Model seçim listesini tek kaynaktan (`ModelCatalog`) döner — frontend'de statik liste yok.

    Canlı Anthropic Models API'de görünen yeni modeller de otomatik türetilmiş
    alias'larla bu listeye girer (bkz. `adapters/llm/model_catalog.py`).
    """
    from ...adapters.llm.model_catalog import get_model_catalog
    current, other = await get_model_catalog().list_tiered_aliases()
    # EXEC-MODEL-TIER-1: güncel modeller önce, eski nesiller sonra; her satır
    # hangi kademede olduğunu taşır (frontend isterse gruplayabilir, mevcut
    # dropdown'lar `alias`/`model` alanlarını eskisi gibi okumaya devam eder).
    # Hesapta erişilemeyen modeller hiç dönmez.
    return JSONResponse({"models": [
        {"alias": a, "model": m, "tier": tier}
        for tier, group in (("current", current), ("other", other))
        for a, m in group.items()
    ]})


@router.get("/api/status", dependencies=_API_GUARDS)
async def chat_status() -> JSONResponse:
    """Chat frontend'inin sayfa yüklenirken okuduğu güncel global model/thinking/effort durumu."""
    return JSONResponse({
        "model": get_active_model() or settings.default_model,
        "thinking": get_active_thinking(),
        "effort": get_active_effort(),
    })


class _ModelChangeRequest(BaseModel):
    alias: str


@router.post("/api/model", dependencies=_API_GUARDS)
async def change_model(payload: _ModelChangeRequest) -> JSONResponse:
    """`/model` Telegram komutuyla AYNI mantığı kullanır (Extract Method, DRY) — global etki."""
    from ...guards.commands.model_cmd import apply_model_change
    resolved, changed = await apply_model_change(settings.owner_id, payload.alias)
    return JSONResponse({"model": resolved, "changed": changed})


class _ThinkingChangeRequest(BaseModel):
    enabled: bool


@router.post("/api/thinking", dependencies=_API_GUARDS)
async def change_thinking(payload: _ThinkingChangeRequest) -> JSONResponse:
    """`/thinking` Telegram komutuyla AYNI mantığı kullanır (Extract Method, DRY) — global etki."""
    from ...guards.commands.thinking_cmd import apply_thinking_change
    changed = await apply_thinking_change(settings.owner_id, payload.enabled)
    return JSONResponse({"thinking": payload.enabled, "changed": changed})


class _EffortChangeRequest(BaseModel):
    level: str


@router.post("/api/effort", dependencies=_API_GUARDS)
async def change_effort(payload: _EffortChangeRequest) -> JSONResponse:
    """`/effort` Telegram komutuyla AYNI mantığı kullanır (Extract Method, DRY) — global etki (RWEB-CHAT-1)."""
    from ...guards.commands.effort_cmd import apply_effort_change
    try:
        resolved, changed = await apply_effort_change(settings.owner_id, payload.level)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid effort level")
    return JSONResponse({"effort": resolved, "changed": changed})


@router.websocket("/ws", dependencies=[Depends(remote_rate_limit_guard_ws), Depends(cf_guard_ws), Depends(remote_origin_guard_ws)])
async def chat_ws(websocket: WebSocket) -> None:
    """Chat WebSocket kanalı — yalnızca geçerli session cookie ile bağlanılabilir (Part C).

    `?session_id=web_<hex>` query param ile hangi sohbete bağlanıldığı belirtilir
    (geçersiz/eksikse yeni bir sohbet üretilir — frontend URL'i günceller).
    Gelen her metin/buton tıklaması `_process_remote_message` ile GuardChain'den
    geçirilip dispatcher üzerinden Bridge'e yönlendirilir (REMOTE-4); Bridge
    `session_id`'si bu WS bağlantısının session_id'sine sabitlenir (Telegram'ın
    `main` oturumundan bağımsız — `guards.runtime_state.web_channel_context`).
    Yanıtın WS'ye geri push edilmesi REMOTE-5 (WebMessenger adapter) kapsamındadır.

    Protokol — JSON satırları:
      İstemci → sunucu: `{"type": "text", "text": "..."}` veya
                         `{"type": "button_click", "reply_id": "..."}`
      Sunucu → istemci: `{"type": "text"|"buttons"|"list"|"typing"|"compact_prompt"|"query_status", ...}`
    """
    guard = get_remote_auth_guard()
    token = websocket.cookies.get(_SESSION_COOKIE_NAME)
    if not token or guard.sessions.verify(token) is None:
        await websocket.close(code=4401)
        return

    session_id = websocket.query_params.get("session_id", "")
    if not _WEB_SESSION_ID_RE.match(session_id):
        session_id = f"web_{uuid.uuid4().hex}"

    await websocket.accept()
    register_remote_socket(websocket, "chat", session_id=session_id)
    await get_web_messenger().flush_pending(websocket)
    s_mgr = get_session_mgr()
    try:
        while True:
            raw = await websocket.receive_text()
            touch_public_gate_activity()
            try:
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    payload = {}
            except ValueError:
                payload = {"type": "text", "text": raw}

            await _process_remote_message(payload, s_mgr=s_mgr, session_id=session_id)
    except WebSocketDisconnect:
        logger.info("remote_client_router: WS bağlantısı kapandı")
    finally:
        unregister_remote_socket(websocket)


def _ensure_session_file(session_id: str) -> None:
    """RWEB-UI-2: yeni sohbet, yanıt gelmeden ilk mesajda sidebar listesinde görünsün.

    `data/conv_history/web_*.json` dosyası normalde yalnızca Bridge tarafında
    turn tamamlandığında (`saveConvTurn`) yazılır — yanıt henüz gelmemişse
    `list_chat_sessions` bu sohbeti göremez. İlk kullanıcı mesajında (dosya
    yoksa) boş `[]` history dosyası oluşturularak sohbet, yanıt beklerken de
    listede görünür hale getirilir; Bridge yanıt geldiğinde dosyanın üzerine
    normal şekilde yazar.
    """
    f = _CONV_HISTORY_DIR / f"{session_id}.json"
    if f.exists():
        return
    try:
        _CONV_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        f.write_text("[]", encoding="utf-8")
    except OSError:
        logger.warning("RWEB-UI-2: boş history dosyası oluşturulamadı: %s", session_id)


async def _process_remote_message(payload: dict, *, s_mgr, session_id: str) -> None:
    """WS JSON payload'ını GuardChain'den geçirip `_dispatcher`'a iletir (REMOTE-4/Part C).

    sender = settings.owner_id: remote istemci zaten `RemoteAuthGuard`
    (parola + TOTP + ban + session) ile doğrulanmış tek owner'ı temsil eder;
    aynı kimlik kullanılarak WhatsApp/Telegram router'larıyla simetrik
    `OwnerPermissionGuard` kontrolü yapılabilir ve lang/active_context gibi
    oturum durumu diğer kanallarla paylaşılır. Platform-özel iş mantığı
    (komut yönlendirme, Bridge forward, audit log) burada değil
    `_dispatcher.handle_common_message` içinde kalır (SRP).

    `web_channel_context(session_id)`: bu blok içinde çalışan HER ŞEY
    (dispatcher, komutlar, `_bridge_client.forward`) — hiçbiri değişmeden —
    otomatik olarak (1) yanıtını Telegram'a değil bu WS'e gönderir, (2) Bridge
    session_id'sini Telegram'ın `main` oturumundan bağımsız bu web sohbetine
    sabitler (bkz. `guards/runtime_state.py`).
    """
    msg_type = "interactive" if payload.get("type") == "button_click" else "text"
    text = str(payload.get("text", "")) if msg_type == "text" else ""
    reply_id = str(payload.get("reply_id", "")) if msg_type == "interactive" else ""

    sender = settings.owner_id
    msg_id = f"remote_{uuid.uuid4().hex}"

    with web_channel_context(session_id):
        session = s_mgr.get(sender)
        lang = session.get("lang", "tr") if session else "tr"

        ctx = _GuardContext(
            sender=sender, msg_id=msg_id, msg_type=msg_type,
            msg={"text": {"body": text}},
            lang=lang,
        )
        if not (await _guard_chain.check(ctx)).passed:
            return

        if msg_type == "text" and text:
            _ensure_session_file(session_id)

        await _dispatcher.handle_common_message(
            sender, msg_id, msg_type, session,
            InboundMessage(text=text, reply_id=reply_id, extra_desc="", raw_payload=None),
        )
