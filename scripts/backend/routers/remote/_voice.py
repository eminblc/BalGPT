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

import asyncio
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
from ...features.voice.project_context import (
    ProjectMatch,
    ProjectResolutionKind,
    QueuedVoiceTask,
    VoicePendingProjectFlow,
    VoiceTaskStatus,
    get_voice_project_resolver,
    get_voice_task_registry,
)
from ...features.voice.runtime_control import (
    apply_voice_auto_parallel_change, apply_voice_enabled_change,
)
from ...features.voice.stt_service import STTError, get_stt_service
from ...features.voice.task_router import VoiceTaskRouter
from ...features.voice.tts_service import get_tts_service
from ...features.voice.utterance_queue import VoiceUtteranceQueue
from ...features.voice.voice_socket import VoiceSocket
from ...guards import (
    blacklist_mgr, capability_guard, dedup, get_remote_auth_guard, get_session_mgr, perm_mgr,
    rate_limiter, unauthorized_notify_limiter,
)
from ...guards.guard_chain import GuardChain, GuardContext as _GuardContext
from ...guards.message_guards import (
    BlacklistMessageGuard, DedupMessageGuard, OwnerPermissionGuard, RateLimitMessageGuard,
)
from ...guards.runtime_state import (
    get_active_remote_sockets,
    get_voice_auto_parallel_enabled,
    get_voice_runtime_enabled,
    register_remote_socket,
    set_voice_passive_mode,
    touch_public_gate_activity,
    unregister_remote_socket,
    voice_task_project_context,
    web_channel_context,
)
from ...i18n import t
from .. import _dispatcher
from .._cf_guard import cf_guard_ws
from .._remote_origin_guard import remote_origin_guard_ws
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
    # SEC-AUTH-1: yetkisiz gönderen RateLimitMessageGuard'a ulaşmadan zincir kesilir.
    OwnerPermissionGuard(perm_mgr, settings, get_messenger,
                         notify_limiter=unauthorized_notify_limiter),
    RateLimitMessageGuard(rate_limiter, get_messenger),
    capability_guard,
])

router = APIRouter(prefix="/remote")

# RVOICE-AUDIT-008: WS kontrol mesajı şeması — bilinen tipler ve alan tipleri.
# Şema dışı mesaj (bilinmeyen tip, `on` alanı bool değil, aşırı uzun metin)
# sessizce yok sayılır; bağlantı düşürülmez (istemci sürüm kayması toleransı).
_CONTROL_TEXT_MAX_CHARS = 2048
_CONTROL_TYPES_WITH_ON = frozenset({"mute", "passive"})
_CONTROL_TYPES_BARE = frozenset({"utterance_end", "barge_in", "cancel_tts"})

# RVOICE-WS-UTTERANCE-QUEUE-1: işlenmekte olan sözce HARİÇ en fazla bu kadar sözce
# sırada bekler (her biri `voice_stt_max_bytes`'a kadar ses). Dolunca yeni sözce
# reddedilir ve kullanıcıya söylenir — en eskiyi atmak teyit akışlarının (cevap
# sorudan sonra gelmeli) sırasını bozardı; sınırsız birikim de bellek tüketir ve
# dakikalar sonra cevaplanan bayat sözler üretir.
_MAX_PENDING_UTTERANCES = 3


def _parse_control_message(raw_text: str) -> dict | None:
    """JSON kontrol satırını doğrular; geçersizse `None` (çağıran yok sayar)."""
    if len(raw_text) > _CONTROL_TEXT_MAX_CHARS:
        logger.debug("Voice WS: aşırı uzun kontrol mesajı yok sayıldı (%d karakter)", len(raw_text))
        return None
    try:
        payload = json.loads(raw_text)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    mtype = payload.get("type")
    if mtype in _CONTROL_TYPES_WITH_ON:
        if not isinstance(payload.get("on"), bool):
            logger.debug("Voice WS: %r mesajında `on` bool değil, yok sayıldı", mtype)
            return None
        return {"type": mtype, "on": payload["on"]}
    if mtype in _CONTROL_TYPES_BARE:
        return {"type": mtype}
    logger.debug("Voice WS: bilinmeyen kontrol mesajı tipi yok sayıldı: %r", mtype)
    return None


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


