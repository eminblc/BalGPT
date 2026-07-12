"""`GET /remote/api/voice/tts/{token}` — Piper TTS ses teslimi (RVOICE-2).

`features/voice/tts_service.py` içindeki `TTSService.synthesize_sentences()`
her cümle için kısa ömürlü (`VOICE_TTS_TOKEN_TTL_S`) bir teslim token'ı
üretir; bu endpoint token'ı gerçek wav byte'larına çevirip döner. Ham ses
hiçbir zaman diskteki bir dosya yolu olarak açığa çıkmaz — token geçersiz/
süresi geçmişse jenerik 404 döner (var/yok bilgisi sızdırılmaz), `_media.py`
ile simetrik.

`/remote/voice/ws` — sesli asistan WS kanalı (RVOICE-3, plan §5.3-§5.4) +
`GET`/`POST /remote/api/voice/enabled` — kalıcı runtime aç/kapa switch'i
(plan §5.9) + `GET`/`POST /remote/api/voice/auto_parallel` — "sormadan
paralel başlat" kalıcı tercihi (RVOICE-5, plan §5.6). Auth + rate-limit/
cf_guard `_chat.py`'deki `chat_ws` ile birebir simetrik.

Her söz önce `VoiceConcierge.classify_intent()` ile STATUS/CANCEL/OTHER olarak
sınıflandırılır (RVOICE-4 §5.5): STATUS ana Bridge turn'ünü hiç başlatmadan
kompakt bir durum cevabıyla yanıtlanır; CANCEL aktif paralel görev(ler)i
`VoiceTaskRouter.cancel_active()` ile Bridge'de gerçekten durdurur; OTHER
(yeni görev/sohbet) `features/voice/task_router.py::VoiceTaskRouter` üzerinden
kendi paralel `web_voice_*` bridge session'ında (`asyncio.create_task`,
WS receive loop'unu bloklamaz) chat mesajıyla AYNI GuardChain +
`_dispatcher.handle_common_message` akışına forward edilir (RVOICE-5 §5.6).
Yanıt `VoiceMessenger` üzerinden (bkz. `adapters/messenger/voice_messenger.py`)
TTS token'larıyla birlikte bu soket'e push edilir.
"""
from __future__ import annotations

import json
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from ...adapters.messenger.messenger_factory import get_messenger, get_voice_messenger
from ...app_types import InboundMessage
from ...config import settings
from ...features.voice.concierge import VoiceIntent, get_voice_concierge
from ...features.voice.runtime_control import (
    apply_voice_auto_parallel_change, apply_voice_enabled_change,
)
from ...features.voice.stt_service import STTError, get_stt_service
from ...features.voice.task_router import VoiceTaskRouter
from ...features.voice.tts_service import get_tts_service
from ...guards import (
    blacklist_mgr, capability_guard, dedup, get_remote_auth_guard, get_session_mgr, perm_mgr,
    rate_limiter,
)
from ...guards.guard_chain import GuardChain, GuardContext as _GuardContext
from ...guards.message_guards import (
    BlacklistMessageGuard, DedupMessageGuard, OwnerPermissionGuard, RateLimitMessageGuard,
)
from ...guards.runtime_state import (
    get_voice_auto_parallel_enabled,
    get_voice_runtime_enabled,
    register_remote_socket,
    set_voice_passive_mode,
    touch_public_gate_activity,
    unregister_remote_socket,
    web_channel_context,
)
from ...i18n import t
from .. import _dispatcher
from .._cf_guard import cf_guard_ws
from .._remote_rate_limit_guard import remote_rate_limit_guard_ws
from ._shared import _API_GUARDS, _SESSION_COOKIE_NAME

logger = logging.getLogger(__name__)

# WS close code: voice runtime switch kapalı (`runtime_control._CLOSE_CODE_VOICE_DISABLED`
# ile aynı değer — burada da kullanılır çünkü bağlantı kabul aşamasında henüz
# kayıtlı olmadığından `apply_voice_enabled_change` bu bağlantıyı kapatamaz).
_CLOSE_CODE_VOICE_DISABLED = 4404

