"""Voice WS (`/remote/voice/ws`) için mesajlaşma adaptörü — RVOICE-3.

`WebMessenger`'ın (`web_messenger.py`) chat'e özgü kardeşidir: aynı
tek-kullanıcı tasarım deseni + kuyruk mantığı; farkı `send_text()` çağrısında
düz metni `{"type":"text",...}` yerine TTS token'larıyla birlikte
`{"type":"reply","text":...,"tts":[token,...],"source":"chat"}` biçiminde
(plan §5.3) `get_active_remote_sockets("voice")` soketine push etmesidir.

Dispatcher/guard zinciri tarafında hiçbir değişiklik gerekmez:
`messenger_factory.get_messenger()` aktif web oturumu bir `web_voice_*`
session_id'siyse bu adaptörü döner, böylece WhatsApp/Telegram/chat ile AYNI
`_dispatcher.handle_common_message()` akışı sesli görevler için de
değişmeden kullanılır (bkz. `routers/remote/_voice.py`).

TTS sentezi başarısız olursa (`TTSError` — Piper kurulu değil/model eksik)
`tts` alanı boş liste olarak gönderilir; frontend planlanan `speechSynthesis`
fallback'ine döner (RVOICE-2 §5.2 — bu adaptörün sorumluluğu değildir).

RVOICE-7 (plan §5.7): TTS'e verilecek metin `VoiceAnnouncer.shape_for_speech()`
ile `kind="done"` olarak şekillendirilir — kısa cevaplar aynen, uzun cevaplar
"detayını ister misin?" istemiyle özetlenerek seslendirilir (ekrana giden
`text` alanı TAM metin olarak kalır, yalnızca sentezlenen ses kısaltılır).
Pasif mod açıkken (`VoiceAnnouncer.should_speak()` False) TTS sentezi hiç
yapılmaz — `tts` boş liste döner, frontend fallback'e düşmez çünkü yanıt zaten
sessiz kalması gereken bir olaydır (metin yine de transcript'e düşer).

RVOICE-14: RVOICE-7 bilinçli olarak "detayını ister misin?" sorusuna verilen
"evet" cevabını işleyen bir takip akışı eklememişti (bkz. EXECUTORS_COMMENTS.md
RVOICE-7 notu — "evet" o zamana kadar yeni bir OTHER niyetli söz gibi
işleniyordu). Bu sınıf artık `send_text()` içinde TTS için kısaltılan tam
metni `_pending_detail`'de saklar (`has_pending_detail`/`pop_pending_detail`);
bir sonraki söz `routers/remote/_voice.py::_resolve_pending_detail()` tarafından
evet/hayır olarak yorumlanır — evetse `speak_full_detail()` tam metni sesli
okur (TTS kısaltması bu kez uygulanmaz).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from ...guards.runtime_state import get_active_remote_sockets

logger = logging.getLogger(__name__)

# WMSG-1 (web_messenger.py) ile simetrik: bağlantı hiç kurulmazsa kuyruğun
# sınırsız büyümesini önle. Voice tek-oturumlu olduğundan daha küçük tutulur.
_MAX_QUEUE_SIZE = 50


class VoiceMessenger:
    """`/remote/voice/ws` için mesajlaşma adaptörü — yalnızca `AbstractMessenger` (send_text).

    Buton/liste/medya gerektiren akışlar (menü, wizard) sesli görevlerde
    beklenmez; `InteractiveMessenger`/`MediaMessenger` kasıtlı olarak implemente
    edilmez — ISP kapasite kontrolü (`isinstance(messenger, InteractiveMessenger)`)
    diğer çağıranların bu durumda otomatik olarak düz metne düşmesini sağlar.
    """

    def __init__(self) -> None:
        self._queue: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()
        self._pending_detail: str | None = None

    async def send_text(self, to: str, text: str) -> None:
        tts_tokens: list[str] = []
        pending_detail: str | None = None
        stripped_full = text.strip()
        from ...features.voice.announcer import get_voice_announcer
        announcer = get_voice_announcer()
        if announcer.should_speak():
            lang = self._resolve_lang(to)
            speak_text = announcer.shape_for_speech(text, kind="done", lang=lang)
            if speak_text != stripped_full:
                # RVOICE-14: TTS "detayını ister misin?" istemine kısaltıldı —
                # tam metni bir sonraki "evet" sözü için sakla.
                pending_detail = text
            try:
                from ...features.voice.speech_text_normalizer import normalize_for_speech
                from ...features.voice.tts_service import get_tts_service
                clean_text = normalize_for_speech(speak_text, lang=lang)
                tts_tokens = await get_tts_service().synthesize_sentences(clean_text)
            except Exception as exc:
                logger.warning(
                    "VoiceMessenger: TTS sentezi başarısız (frontend fallback kullanacak): %s", exc,
                )

        # Her `send_text()` çağrısı önceki bekleyen detay teyidini geçersiz
        # kılar — yalnızca EN SON "done" cevabına ait teyit anlamlıdır.
        self._pending_detail = pending_detail

        await self._deliver({
            "type": "reply", "text": text, "tts": tts_tokens, "source": "chat",
        })

    def has_pending_detail(self) -> bool:
        return self._pending_detail is not None

    def pop_pending_detail(self) -> str | None:
        text = self._pending_detail
        self._pending_detail = None
        return text

    async def speak_full_detail(self, text: str) -> None:
        """RVOICE-14: "detayını ister misin?" sorusuna "evet" cevabı için tam metni sesli okur.

        `text` önceki `send_text()` çağrısında zaten TAM olarak ekrana/transcript'e
        düşmüştü (`shape_for_speech` yalnızca TTS'i kısaltmıştı) — burada aynı tam
        metin `reply` olarak tekrar gönderilir, bu kez TTS de kısaltılmadan (tüm
        metin) sentezlenir.
        """
        try:
            from ...features.voice.speech_text_normalizer import normalize_for_speech
            from ...features.voice.tts_service import get_tts_service
            clean_text = normalize_for_speech(text, lang="tr")
            tts_tokens = await get_tts_service().synthesize_sentences(clean_text)
        except Exception as exc:
            logger.warning("VoiceMessenger: detay TTS sentezi başarısız: %s", exc)
            tts_tokens = []
        await self._deliver({
            "type": "reply", "text": text, "tts": tts_tokens, "source": "chat",
        })

    @staticmethod
    def _resolve_lang(to: str) -> str:
        """`to` (owner id) için oturum dilini okur; bulunamazsa 'tr' varsayılanına döner."""
        try:
            from ...guards import get_session_mgr
            session = get_session_mgr().get(to)
            return session.get("lang", "tr") if session else "tr"
        except Exception:
            return "tr"

    async def _deliver(self, payload: dict[str, Any]) -> None:
        sockets = get_active_remote_sockets("voice")
        if not sockets:
            await self._enqueue(payload)
            return
        for ws in sockets:
            try:
                await ws.send_json(payload)
            except Exception as exc:
                logger.warning("VoiceMessenger: soket gönderimi başarısız, kuyruklanıyor: %s", exc)
                await self._enqueue(payload)

    async def _enqueue(self, payload: dict[str, Any]) -> None:
        async with self._lock:
            self._queue.append(payload)
            if len(self._queue) > _MAX_QUEUE_SIZE:
                self._queue.pop(0)

    async def flush_pending(self, websocket: Any) -> None:
        """Yeni kabul edilen bir voice WS bağlantısına kuyruktaki mesajları sırayla gönderir."""
        async with self._lock:
            pending, self._queue = self._queue, []
        for payload in pending:
            try:
                await websocket.send_json(payload)
            except Exception as exc:
                logger.warning("VoiceMessenger: flush_pending gönderimi başarısız: %s", exc)
                async with self._lock:
                    self._queue.append(payload)