_prewarm_tasks: set[asyncio.Task] = set()


async def _prewarm_stt() -> None:
    """STT modelini ısıtır; hata yalnız loglanır (yan bağımlılık, bağlantıyı etkilemez)."""
    try:
        await get_stt_service().prewarm()
    except Exception as exc:  # STTError dahil — ısınma başarısızsa ilk sözce yükler
        logger.warning("STT ısınması başarısız (bağlantı etkilenmedi): %s", exc)


def _start_stt_prewarm() -> None:
    """RVOICE-STT-PREWARM-1: bağlantı kabulünde, beklemeden (fire-and-forget) ısınma başlatır."""
    if not settings.voice_stt_prewarm_on_connect:
        return
    try:
        task = asyncio.get_running_loop().create_task(_prewarm_stt(), name="voice-stt-prewarm")
    except Exception:
        logger.warning("STT ısınma görevi başlatılamadı", exc_info=True)
        return
    _prewarm_tasks.add(task)  # güçlü referans: görev çöp toplanmasın
    task.add_done_callback(_prewarm_tasks.discard)


@router.websocket(
    "/voice/ws",
    dependencies=[Depends(remote_rate_limit_guard_ws), Depends(cf_guard_ws), Depends(remote_origin_guard_ws)],
)
async def voice_ws(websocket: WebSocket) -> None:
    """Sesli asistan WS kanalı (RVOICE-3, plan §5.3-§5.4).

    Protokol — binary frame'ler ile JSON kontrol satırları karışık akar:
      İstemci → sunucu: binary frame = ses segmenti (wav ya da opus-webm/ogg,
        tek söz — biçim sunucuda içerikten tanınır, RVOICE-AUDIT-008);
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

    Sözce kuyruğu (RVOICE-WS-UTTERANCE-QUEUE-1): `utterance_end` ile biten
    segment satır içi beklenmez, bağlantı başına tek tüketicili sıralı
    `VoiceUtteranceQueue`'ya girer — STT/niyet sınıflandırması sürerken gelen
    `mute`/`passive`/`barge_in` hemen uygulanır; teyit akışları için sıra
    korunur. Mute açılınca sırada bekleyen sözceler düşer (işlenmekte olanın
    cevabı yine verilir); kuyruk doluysa yeni sözce hata mesajıyla reddedilir;
    bağlantı kapanınca tüketici iptal edilip beklenir.

    Görev yönlendirme + paralel oturum (RVOICE-5 §5.6): bağlantı başına tek
    bir `VoiceTaskRouter` örneği tutulur (`task_router`) — her yeni görev
    kendi paralel bridge session'ında çalışır, bkz. `_handle_utterance` docstring'i.

    Çoklu proje bağlamı (RVOICE-10 §5.6): bağlantı başına ayrıca bir
    `VoicePendingProjectFlow` örneği tutulur (`pending_project`) — sözdeki
    proje adı çözümlemesi belirsizse ("hangi proje?") veya hedef projede
    zaten iş sürüyorsa ("kuyruğa mı, paralel mi?") bekleyen teyidi taşır. Bkz.
    `features/voice/project_context.py` modül docstring'i.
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
    pending_project = VoicePendingProjectFlow()

    await websocket.accept()
    _start_stt_prewarm()
    # RVOICE-AUDIT-001: ham soket yerine yazım-serileştirici sarmalayıcı kaydedilir —
    # receive loop, VoiceMessenger push'u ve VoiceAnnouncer push'u aynı sokete
    # eşzamanlı yazabiliyor; kapanış sonrası geç push'lar da burada susturulur.
    sock = VoiceSocket(websocket)
    register_remote_socket(sock, "voice")
    await get_voice_messenger().flush_pending(sock)

    audio_buffer = bytearray()
    muted = False
    # RVOICE-AUDIT-008: boyut limiti aşılınca segmentin KALAN parçaları da
    # utterance_end'e kadar atılır — önceden buffer temizlenip sonraki chunk'lar
    # yeni bir (kırpık) segment gibi birikip STT'ye gidiyordu.
    discard_until_utterance_end = False
    # RVOICE-WS-UTTERANCE-QUEUE-1: sözceler tek tüketicili sıralı kuyruğa girer —
    # döngü STT/niyet sınıflandırmasını beklemez, kontrol mesajları hemen uygulanır.
    utterances = VoiceUtteranceQueue(
        lambda segment: _process_utterance(sock, segment, task_router, pending_project),
        max_pending=_MAX_PENDING_UTTERANCES,
    )

    try:
        await sock.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            touch_public_gate_activity()

            raw_bytes = message.get("bytes")
            if raw_bytes is not None:
                if muted or discard_until_utterance_end:
                    continue
                audio_buffer.extend(raw_bytes)
                if len(audio_buffer) > settings.voice_stt_max_bytes:
                    await sock.send_json({
                        "type": "error",
                        "message": t(
                            "voice.segment_too_large", _session_lang(_session()),
                            max_bytes=settings.voice_stt_max_bytes,
                        ),
                    })
                    audio_buffer.clear()
                    discard_until_utterance_end = True
                continue

            raw_text = message.get("text")
            if raw_text is None:
                continue
            payload = _parse_control_message(raw_text)
            if payload is None:
                continue

            mtype = payload["type"]
            if mtype == "mute":
                muted = payload["on"]
                if muted:
                    audio_buffer.clear()
                    discard_until_utterance_end = False
                    # Mute = "beni artık dinleme": sırada bekleyen sözceler düşer;
                    # işlenmekte olanın cevabı yine verilir (mute asistanı susturmaz).
                    dropped = utterances.drop_pending()
                    if dropped:
                        logger.info("Voice WS: mute ile %d bekleyen sözce düşürüldü", dropped)
                continue
            if mtype == "passive":
                set_voice_passive_mode(payload["on"])
                continue
            if mtype in ("barge_in", "cancel_tts"):
                # Gerçek TTS durdurma istemci tarafında (playback) uygulanır;
                # mute açıkken mikrofon zaten kapalı olduğundan anlamsız — no-op.
                continue
            if mtype == "utterance_end":
                if muted or discard_until_utterance_end or not audio_buffer:
                    audio_buffer.clear()
                    discard_until_utterance_end = False
                    continue
                segment = bytes(audio_buffer)
                audio_buffer.clear()
                if not utterances.submit(segment):
                    logger.info("Voice WS: sözce kuyruğu dolu, yeni sözce reddedildi")
                    await sock.send_json({"type": "error", "message": t("voice.utterance_queue_full", _session_lang(_session()))})
                continue
    except WebSocketDisconnect:
        logger.info("remote voice_ws: bağlantı kapandı")
    finally:
        # Tüketici, soket kapalı işaretlenip kaydı silinmeden ÖNCE durdurulur: iptal
        # edilen sözcenin yarım kalan gönderimi kayıtlı-ama-kapalı sokete düşmez.
        await utterances.aclose()
        sock.mark_closed()
        unregister_remote_socket(sock)
        # RVOICE-AUDIT-008: pasif mod bağlantı-yerel bir tercihtir (istemci her
        # açılışta yeniden bildirir); son voice soketi kapanınca global bayrak
        # sıfırlanır — aksi halde eski sekmenin "pasif" seçimi, sonraki oturum
        # bildirene kadar announcer'ı sessiz bırakıyordu.
        if not get_active_remote_sockets("voice"):
            set_voice_passive_mode(False)


def _session() -> dict | None:
    """Sahip oturumu (yoksa None)."""
    return get_session_mgr().get(settings.owner_id)


def _session_lang(session: dict | None) -> str:
    """Oturum dili; oturum yoksa "tr" (RVOICE-WS-LOCALE-1)."""
    return session.get("lang", "tr") if session else "tr"


async def _process_utterance(
    sock: VoiceSocket, segment: bytes, task_router: VoiceTaskRouter,
    pending_project: VoicePendingProjectFlow,
) -> None:
    """Sözce kuyruğunun işleyicisi: `_handle_utterance` + RVOICE-AUDIT-004 hata yanıtı.

    Resolver/concierge/DB hatası bağlantıyı da tüketiciyi de düşürmesin —
    kullanıcıya hata söyle, dinlemeye dön. Hata yanıtı da gönderilemezse
    (soket o an koptuysa) istisna kuyruğun son savunma hattında loglanır.
    """
    try:
        await _handle_utterance(sock, segment, task_router, pending_project)
    except Exception:
        logger.exception("Voice WS: söz işlenirken beklenmeyen hata")
        await sock.send_json({"type": "error", "message": t("voice.utterance_failed", _session_lang(_session()))})
        await sock.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})


async def _handle_utterance(
    websocket: VoiceSocket, audio_bytes: bytes, task_router: VoiceTaskRouter,
    pending_project: VoicePendingProjectFlow,
) -> None:
    """Bir söz segmentini STT'den geçirip görev yönlendirmesine sokar (RVOICE-4/RVOICE-5/RVOICE-10).

    Akış:
      1. STT ile metne çevir, transcript'i soket'e yolla.
      2. Bekleyen bir "detayını ister misin?" teyidi varsa (`VoiceMessenger.
         has_pending_detail()` — RVOICE-14, RVOICE-7'nin bilinçli olarak
         eklemediği takip akışı) bu söz doğrudan evet/hayır cevabı olarak
         yorumlanır. **RVOICE-QUALITY-2:** net evet/hayır içermeyen (belirsiz)
         bir cevapsa teyit sessizce temizlenir ama söz YUTULMAZ — `_resolve_
         pending_detail()` `False` döner, akış aşağıdaki adımlara düşer ve söz
         normal bir yeni söz gibi intent sınıflandırmasına girer (kök neden:
         önceden her belirsiz cevap "Tamam, detaya girmeyeyim." kalıbıyla
         yutuluyordu — kullanıcının asıl sorduğu şey hiç işlenmiyordu).
      3. Aksi halde bekleyen bir paralel-başlatma teyidi varsa (`task_router.
         has_pending_confirmation()`) bu söz doğrudan evet/hayır cevabı olarak
         yorumlanır; belirsiz cevapta aynı RVOICE-QUALITY-2 kuralıyla teyit
         temizlenir ve söz normal akışa düşer (`_resolve_pending_confirmation()`
         de simetrik olarak `bool` döner).
      4. Aksi halde bekleyen bir proje teyidi varsa (`pending_project.has_pending()` —
         "hangi proje?" veya "kuyruğa mı, paralel mi?", RVOICE-10 §5.6) bu söz o
         teyide cevap olarak yorumlanır.
      5. Aksi halde `VoiceConcierge.classify_intent()` STATUS/CANCEL/OTHER ayrımı yapar:
         - STATUS → `answer_status()`; ana Bridge turn'ü hiç başlamaz (RVOICE-4 §5.5).
         - CANCEL → `task_router.cancel_active()`; aktif paralel görev(ler) Bridge'de
           gerçekten durdurulur (RVOICE-5 §5.6).
         - OTHER (yeni görev/sohbet) → önce sözdeki proje adı çözümlenir
           (`VoiceProjectResolver`, RVOICE-10): belirsizse "hangi proje?" sorulur;
           hedef projede zaten iş sürüyorsa "kuyruğa mı, paralel mi?" sorulur;
           aksi halde meşgulse ve "sormadan paralel başlat" kapalıysa önce sesli
           teyit istenir; değilse görev `task_router.start()` ile kendi paralel
           `web_voice_*` oturumunda başlar — WS receive loop'u bloklanmaz.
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
    session = _session()
    lang = _session_lang(session)

    if get_voice_messenger().has_pending_detail():
        if await _resolve_pending_detail(websocket, text, sender, lang):
            return
        # Belirsiz cevap — teyit tüketildi ama söz işlenmedi, aşağıya düşer (RVOICE-QUALITY-2).

    if task_router.has_pending_confirmation():
        if await _resolve_pending_confirmation(websocket, task_router, pending_project, text, sender, session, lang):
            return
        # Belirsiz cevap — teyit tüketildi ama söz işlenmedi, aşağıya düşer (RVOICE-QUALITY-2).

    if pending_project.has_pending():
        await _resolve_pending_project(websocket, task_router, pending_project, text, sender, session, lang)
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

    # RVOICE-10: OTHER (yeni görev) — sözdeki proje adını çöz, "hangi proje?"/
    # "kuyruğa mı, paralel mi?" belirsizliklerini teyide düşür.
    resolution = await get_voice_project_resolver().classify(text)
    if resolution.kind is ProjectResolutionKind.AMBIGUOUS:
        pending_project.set_ambiguous(text, resolution.candidates)
        options = ", ".join(m.name for m in resolution.candidates)
        await get_voice_messenger().send_text(sender, t("voice.project_ambiguous", lang, options=options))
        await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
        return

    match = resolution.match if resolution.kind is ProjectResolutionKind.MATCHED else None
    if await _ask_project_conflict_if_any(websocket, pending_project, text, match, sender, lang):
        return

    if task_router.is_busy() and not get_voice_auto_parallel_enabled():
        pending_project.busy_confirm_match = match
        task_router.set_pending_confirmation(text)
        active = task_router.active_summary() or text
        await get_voice_messenger().send_text(sender, t("voice.parallel_confirm", lang, active=active))
        await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
        return

    _start_voice_task(task_router, text, sender, session, lang, match=match)
    await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})


