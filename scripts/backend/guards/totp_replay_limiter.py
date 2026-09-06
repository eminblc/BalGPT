"""TOTP replay reddi sayacı — AUDIT-009 (SRP).

SEC-AUTH-3'ten beri tüketilmiş bir kodun tekrar sunulması reddediliyor. Reddin
"yanlış kod" sayılması meşru kullanıcı için tuzak üretiyordu: mesaj gecikmesi
ya da elle tekrar gönderim yüzünden aynı kod ikinci kez işlendiğinde
`totp_lockouts.fail_count` doluyor ve 3. denemede 15 dk kilit geliyordu.

Bu sınıf replay redlerini brute-force sayacından **ayrı** tutar: kayan pencere
içinde eşik aşılmadıkça kilit yok (kullanıcıya "bu kod zaten kullanıldı, yeni
kodu bekle" denir); eşik aşılırsa — yani sızmış bir kod ısrarla oynatılıyorsa —
kendi kilidini uygular.

Tek sorumluluk: "son pencerede kaç replay oldu, kilit gerekiyor mu?".
Kodun doğruluğu `PermissionManager.verify_totp`'un, tüketim kaydı
`TotpReplayGuard`'ın işidir.
"""
from __future__ import annotations

import threading
import time

from ..constants import (
    TOTP_REPLAY_LOCKOUT_SECONDS,
    TOTP_REPLAY_MAX,
    TOTP_REPLAY_WINDOW_SECONDS,
)


class TotpReplayLimiter:
    """Kayan pencereli replay sayacı + kendi kilidi (bellek içi).

    `TotpReplayGuard` gibi süreç ömrüyle sınırlıdır: replay tespitinin kendisi
    zaten bellekte tutulduğu için yeniden başlatma ikisini birlikte sıfırlar.
    """

    def __init__(
        self,
        max_replays: int = TOTP_REPLAY_MAX,
        window_seconds: float = TOTP_REPLAY_WINDOW_SECONDS,
        lockout_seconds: float = TOTP_REPLAY_LOCKOUT_SECONDS,
    ) -> None:
        self._max = max_replays
        self._window = window_seconds
        self._lockout = lockout_seconds
        self._hits: list[float] = []
        self._locked_until = 0.0
        self._lock = threading.Lock()

    def locked_for(self) -> int:
        """Kilit aktifse kalan saniye, değilse 0."""
        now = time.time()
        with self._lock:
            return max(0, int(self._locked_until - now)) if self._locked_until > now else 0

    def record(self) -> int:
        """Bir replay reddi kaydet.

        Returns:
            Eşik aşıldıysa kilidin kalan saniyesi, aksi hâlde 0.
        """
        now = time.time()
        with self._lock:
            if self._locked_until > now:
                return max(1, int(self._locked_until - now))
            self._hits = [ts for ts in self._hits if ts > now - self._window]
            self._hits.append(now)
            if len(self._hits) >= self._max:
                self._locked_until = now + self._lockout
                self._hits.clear()
                return max(1, int(self._lockout))
            return 0

    def reset(self) -> None:
        """Başarılı doğrulama sonrası sayacı ve kilidi temizle."""
        with self._lock:
            self._hits.clear()
            self._locked_until = 0.0
