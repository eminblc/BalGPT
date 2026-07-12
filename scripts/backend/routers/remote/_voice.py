"""`GET /remote/api/voice/tts/{token}` — Piper TTS ses teslimi (RVOICE-2).

`features/voice/tts_service.py` içindeki `TTSService.synthesize_sentences()`
her cümle için kısa ömürlü (`VOICE_TTS_TOKEN_TTL_S`) bir teslim token'ı
üretir; bu endpoint token'ı gerçek wav byte'larına çevirip döner. Ham ses
hiçbir zaman diskteki bir dosya yolu olarak açığa çıkmaz — token geçersiz/
süresi geçmişse jenerik 404 döner (var/yok bilgisi sızdırılmaz), `_media.py`
ile simetrik.

`/remote/voice/ws` — sesli asistan WS kanalı (RVOICE-3, plan §5.3-§5.4) +
`GET`/`POST /remote/api/voice/enabled` — kalıcı runtime aç/kapa switch'i
(plan §5.9). Auth + rate-limit/cf_guard `_chat.py`'deki `chat_ws` ile birebir
simetrik. Concierge/görev-yönlendirme ince ayarı (RVOICE-4/RVOICE-5) henüz
yok — V1 minimal döngüsü (plan §9) için her söz, chat mesajıyla AYNI
GuardChain + `_dispatcher.handle_common_message` akışına düz metin olarak
forward edilir; yanıt `VoiceMessenger` üzerinden (bkz.
`adapters/messenger/voice_messenger.py`) TTS token'larıyla birlikte bu
soket'e push edilir.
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
from ...features.voice.concierge import get_voice_concierge
from ...features.voice.runtime_control import apply_voice_enabled_change
from ...features.voice.stt_service import STTError, get_stt_service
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
    get_voice_runtime_enabled,
    register_remote_socket,
    set_voice_passive_mode,
    touch_public_gate_activity,
    unregister_remote_socket,
    web_channel_context,
)
from .. import _dispatcher
from .._cf_guard import cf_guard_ws
from .._remote_rate_limit_guard import remote_rate_limit_guard_ws
from ._shared import _API_GUARDS, _SESSION_COOKIE_NAME

logger = logging.getLogger(__name__)

# `messenger_factory._VOICE_SESSION_PREFIX` ile aynı değer — her WS bağlantısı
# kendi `web_voice_*` Bridge session'ını alır (plan §3, §5.6).
_VOICE_SESSION_PREFIX = "web_voice_"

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
    """
    guard = get_remote_auth_guard()
    token = websocket.cookies.get(_SESSION_COOKIE_NAME)
    if not token or guard.sessions.verify(token) is None:
        await websocket.close(code=4401)
        return

    if not get_voice_runtime_enabled():
        await websocket.close(code=_CLOSE_CODE_VOICE_DISABLED)
        return

    session_id = f"{_VOICE_SESSION_PREFIX}{uuid.uuid4().hex}"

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
                await _handle_utterance(websocket, segment, session_id)
                continue
    except WebSocketDisconnect:
        logger.info("remote voice_ws: bağlantı kapandı")
    finally:
        unregister_remote_socket(websocket)


async def _handle_utterance(websocket: WebSocket, audio_bytes: bytes, session_id: str) -> None:
    """Bir söz segmentini STT'den geçirip GuardChain + dispatcher üzerinden Bridge'e yönlendirir.

    RVOICE-4 (plan §5.5): STT sonrası metin önce `VoiceConcierge`'e uğrar —
    "ne durumdasın" gibi durum sorularıysa ana Bridge turn'ünü hiç başlatmadan
    kompakt bir sinyal bağlamıyla 1-2 cümlelik cevap üretilir ve doğrudan bu
    soket'e yazılır. Diğer her söz (görev/sohbet/CANCEL) V1 minimal döngüde
    olduğu gibi GuardChain + dispatcher üzerinden Bridge'e forward edilir —
    görev yönlendirme/paralel oturum (CANCEL'ın fiili işlenmesi dahil) henüz
    RVOICE-5'in kapsamındadır.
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
    msg_id = f"voice_{uuid.uuid4().hex}"
    s_mgr = get_session_mgr()
    session = s_mgr.get(sender)
    lang = session.get("lang", "tr") if session else "tr"

    concierge_answer = await get_voice_concierge().maybe_answer(text, lang)
    if concierge_answer is not None:
        await get_voice_messenger().send_text(sender, concierge_answer)
        await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
        return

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

    await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
