"""Honeypot bildirim baskılayıcı (HONEY-3) — SRP: tek iş = bildirim kararı.

Loopback (tünel) peer'lar artık banlanmadığı için (HONEY-1,
`honeypot_router.py`) eski "IP zaten banlıysa bildirim gönderme" dedup'u
(REMOTE-NOTIF-DEDUP-1) tünel trafiğinde hiç devreye girmez — her honeypot
isteği ayrı Telegram mesajı üretirdi. Botlar tipik olarak saniyeler içinde
onlarca yolu tarar; bu sınıf bildirimi iki katmanla sınırlar:

1. **Dedup** — aynı (ham peer, cf-connecting-ip) çifti pencere içinde yalnızca
   bir kez bildirilir. `cf-connecting-ip` DOĞRULANMAMIŞTIR (spoof edilebilir,
   bkz. `honeypot_router._client_ip` gerekçesi) — bu yüzden yalnızca bildirim
   dedup anahtarında kullanılır, ban kararına ASLA girmez.
2. **Global tavan** — spoof edilen `cf-connecting-ip` değerleri dedup'u sonsuz
   aşabileceğinden, kayan pencere başına en fazla N bildirim gönderilir.
   Tavan aşıldığında pencere başına tek bir "bastırıldı" bildirimi gider,
   sonrası yalnızca loglanır (log HİÇBİR zaman bastırılmaz).

Durum in-memory'dir (restart'ta sıfırlanır) — honeypot tetiklemeleri nadir
olduğundan restart sonrası olası tek fazladan bildirim kabul edilebilir.
"""
from __future__ import annotations

import time


class HoneypotNotifyThrottle:
    """Bildirim kararı: NOTIFY / NOTIFY_MUTED (tavan doldu uyarısı) / SILENT.

    Tüm durum tek event-loop üzerinde senkron `decide()` çağrısıyla mutasyona
    uğrar (await yok) — ayrıca kilit gerekmez.
    """

    NOTIFY = "notify"
    NOTIFY_MUTED = "notify_muted"
    SILENT = "silent"

    def __init__(
        self,
        dedup_window_seconds: float = 24 * 60 * 60,
        cap_window_seconds: float = 60 * 60,
        cap_max_notifications: int = 5,
    ) -> None:
        self._dedup_window = dedup_window_seconds
        self._cap_window = cap_window_seconds
        self._cap_max = cap_max_notifications
        self._seen: dict[str, float] = {}
        self._sent_at: list[float] = []
        self._muted_notice_at: float | None = None

    @property
    def cap_max(self) -> int:
        return self._cap_max

    @property
    def cap_window_minutes(self) -> int:
        return int(self._cap_window // 60)

    def decide(self, dedup_key: str, now: float | None = None) -> str:
        now = time.time() if now is None else now
        self._purge(now)
        if dedup_key in self._seen:
            return self.SILENT
        self._seen[dedup_key] = now
        if len(self._sent_at) < self._cap_max:
            self._sent_at.append(now)
            return self.NOTIFY
        if self._muted_notice_at is None or now - self._muted_notice_at >= self._cap_window:
            self._muted_notice_at = now
            return self.NOTIFY_MUTED
        return self.SILENT

    def _purge(self, now: float) -> None:
        self._seen = {
            key: ts for key, ts in self._seen.items() if now - ts < self._dedup_window
        }
        self._sent_at = [ts for ts in self._sent_at if now - ts < self._cap_window]