async def _ask_project_conflict_if_any(
    websocket: VoiceSocket, pending_project: VoicePendingProjectFlow, text: str,
    match: ProjectMatch | None, sender: str, lang: str,
) -> bool:
    """Çözümlenen proje zaten aktif bir göreve sahipse teyit sorar, aksi halde False döner
    (RVOICE-10 §5.6 — "Aynı proje çakışma koruması"; farklı projeler serbestçe paralel çalışır)."""
    if match is None:
        return False
    conflict = get_voice_task_registry().active_for_project(match.project_id)
    if conflict is None:
        return False
    pending_project.set_conflict(text, match)
    await get_voice_messenger().send_text(
        sender, t("voice.project_conflict_confirm", lang, project=match.name, active=conflict.text)
    )
    await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
    return True


async def _resolve_pending_detail(
    websocket: VoiceSocket, reply_text: str, sender: str, lang: str,
) -> bool:
    """Bekleyen "detayını ister misin?" teyidini bu sözle çözer (RVOICE-14, RVOICE-QUALITY-2).

    RVOICE-7'nin bilinçli olarak eklemediği üçüncü pending dal — bkz.
    EXECUTORS_COMMENTS.md RVOICE-7 notu. `VoiceMessenger.send_text()` uzun bir
    "done" cevabını TTS için kısalttığında tam metni kendi içinde saklar
    (`_pending_detail`); burada `VoiceTaskRouter.classify_confirmation_reply()`
    (aynı evet/hayır regex'i, `task_router.py`'deki teyit akışıyla simetrik)
    ile yorumlanır. Evetse tam metin `speak_full_detail()` ile kısaltılmadan
    sesli okunur; net "hayır" cevabında kalıp red mesajı okunur.

    **RVOICE-QUALITY-2 (kök neden düzeltmesi):** eskiden ne evet ne hayır
    içeren belirsiz bir cevap da "hayır" sayılıp söylenen şey hiç işlenmeden
    "Tamam, detaya girmeyeyim." kalıbıyla yutuluyordu — kullanıcı bu sırada
    tamamen alakasız yeni bir şey sorduysa (ki teyit kısa süre sonra sorulduğu
    için sık rastlanan durum) cevabı hiç alamıyordu. Artık belirsiz cevapta
    teyit yine burada tüketilir (bir daha sorulmaz) ama `False` dönülür —
    çağıran (`_handle_utterance`) sözü normal intent sınıflandırmasına düşürür.

    Döner: `True` → teyit tüketildi ve yanıt+state zaten gönderildi (çağıran
    dönmeli). `False` → belirsiz cevap, teyit temizlendi ama henüz hiçbir şey
    gönderilmedi (çağıran sözü normal akışa düşürmeli).
    """
    messenger = get_voice_messenger()
    pending_text = messenger.pop_pending_detail()
    confirmed = VoiceTaskRouter.classify_confirmation_reply(reply_text)
    if confirmed is None:
        return False
    if confirmed and pending_text is not None:
        await messenger.speak_full_detail(pending_text)
    else:
        await messenger.send_text(sender, t("voice.detail_declined", lang))
    await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
    return True


