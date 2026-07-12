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

    async def send_text(self, to: str, text: str) -> None:
        tts_tokens: list[str] = []
        from ...features.voice.announcer import get_voice_announcer
        announcer = get_voice_announcer()
        if announcer.should_speak():
            lang = self._resolve_lang(to)
            speak_text = announcer.shape_for_speech(text, kind="done", lang=lang)
            try:
                from ...features.voice.tts_service import get_tts_service
                tts_tokens = await get_tts_service().synthesize_sentences(speak_text)
            except Exception as exc:
                logger.warning(
                    "VoiceMessenger: TTS sentezi başarısız (frontend fallback kullanacak): %s", exc,
                )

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