# OCP-1: WhatsApp/Telegram/chat WS ile simetrik guard zinciri (RVOICE-3).
_voice_guard_chain = GuardChain([
    DedupMessageGuard(dedup),
    BlacklistMessageGuard(blacklist_mgr),
    OwnerPermissionGuard(perm_mgr, settings, get_messenger),
    RateLimitMessageGuard(rate_limiter, get_messenger),
    capability_guard,
])

router = APIRouter(prefix="/remote")


@router.get("/api/voice/tts/{token}", dependencies=_API_GUARDS)
async def get_tts_audio(token: str) -> Response:
    audio_bytes = get_tts_service().resolve_token(token)
    if audio_bytes is None:
        raise HTTPException(status_code=404, detail="Not found")

    return Response(content=audio_bytes, media_type="audio/wav")


@router.get("/api/voice/enabled", dependencies=_API_GUARDS)
async def get_voice_enabled() -> JSONResponse:
    """Voice asistanın kalıcı runtime switch durumunu döner (§5.9)."""
    return JSONResponse({"enabled": get_voice_runtime_enabled()})


class _VoiceEnabledRequest(BaseModel):
    on: bool


@router.post("/api/voice/enabled", dependencies=_API_GUARDS)
async def set_voice_enabled(payload: _VoiceEnabledRequest) -> JSONResponse:
    """Voice asistanı kalıcı olarak aç/kapat (§5.9).

    Kapatılınca aktif `/remote/voice/ws` bağlantıları zorla kapatılır ve
    STT/TTS worker'ları hemen bellekten atılır (bkz. `runtime_control.py`).
    """
    changed = await apply_voice_enabled_change(settings.owner_id, payload.on)
    return JSONResponse({"enabled": payload.on, "changed": changed})


@router.get("/api/voice/auto_parallel", dependencies=_API_GUARDS)
async def get_voice_auto_parallel() -> JSONResponse:
    """"Sormadan paralel başlat" kalıcı tercihinin durumunu döner (RVOICE-5 §5.6)."""
    return JSONResponse({"enabled": get_voice_auto_parallel_enabled()})


class _VoiceAutoParallelRequest(BaseModel):
    on: bool


@router.post("/api/voice/auto_parallel", dependencies=_API_GUARDS)
async def set_voice_auto_parallel(payload: _VoiceAutoParallelRequest) -> JSONResponse:
    """"Sormadan paralel başlat" tercihini kalıcı olarak değiştirir (RVOICE-5 §5.6).

    Açıkken: iş sürerken gelen yeni görev sözleri teyit istenmeden doğrudan
    paralel başlar. Kapalıyken (varsayılan): önce sesli teyit istenir.
    """
    changed = await apply_voice_auto_parallel_change(settings.owner_id, payload.on)
    return JSONResponse({"enabled": payload.on, "changed": changed})