async def _resolve_pending_confirmation(
    websocket: VoiceSocket, task_router: VoiceTaskRouter, pending_project: VoicePendingProjectFlow,
    reply_text: str, sender: str, session: dict | None, lang: str,
) -> bool:
    """Bekleyen paralel-başlatma teyidini bu sözle çözer (evet/hayır/belirsiz — RVOICE-5 §5.6, RVOICE-QUALITY-2).

    `pending_project.busy_confirm_match`: teyit sözdeki bir projeye bağlıysa
    (RVOICE-10) o proje bilgisini `_start_voice_task`'e taşımak için kullanılır
    — `task_router`'ın kendisi proje kavramından habersizdir (SRP).

    Net "hayır" cevabında güvenli varsayılan korunur: iş başlatılmaz, kalıp red
    mesajı okunur (yanlış anlaşılan sözün habersiz iş başlatmasını önleme amaçlı
    teyit varsayılan AÇIK kalır). **RVOICE-QUALITY-2:** ne evet ne hayır içeren
    belirsiz bir cevap artık aynı red kalıbına düşmüyor — teyit burada tüketilir
    (bir daha sorulmaz, `busy_confirm_match` da temizlenir) ama söz işlenmeden
    atılmaz: `False` dönülür, çağıran sözü normal intent sınıflandırmasına
    düşürür (kök neden: teyit kısa süre sonra sorulduğundan kullanıcının hemen
    ardından söylediği tamamen alakasız bir soru daima bu kalıp cevaba
    yutuluyordu).

    Döner: `True` → teyit tüketildi ve yanıt+state zaten gönderildi (çağıran
    dönmeli). `False` → belirsiz cevap, teyit temizlendi ama henüz hiçbir şey
    gönderilmedi (çağıran sözü normal akışa düşürmeli).
    """
    pending_text = task_router.pop_pending_confirmation()
    match = pending_project.busy_confirm_match
    pending_project.busy_confirm_match = None
    confirmed = VoiceTaskRouter.classify_confirmation_reply(reply_text)
    if confirmed is None:
        return False
    if confirmed and pending_text is not None:
        _start_voice_task(task_router, pending_text, sender, session, lang, match=match)
    else:
        await get_voice_messenger().send_text(sender, t("voice.parallel_declined", lang))
    await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
    return True


