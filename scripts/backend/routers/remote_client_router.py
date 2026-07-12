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
import re
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from ..config import settings
from ..adapters.messenger.messenger_factory import get_messenger, get_web_messenger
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
    create_pending_login_approval,
    get_active_effort,
    get_active_model,
    get_active_thinking,
    pop_pending_login_approval,
    register_remote_socket,
    touch_public_gate_activity,
    unregister_remote_socket,
    web_channel_context,
)
from . import _dispatcher
from ._cf_guard import cf_guard, cf_guard_ws
from ._public_gate_guard import public_gate_guard
from ._remote_rate_limit_guard import remote_rate_limit_guard, remote_rate_limit_guard_ws

logger = logging.getLogger(__name__)
# REMOTE-6: `/remote/terminal` komut denetim kaydı — ayrı dosya (outputs/logs/remote_audit.log)
_remote_audit_logger = logging.getLogger("backend.routers.remote_terminal_audit")

_CONV_HISTORY_DIR = Path(__file__).resolve().parent.parent.parent.parent / "data" / "conv_history"
_WEB_SESSION_ID_RE = re.compile(r"^web_[a-f0-9]{32}$")
_SESSION_LIST_LIMIT = 50  # Sidebar'da tek seferde gösterilecek maksimum geçmiş sohbet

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
    # `public_gate_guard()` parametresiz olduğu için HTTP+WS route'larda ortak
    # kullanılabilir; `remote_rate_limit_guard`/`cf_guard` ise yalnızca `Request`
    # kabul ettiğinden WebSocket route'larda FastAPI bunları inject edemez
    # (TypeError — bkz. EXECUTORS_COMMENTS.md REMOTE-CF-4 notu). Bu yüzden o
    # ikisi router-level'da DEĞİL, her route'a transport'una uygun varyantla
    # (`*_ws` veya normal) ayrı ayrı eklenir (bkz. Part B).
    dependencies=[Depends(public_gate_guard)],
)


class _LoginRequest(BaseModel):
    username: str
    password: str
    totp_code: str


def _client_ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else "?"
    )


_NO_STORE_HEADERS = {"Cache-Control": "no-store, must-revalidate"}


_HTTP_GUARDS = [Depends(remote_rate_limit_guard), Depends(cf_guard)]


@router.get("", dependencies=_HTTP_GUARDS)
async def login_page() -> FileResponse:
    """Login sayfası — statik HTML, `static/remote/index.html`.

    `no-store`: login formu/JS'i tarayıcı veya ara katman (CDN/tunnel) önbelleğe
    almasın — aksi halde login akışı güncellendiğinde eski JS servis edilmeye
    devam eder (bkz. REMOTE-LOGIN-REDIRECT-CACHE-1).
    """
    return FileResponse(_STATIC_DIR / "index.html", headers=_NO_STORE_HEADERS)


@router.get("/terminal", dependencies=_HTTP_GUARDS)
async def terminal_page() -> FileResponse:
    """Web terminal sayfası — xterm.js frontend, `static/remote/terminal.html` (REMOTE-6)."""
    return FileResponse(_STATIC_DIR / "terminal.html", headers=_NO_STORE_HEADERS)


@router.get("/chat", dependencies=_HTTP_GUARDS)
async def chat_page() -> FileResponse:
    """Web chat sayfası — çok-oturumlu Claude Code chat arayüzü, `static/remote/chat.html` (Part C)."""
    return FileResponse(_STATIC_DIR / "chat.html", headers=_NO_STORE_HEADERS)


@router.get("/status", dependencies=_HTTP_GUARDS)
async def gate_status(remaining: float = Depends(public_gate_guard)) -> JSONResponse:
    """REMOTE-CF-5: Nötr oturum-süresi bilgisi (kanal/komut adı içermez).

    `remaining`, router seviyesindeki `Depends(public_gate_guard)` çağrısının
    (aynı istek içinde cache'lenmiş) dönüş değeridir — touch'tan ÖNCEki kalan
    saniye. Frontend bunu sayfa yüklenirken TEK sefer okuyup yerel bir
    countdown ile "yakında sona erebilir" banner'ını gösterir; sürekli
    polling yapmaz (aksi halde her istek idle sayacını sıfırlar).
    """
    return JSONResponse({"remaining_seconds": max(0, int(remaining))})


