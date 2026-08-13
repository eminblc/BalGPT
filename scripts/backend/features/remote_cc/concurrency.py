"""`POST /remote-cc/chat` eşzamanlılık kapağı (RCC-CAP-1, SRP).

## Ölçülen risk

`/chat` her çağrıda `asyncio.create_task(_run_chat_job(...))` ile bir Bridge
`/query` başlatıyordu ve bunun ÜST SINIRI YOKTU. Her Bridge sorgusu bir Claude
Code CLI süreci doğurur; ölçüm: ~80 süreç kullanılabilir RAM'i tüketiyor ve
mevcut 60/dk IP rate-limit tavanında bu ~80 saniyede erişilebiliyor. OOM
killer'ın ilk kurbanları `personal-agent` ve Bridge — yani `/restart`
zincirinin ta kendisi, owner'in makineye tek erişim yolu.

Aynı `conversation_id`'ye gelen eş zamanlı çağrılar zaten session kilidiyle
(RCC-CHAT-LOCK-1) sıralanıyordu; kapatılmayan delik FARKLI
`conversation_id`'lerdi — her biri kendi kilidini alıp paralel süreç açıyordu.

## Model: kuyruk, 429 değil (bir yere kadar)

`/chat` zaten bir **job** API'si: istemci `queued` durumunu görüp
`GET /jobs/{id}` ile bekliyor. Bu yüzden kapak dolduğunda doğru davranış
isteği reddetmek değil, job'ı `queued` bırakmaktır — `rcc` tarafında hiçbir
değişiklik gerekmez, mevcut polling akışı aynen çalışır.

Ama kuyruk da sınırsız olamaz: bekleyen her job bir DB satırı + bir asyncio
task demektir; sınırsız kuyruk, süreç patlamasını bellek patlamasına
çevirirdi. Bu yüzden iki sayı vardır:

  - `REMOTE_CC_CHAT_MAX_CONCURRENT` (varsayılan **2**) — aynı anda Bridge'e
    giden `/chat` sorgusu. Varsayılan bilinçli olarak düşük: bu kanalda canlı
    bir kullanıcı beklemiyor, gecikme ucuz; OOM pahalı.
  - `REMOTE_CC_CHAT_MAX_QUEUED` (varsayılan **8**) — çalışanların ÜSTÜNE
    beklemeye alınabilecek job sayısı. Bu da dolarsa `POST /chat` **429**
    döner (`Retry-After: 30`).

`rcc` istemcisi için sözleşme: `status=queued` normaldir, beklemeye devam et;
**429** ise sunucu doygun demektir — `Retry-After` kadar bekleyip aynı isteği
yeniden gönder (job oluşturulmadı, tekrar göndermek güvenlidir).

Bu sınır yalnızca `/chat` içindir. `backlog_run` gibi tool'ların kendi
eşzamanlılık mantığı vardır ve Bridge tarafındaki global spawn tavanı
(`server.js`, `BRIDGE_MAX_CONCURRENT_QUERIES`) her iki yolu da kapsayan
ikinci ve bağımsız bir kapaktır — bu modül tek savunma hattı değildir.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

logger = logging.getLogger(__name__)


class RemoteCcChatLimiter:
    """Eşzamanlı `/chat` Bridge sorgusu + bekleyen job sayısını sınırlar.

    Kullanım (iki adım, bilerek ayrı):
      1. Route: `if not limiter.admit(): -> 429` — job DB'ye yazılmadan ÖNCE.
      2. Arka plan görevi: `async with limiter.run_slot(): ...` — Bridge
         çağrısını saran bölüm; çıkışta hem koşu yuvası hem kabul sayacı
         serbest kalır.

    `admit()` senkrondur: route handler'ın kuyruk kararını `await` etmeden,
    yarış olmadan vermesi için.
    """

    def __init__(self, max_concurrent: int, max_queued: int) -> None:
        self._max_concurrent = max(1, int(max_concurrent))
        self._max_queued = max(0, int(max_queued))
        self._semaphore = asyncio.Semaphore(self._max_concurrent)
        self._admitted = 0          # çalışan + bekleyen
        self._running = 0

    # ── Kapasite ─────────────────────────────────────────────────

    @property
    def capacity(self) -> int:
        """Aynı anda sistemde bulunabilecek toplam job (çalışan + bekleyen)."""
        return self._max_concurrent + self._max_queued

    def admit(self) -> bool:
        """Yeni bir job için yer ayır. Doluysa False (çağıran 429 döner)."""
        if self._admitted >= self.capacity:
            logger.warning(
                "remote_cc chat: eşzamanlılık kapağı dolu — admitted=%d capacity=%d",
                self._admitted, self.capacity,
            )
            return False
        self._admitted += 1
        return True

    def discard(self) -> None:
        """`admit()` sonrası job hiç başlatılamadıysa yeri geri ver."""
        self._admitted = max(0, self._admitted - 1)

    @asynccontextmanager
    async def run_slot(self):
        """Koşu yuvası — dolu ise sırada bekler (job `queued` kalır)."""
        await self._semaphore.acquire()
        self._running += 1
        try:
            yield
        finally:
            self._running -= 1
            self._semaphore.release()
            self.discard()

    def stats(self) -> dict:
        return {
            "running": self._running,
            "admitted": self._admitted,
            "max_concurrent": self._max_concurrent,
            "max_queued": self._max_queued,
        }


_limiter: RemoteCcChatLimiter | None = None


def get_remote_cc_chat_limiter() -> RemoteCcChatLimiter:
    """Modül düzeyinde singleton — ayarlar ilk kullanımda okunur."""
    global _limiter
    if _limiter is None:
        from ...config import settings

        _limiter = RemoteCcChatLimiter(
            settings.remote_cc_chat_max_concurrent,
            settings.remote_cc_chat_max_queued,
        )
        logger.info(
            "remote_cc chat limiter: max_concurrent=%d max_queued=%d",
            settings.remote_cc_chat_max_concurrent, settings.remote_cc_chat_max_queued,
        )
    return _limiter


def reset_remote_cc_chat_limiter() -> None:
    """Testler için singleton'ı sıfırlar (ayarlar yeniden okunur)."""
    global _limiter
    _limiter = None


__all__ = [
    "RemoteCcChatLimiter",
    "get_remote_cc_chat_limiter",
    "reset_remote_cc_chat_limiter",
]
