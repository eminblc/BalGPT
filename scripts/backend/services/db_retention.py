"""DbRetentionService — log tablolarının periyodik budanması (BUG-DATA-3).

`BridgeMonitor` / `ModelCatalogRefresher` ile aynı desen: `asyncio` arka plan
döngüsü, `main.py` lifespan'dan `start()`/`stop()` ile yönetilir.

*Hangi* tabloların nasıl budanacağı bu sınıfın sorumluluğu değildir —
`store/repositories/retention_repo.py` içindeki `RETENTION_POLICIES` (satır
silme) ve `REDACTION_POLICIES` (kolon boşaltma, AUDIT-008) belirler. Tabloya
özel pencereler de orada tanımlıdır; buradaki `retention_days` yalnızca genel
pencere ve tüm budamanın kill-switch'idir. Burada yalnızca zamanlama vardır.

Not: DELETE sonrası SQLite dosyası küçülmez; boşalan sayfalar sonraki INSERT'ler
tarafından yeniden kullanılır. Yani dosya sabit bir noktada plato yapar
(sınırsız büyüme durur). Dosyayı fiilen küçültmek isteyen `VACUUM` çalıştırmalı;
VACUUM tüm DB'yi kilitlediği için otomatik döngüde kasıtlı olarak yapılmaz.
"""
from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)

# Startup yoğunluğu geçtikten sonra ilk budama denemesi (saniye).
_INITIAL_DELAY_SECONDS = 60.0


class DbRetentionService:
    """Süresi dolmuş log kayıtlarını periyodik silen arka plan servisi.

    Args:
        retention_days:  Saklama penceresi (gün). 1'den küçükse budama yapılmaz.
        interval_hours:  Budama döngüsünün tekrar aralığı (saat).
        initial_delay:   İlk budamadan önce beklenecek süre (saniye).
    """

    def __init__(
        self,
        retention_days: int,
        interval_hours: int,
        initial_delay: float = _INITIAL_DELAY_SECONDS,
    ) -> None:
        self._retention_days = retention_days
        self._interval = max(1, interval_hours) * 3600
        self._initial_delay = initial_delay
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        """Arka plan budama görevini başlat."""
        self._task = asyncio.create_task(self._loop())
        logger.info(
            "DbRetentionService başlatıldı (retention=%d gün, interval=%ds)",
            self._retention_days, self._interval,
        )

    async def stop(self) -> None:
        """Budama görevini iptal et ve tamamlanmasını bekle."""
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    # ── İç döngü ──────────────────────────────────────────────────

    async def _loop(self) -> None:
        await asyncio.sleep(self._initial_delay)
        while True:
            try:
                await self.prune_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Döngü ölmesin — bir sonraki turda tekrar denenir.
                logger.error("DbRetentionService budama hatası: %s", exc, exc_info=True)
            await asyncio.sleep(self._interval)

    async def prune_once(self) -> dict[str, int]:
        """Tek bir budama turu çalıştırır; etkilenen kayıt sayılarını döndürür.

        Budanacak bir şey yoksa sessizdir (log gürültüsü yapmaz).
        """
        from ..store.repositories.retention_repo import prune_expired

        pruned = await prune_expired(self._retention_days)
        if pruned:
            # `tablo=N` → silinen satır, `tablo.kolon=N` → boşaltılan kolon (AUDIT-008).
            logger.info(
                "DB retention: budama tamamlandı (genel pencere %d gün) — %s",
                self._retention_days,
                ", ".join(f"{key}={n}" for key, n in sorted(pruned.items())),
            )
        return pruned