@router.post("/login", dependencies=_HTTP_GUARDS)
async def login(payload: _LoginRequest, request: Request) -> JSONResponse:
    """Parola + TOTP (REMOTE-CF-3) → Telegram Evet/Hayır onayı (REMOTE-CF-6) → session cookie.

    Parola+TOTP doğru geçse bile session HEMEN açılmaz — owner'a Telegram'dan
    Evet/Hayır butonlu onay isteği gönderilir ve bu istek (`asyncio.Event.wait()`
    ile, aynı process içinde) owner'ın cevabını bekler. "Hayır" ya da süre
    aşımı → giriş reddedilir; "Hayır" ayrıca ban'ı tetikler (1. red 24 saat,
    2. red kalıcı — `remote_ban_reject`, kimlik bilgileri zaten doğru
    geçtiğinden bu normal yanlış-parola denemesinden çok daha ciddi bir sinyaldir).
    """
    from ..store.sqlite_store import remote_ban_reject
    from ..guards.runtime_state import get_pending_login_approval
    from ..i18n import t

    guard = get_remote_auth_guard()
    ip = _client_ip(request)
    user_agent = request.headers.get("user-agent", "")

    result = await guard.login(
        payload.username, payload.password, payload.totp_code, ip, user_agent
    )
    if not result.success or not result.session_token:
        return JSONResponse({"success": False}, status_code=401)

    ban_key = f"{ip}:{payload.username}"
    pid = create_pending_login_approval(ip, user_agent)
    ts = time.strftime("%d.%m.%Y %H:%M:%S", time.localtime())
    try:
        if settings.owner_id:
            await get_messenger().send_buttons(
                settings.owner_id,
                t(
                    "remote.login_approval_prompt", settings.default_language,
                    account=payload.username, ip=ip, ua=user_agent, ts=ts,
                ),
                [
                    {"id": f"login_ok:{pid}", "title": t("remote.login_approval_btn_yes", settings.default_language)},
                    {"id": f"login_no:{pid}", "title": t("remote.login_approval_btn_no", settings.default_language)},
                ],
            )

        import asyncio
        pending = get_pending_login_approval(pid)
        assert pending is not None, "create_pending_login_approval hemen sonra kayıp olamaz"
        try:
            await asyncio.wait_for(pending.event.wait(), timeout=settings.remote_login_approval_timeout_seconds)
        except asyncio.TimeoutError:
            from ..store.sqlite_store import remote_ban_record_failure
            await remote_ban_record_failure(ban_key)
            if settings.owner_id:
                await get_messenger().send_text(
                    settings.owner_id,
                    t("remote.login_approval_timeout", settings.default_language,
                      account=payload.username, ip=ip, ts=ts),
                )
            return JSONResponse({"success": False}, status_code=401)

        if not pending.approved:
            _ban_count, _banned_until, permanent = await remote_ban_reject(ban_key)
            if settings.owner_id:
                key = "remote.login_denied_permanent" if permanent else "remote.login_denied"
                await get_messenger().send_text(
                    settings.owner_id,
                    t(key, settings.default_language, account=payload.username, ip=ip, ts=ts, ban_key=ban_key),
                )
            return JSONResponse({"success": False}, status_code=401)

        from ..store.sqlite_store import remote_ban_reset
        await remote_ban_reset(ban_key)
        if settings.owner_id:
            await get_messenger().send_text(
                settings.owner_id,
                t("remote.login_approved", settings.default_language, account=payload.username, ip=ip, ts=ts),
            )
        resp = JSONResponse({"success": True})
        guard.sessions.set_cookie(resp, result.session_token)
        return resp
    finally:
        pop_pending_login_approval(pid)


def _require_remote_session(request: Request) -> None:
    """HTTP `/api/*` endpoint'leri için cookie-tabanlı oturum kontrolü (Part C).

    `chat_ws`/`terminal_ws` içindeki aynı kontrolün REST (non-WS) karşılığı —
    kod tekrarını önlemek yerine burada ayrı tutuldu çünkü WS tarafı
    `websocket.close(code=4401)` ile kapanır, HTTP tarafı `HTTPException` fırlatır
    (transport'a özgü hata sözleşmesi farklı, mantık aynı: token doğrulama).
    """
    guard = get_remote_auth_guard()
    token = request.cookies.get(_SESSION_COOKIE_NAME)
    if not token or guard.sessions.verify(token) is None:
        raise HTTPException(status_code=401, detail="Unauthorized")


_API_GUARDS = _HTTP_GUARDS + [Depends(_require_remote_session)]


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

    from ..guards import get_session_mgr as _get_session_mgr
    s_mgr = _get_session_mgr()
    await _process_remote_message({"type": "text", "text": "/compact"}, s_mgr=s_mgr, session_id=session_id)
    return JSONResponse({"ok": True})


@router.get("/api/models", dependencies=_API_GUARDS)
async def list_models() -> JSONResponse:
    """Model seçim listesini tek kaynaktan (`ModelCatalog`) döner — frontend'de statik liste yok.

    Canlı Anthropic Models API'de görünen yeni modeller de otomatik türetilmiş
    alias'larla bu listeye girer (bkz. `adapters/llm/model_catalog.py`).
    """
    from ..adapters.llm.model_catalog import get_model_catalog
    aliases = await get_model_catalog().list_all_aliases()
    return JSONResponse({"models": [{"alias": a, "model": m} for a, m in aliases.items()]})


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
    from ..guards.commands.model_cmd import apply_model_change
    resolved, changed = await apply_model_change(settings.owner_id, payload.alias)
    return JSONResponse({"model": resolved, "changed": changed})


class _ThinkingChangeRequest(BaseModel):
    enabled: bool


@router.post("/api/thinking", dependencies=_API_GUARDS)
async def change_thinking(payload: _ThinkingChangeRequest) -> JSONResponse:
    """`/thinking` Telegram komutuyla AYNI mantığı kullanır (Extract Method, DRY) — global etki."""
    from ..guards.commands.thinking_cmd import apply_thinking_change
    changed = await apply_thinking_change(settings.owner_id, payload.enabled)
    return JSONResponse({"thinking": payload.enabled, "changed": changed})


@router.websocket("/ws", dependencies=[Depends(remote_rate_limit_guard_ws), Depends(cf_guard_ws)])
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
      Sunucu → istemci: `{"type": "text"|"buttons"|"list"|"typing"|"compact_prompt", ...}`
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
    register_remote_socket(websocket, "chat")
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
    register_remote_socket(websocket, "terminal")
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

        await _dispatcher.handle_common_message(
            sender, msg_id, msg_type, session,
            InboundMessage(text=text, reply_id=reply_id, extra_desc="", raw_payload=None),
        )
