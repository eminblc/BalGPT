"""VoiceUtteranceQueue — `/remote/voice/ws` bağlantısı için sıralı sözce kuyruğu (RVOICE-WS-UTTERANCE-QUEUE-1).

Neden var: `voice_ws` alma döngüsü bir sözceyi (STT + niyet sınıflandırması,
1-4 sn) satır içi `await` ile işlerken o sürede gelen `mute`/`passive`/
`barge_in` mesajları kuyrukta bekliyordu — kullanıcı mikrofonu kapattığında ya
da sözü kestiğinde sunucu bunu gecikmeyle görüyordu. Düz `create_task` de
yetmez: teyit akışları (detay / paralel / proje seçimi) sözcelerin SIRAYLA
işlenmesine dayanır ("hangi proje?" sorusunun cevabı, sorudan önce
işlenemez).

Bu sınıf yalnız sıralama + yaşam döngüsünden sorumludur (SRP):
  - bağlantı başına TEK tüketici görev → sözceler geliş sırasıyla, iç içe
    geçmeden işlenir;
  - sınırlı kapasite (`max_pending`, işlenmekte olan hariç) → dolunca
    `submit()` `False` döner, çağıran kullanıcıya söyler (her sözce ~2 MB'a
    kadar ses; sınırsız birikim bellek tüketir, ayrıca dakikalar sonra
    cevaplanan eski sözler kullanıcıya anlamsız gelir);
  - `drop_pending()` → henüz işlenmeye başlamamış sözceleri düşürür (mute);
  - tüketicide kaçan istisna loglanır, tüketici ÖLMEZ (son savunma hattı —
    kullanıcıya hata söyleme işi çağıranın `handler`'ındadır);
  - `aclose()` → tüketici iptal edilir ve beklenir; idempotent.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

UtteranceHandler = Callable[[bytes], Awaitable[None]]


class VoiceUtteranceQueue:
    """Tek tüketicili, sınırlı, sıralı sözce kuyruğu. Çalışan bir event loop içinde kurulmalı."""

    def __init__(self, handler: UtteranceHandler, *, max_pending: int) -> None:
        if max_pending < 1:
            raise ValueError("max_pending >= 1 olmalı")
        self._handler = handler
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=max_pending)
        self._closed = False
        self._consumer = asyncio.create_task(self._consume(), name="voice-utterance-consumer")

    def submit(self, segment: bytes) -> bool:
        """Sözceyi sıraya koyar. Kuyruk doluysa ya da kapandıysa `False` (sözce düşer)."""
        if self._closed:
            return False
        try:
            self._queue.put_nowait(segment)
        except asyncio.QueueFull:
            return False
        return True

    def drop_pending(self) -> int:
        """İşlenmeye başlamamış sözceleri düşürür; işlenmekte olan etkilenmez. Düşen sayısını döner."""
        dropped = 0
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return dropped
            self._queue.task_done()
            dropped += 1

    async def aclose(self) -> None:
        """Tüketiciyi iptal eder ve bitmesini bekler; bekleyen sözceler atılır. İdempotent."""
        self._closed = True
        self.drop_pending()
        if self._consumer.done():
            return
        self._consumer.cancel()
        try:
            await self._consumer
        except asyncio.CancelledError:
            # Tüketicinin kendi iptali beklenen sonuç; çağıranın (voice_ws) iptali ise yutulmaz.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
        except Exception:
            # Tüketici iptal sırasında başka bir istisnayla biterse kapanışa sızmasın.
            logger.exception("VoiceUtteranceQueue: tüketici kapanırken istisnayla bitti")

    async def _consume(self) -> None:
        while True:
            segment = await self._queue.get()
            try:
                await self._handler(segment)
            except Exception:
                logger.exception("VoiceUtteranceQueue: sözce işleyicisi istisnayla bitti; tüketici sürüyor")
            finally:
                self._queue.task_done()