@router.websocket(
    "/voice/ws",
    dependencies=[Depends(remote_rate_limit_guard_ws), Depends(cf_guard_ws)],
)
async def voice_ws(websocket: WebSocket) -> None:
    """Sesli asistan WS kanalı (RVOICE-3, plan §5.3-§5.4).

    Protokol — binary frame'ler ile JSON kontrol satırları karışık akar:
      İstemci → sunucu: binary frame = ses segmenti (opus/webm, tek söz);
        `{"type":"utterance_end"}`, `{"type":"mute","on":bool}`,
        `{"type":"passive","on":bool}`, `{"type":"barge_in"}`, `{"type":"cancel_tts"}`
      Sunucu → istemci: `{"type":"transcript","text":...}`,
        `{"type":"reply","text":...,"tts":[token,...],"source":"chat"}` (`VoiceMessenger`
        aracılığıyla — bkz. yukarıdaki modül docstring'i),
        `{"type":"state","listening":...,"thinking":...,"speaking":...}`,
        `{"type":"error","message":...}`

    Auth + rate-limit/cf_guard `_chat.py`'deki `chat_ws` ile birebir simetrik.
    `VOICE_ENABLED` kalıcı runtime switch'i kapalıyken bağlantı kabul edilmeden
    reddedilir (§5.9) — `/remote/voice` sayfası/API route'ları bundan etkilenmez.

    Dupleks/mute/pasif mod semantiği (§5.4):
      - **Mute açık:** gelen ses segmentleri sunucu tarafında da yok sayılır
        (istemci zaten mikrofonu kapatır — bu savunma amaçlı ikinci katman);
        barge-in imkânsız hale gelir (asistanın sözü kesilemez).
      - **Pasif mod:** yalnızca proaktif seslendirmeyi susturur (tüketici:
        RVOICE-7) — bu WS burada sadece global bayrağı günceller, mikrofon/
        duplex davranışını etkilemez.

    Görev yönlendirme + paralel oturum (RVOICE-5 §5.6): bağlantı başına tek
    bir `VoiceTaskRouter` örneği tutulur (`task_router`) — her yeni görev
    kendi paralel bridge session'ında çalışır, bkz. `_handle_utterance` docstring'i.
    """
    guard = get_remote_auth_guard()
    token = websocket.cookies.get(_SESSION_COOKIE_NAME)
    if not token or guard.sessions.verify(token) is None:
        await websocket.close(code=4401)
        return

    if not get_voice_runtime_enabled():
        await websocket.close(code=_CLOSE_CODE_VOICE_DISABLED)
        return

    task_router = VoiceTaskRouter()

    await websocket.accept()
    register_remote_socket(websocket, "voice")
    await get_voice_messenger().flush_pending(websocket)

    audio_buffer = bytearray()
    muted = False

    try:
        await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            touch_public_gate_activity()

            raw_bytes = message.get("bytes")
            if raw_bytes is not None:
                if not muted:
                    audio_buffer.extend(raw_bytes)
                    if len(audio_buffer) > settings.voice_stt_max_bytes:
                        await websocket.send_json({
                            "type": "error",
                            "message": f"Ses segmenti çok büyük (> {settings.voice_stt_max_bytes} byte)",
                        })
                        audio_buffer.clear()
                continue

            raw_text = message.get("text")
            if raw_text is None:
                continue
            try:
                payload = json.loads(raw_text)
                if not isinstance(payload, dict):
                    payload = {}
            except ValueError:
                payload = {}

            mtype = payload.get("type")
            if mtype == "mute":
                muted = bool(payload.get("on"))
                if muted:
                    audio_buffer.clear()
                continue
            if mtype == "passive":
                set_voice_passive_mode(bool(payload.get("on")))
                continue
            if mtype in ("barge_in", "cancel_tts"):
                # Gerçek TTS durdurma istemci tarafında (playback) uygulanır;
                # mute açıkken mikrofon zaten kapalı olduğundan anlamsız — no-op.
                continue
            if mtype == "utterance_end":
                if muted or not audio_buffer:
                    audio_buffer.clear()
                    continue
                segment = bytes(audio_buffer)
                audio_buffer.clear()
                await _handle_utterance(websocket, segment, task_router)
                continue
    except WebSocketDisconnect:
        logger.info("remote voice_ws: bağlantı kapandı")
    finally:
        unregister_remote_socket(websocket)