async def _resolve_pending_project(
    websocket: VoiceSocket, task_router: VoiceTaskRouter, pending_project: VoicePendingProjectFlow,
    reply_text: str, sender: str, session: dict | None, lang: str,
) -> None:
    """Bekleyen "hangi proje?" veya "kuyruğa mı, paralel mi?" teyidini bu sözle çözer (RVOICE-10 §5.6)."""
    kind, orig_text, candidates, match = pending_project.pop()

    if kind == "ambiguous":
        resolved = VoicePendingProjectFlow.match_candidate_by_reply(reply_text, candidates)
        if resolved is None:
            await get_voice_messenger().send_text(sender, t("voice.project_ambiguous_retry", lang))
            await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
            return
        if await _ask_project_conflict_if_any(websocket, pending_project, orig_text, resolved, sender, lang):
            return
        if task_router.is_busy() and not get_voice_auto_parallel_enabled():
            pending_project.busy_confirm_match = resolved
            task_router.set_pending_confirmation(orig_text)
            active = task_router.active_summary() or orig_text
            await get_voice_messenger().send_text(sender, t("voice.parallel_confirm", lang, active=active))
        else:
            _start_voice_task(task_router, orig_text, sender, session, lang, match=resolved)
        await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
        return

    if kind == "conflict" and match is not None:
        decision = VoicePendingProjectFlow.classify_queue_or_parallel(reply_text)
        if decision == "parallel":
            _start_voice_task(task_router, orig_text, sender, session, lang, match=match)
        else:
            # Belirsiz cevap → güvenli varsayılan: kuyruğa al (dosya/git çakışması riskini önceliklendir).
            get_voice_task_registry().enqueue(
                match.project_id, QueuedVoiceTask(orig_text, sender, session, lang, match)
            )
            await get_voice_messenger().send_text(sender, t("voice.project_queued", lang, project=match.name))
        await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})
        return

    # Teorik olarak ulaşılmaz (pending_project.has_pending() zaten kontrol edildi).
    await websocket.send_json({"type": "state", "listening": True, "thinking": False, "speaking": False})