async def _handle_utterance(websocket: WebSocket, audio_bytes: bytes, task_router: VoiceTaskRouter) -> None:
    """Bir söz segmentini STT'den geçirip görev yönlendirmesine sokar (RVOICE-4/RVOICE-5).

    Akış:
      1. STT ile metne çevir, transcript'i soket'e yolla.
      2. Bekleyen bir paralel-başlatma teyidi varsa (`task_router.has_pending_confirmation()`)
         bu söz doğrudan evet/hayır cevabı olarak yorumlanır — intent sınıflandırmasına girmez.
      3. Aksi halde `VoiceConcierge.classify_intent()` STATUS/CANCEL/OTHER ayrımı yapar:
         - STATUS → `answer_status()`; ana Bridge turn'ü hiç başlamaz (RVOICE-4 §5.5).
         - CANCEL → `task_router.cancel_active()`; aktif paralel görev(ler) Bridge'de
           gerçekten durdurulur (RVOICE-5 §5.6).
         - OTHER (yeni görev/sohbet) → meşgulse ve "sormadan paralel başlat" kapalıysa
           önce sesli teyit istenir; değilse görev `task_router.start()` ile kendi
           paralel `web_voice_*` oturumunda başlar — WS receive loop'u bloklanmaz.
    """
    await websocket.send_json({"type": "state", "listening": False, "thinking": True, "speaking": False})

    try:
        result = await get_stt_service().transcribe(audio_bytes)
    except STTError as exc:
        logger.warning("Voice WS: STT hatası: %s", exc)
        await websocket.send_json({"type": "error", "message": str(exc)})
        await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
        return

    text = result.get("text", "").strip()
    if not text:
        await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
        return

    await websocket.send_json({"type": "transcript", "text": text})

    sender = settings.owner_id
    s_mgr = get_session_mgr()
    session = s_mgr.get(sender)
    lang = session.get("lang", "tr") if session else "tr"

    if task_router.has_pending_confirmation():
        await _resolve_pending_confirmation(websocket, task_router, text, sender, session, lang)
        return

    intent = await get_voice_concierge().classify_intent(text)

    if intent is VoiceIntent.STATUS:
        answer = await get_voice_concierge().answer_status(text, lang)
        await get_voice_messenger().send_text(sender, answer)
        await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
        return

    if intent is VoiceIntent.CANCEL:
        cancelled = await task_router.cancel_active()
        reply_key = "voice.cancel_ok" if cancelled else "voice.cancel_nothing"
        await get_voice_messenger().send_text(sender, t(reply_key, lang))
        await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
        return

    if task_router.is_busy() and not get_voice_auto_parallel_enabled():
        task_router.set_pending_confirmation(text)
        active = task_router.active_summary() or text
        await get_voice_messenger().send_text(sender, t("voice.parallel_confirm", lang, active=active))
        await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
        return

    _start_voice_task(task_router, text, sender, session, lang)
    await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})


async def _resolve_pending_confirmation(
    websocket: WebSocket, task_router: VoiceTaskRouter, reply_text: str,
    sender: str, session: dict | None, lang: str,
) -> None:
    """Bekleyen paralel-başlatma teyidini bu sözle çözer (evet/hayır/belirsiz — RVOICE-5 §5.6)."""
    pending_text = task_router.pop_pending_confirmation()
    confirmed = VoiceTaskRouter.classify_confirmation_reply(reply_text)
    if confirmed and pending_text is not None:
        _start_voice_task(task_router, pending_text, sender, session, lang)
    else:
        # Hayır ya da belirsiz cevap — güvenli varsayılan: başlatma (yanlış anlaşılan
        # sözün habersiz iş başlatmasını önleme amaçlı teyit varsayılan AÇIK).
        await get_voice_messenger().send_text(sender, t("voice.parallel_declined", lang))
    await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})


def _start_voice_task(
    task_router: VoiceTaskRouter, text: str, sender: str, session: dict | None, lang: str,
) -> None:
    """Yeni bir görevi kendi paralel `web_voice_*` bridge session'ında başlatır (RVOICE-5 §5.6).

    V1 minimal döngüde (RVOICE-3) bu çağrı `voice_ws`'in receive loop'unu
    doğrudan bloklardı (`await`); artık `task_router.start()` ile
    `asyncio.create_task()` üzerinden PARALEL çalışır — kullanıcı iş sürerken
    yeni bir söz (örn. "dur") söyleyebilir.
    """
    msg_id = f"voice_{uuid.uuid4().hex}"

    async def _run(session_id: str) -> None:
        with web_channel_context(session_id):
            ctx = _GuardContext(
                sender=sender, msg_id=msg_id, msg_type="text",
                msg={"text": {"body": text}}, lang=lang,
            )
            if (await _voice_guard_chain.check(ctx)).passed:
                await _dispatcher.handle_common_message(
                    sender, msg_id, "text", session,
                    InboundMessage(text=text, reply_id="", extra_desc="", raw_payload=None),
                )

    task_router.start(text, _run)