def _start_voice_task(
    task_router: VoiceTaskRouter, text: str, sender: str, session: dict | None, lang: str,
    match: ProjectMatch | None = None,
) -> None:
    """Yeni bir görevi kendi paralel `web_voice_*` bridge session'ında başlatır (RVOICE-5 §5.6).

    V1 minimal döngüde (RVOICE-3) bu çağrı `voice_ws`'in receive loop'unu
    doğrudan bloklardı (`await`); artık `task_router.start()` ile
    `asyncio.create_task()` üzerinden PARALEL çalışır — kullanıcı iş sürerken
    yeni bir söz (örn. "dur") söyleyebilir.

    RVOICE-10: `match` doluysa görev `VoiceTaskRegistry`'ye proje bağlı olarak
    kaydedilir ve `voice_task_project_context()` ile Bridge'e AÇIKÇA bildirilir
    (global `active_context.json`'a bel bağlanmaz — bkz. `project_context.py`
    modül docstring'i). Görev bitince aynı proje için kuyrukta bekleyen bir
    görev varsa otomatik başlatılır (`_start_next_queued_task`).
    """
    msg_id = f"voice_{uuid.uuid4().hex}"

    async def _run(session_id: str) -> None:
        registry = get_voice_task_registry()
        registry.register(session_id, text, match)
        status = VoiceTaskStatus.DONE
        project_ctx = (
            {"id": match.project_id, "name": match.name, "path": match.path} if match else None
        )
        try:
            with web_channel_context(session_id), voice_task_project_context(project_ctx):
                ctx = _GuardContext(
                    sender=sender, msg_id=msg_id, msg_type="text",
                    msg={"text": {"body": text}}, lang=lang,
                )
                if (await _voice_guard_chain.check(ctx)).passed:
                    await _dispatcher.handle_common_message(
                        sender, msg_id, "text", session,
                        InboundMessage(text=text, reply_id="", extra_desc="", raw_payload=None),
                    )
        except asyncio.CancelledError:
            status = VoiceTaskStatus.CANCELLED
            raise
        except Exception:
            status = VoiceTaskStatus.FAILED
            raise
        finally:
            registry.finish(session_id, status)
            if match is not None:
                if status is VoiceTaskStatus.CANCELLED:
                    # RVOICE-AUDIT-001: "dur" dendiğinde kuyruktaki görev kendiliğinden
                    # başlamamalı — kullanıcı işi durdurdu, sırayı da düşürüyoruz.
                    dropped = registry.clear_queue(match.project_id)
                    if dropped:
                        logger.info(
                            "Voice: iptal sonrası %s projesinin kuyruğu boşaltıldı (%d görev)",
                            match.name, dropped,
                        )
                else:
                    # İptal (CancelledError) yolunda await etmek görevin kendi
                    # iptalini yutabilir; yalnızca normal bitişte sıradakini başlat.
                    await _start_next_queued_task(task_router, match.project_id)

    task_router.start(text, _run)


async def _start_next_queued_task(task_router: VoiceTaskRouter, project_id: str) -> None:
    """Bir görev bitince aynı projede kuyrukta bekleyen bir görev varsa başlatır (RVOICE-10 §5.6)."""
    queued = get_voice_task_registry().pop_queued(project_id)
    if queued is None:
        return
    try:
        await get_voice_messenger().send_text(
            queued.sender, t("voice.project_queue_starting", queued.lang, project=queued.match.name)
        )
    except Exception:
        pass
    _start_voice_task(task_router, queued.text, queued.sender, queued.session, queued.lang, match=queued.match)
