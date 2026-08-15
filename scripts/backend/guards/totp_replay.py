"""TOTP tekrar-oynatma (replay) koruması — SEC-AUTH-3 (SRP).

`valid_window=1` ile üretilen bir TOTP kodu ~90 saniye boyunca geçerli kalır.
Koruma olmadan aynı kod bu pencere içinde defalarca kabul edilir: loglardan,
omuz üstünden ya da kuyrukta bekleyip geç işlenen bir webhook'tan sızan tek bir
kod saldırgana 90 saniyelik tekrar kullanım fırsatı verir.

Bu sınıf, doğrulaması başarılı olan (secret, zaman-adımı) çiftlerini bellekte
tutar; aynı çift ikinci kez sunulduğunda doğrulama reddedilir. Böylece her kod
yalnızca **bir kez** tüketilebilir.

Tek sorumluluk: "bu zaman adımı daha önce tüketildi mi?" sorusunu yanıtlamak.
Kod üretimi/karşılaştırması `PermissionManager.verify_totp`'un işidir.
"""
from __future__ import annotations

import hashlib
import threading
import time


class TotpReplayGuard:
    """Tüketilmiş TOTP zaman adımlarını tutan bellek içi kayıt.

    Kayıtlar ilgili kodun kabul penceresi kapanınca silinir, dolayısıyla bellek
    kullanımı sabittir (secret başına en fazla birkaç girdi). Süreç yeniden
    başladığında kayıt sıfırlanır — bu kabul edilebilir: yeniden başlatma
    zaten aktif tüm oturumları/akışları geçersiz kılar.
    """

    def __init__(self) -> None:
        # (secret parmak izi, zaman adımı) -> kaydın düşeceği unix zamanı
        self._consumed: dict[tuple[str, int], float] = {}
        self._lock = threading.Lock()

    @staticmethod
    def fingerprint(secret: str) -> str:
        """Secret'ı bellekte açık tutmamak için kısa SHA-256 özeti.

        Farklı secret'lar (ör. owner ve admin TOTP) birbirinin zaman adımını
        tüketmesin diye anahtarın parçasıdır.
        """
        return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]

    def try_consume(self, secret_fp: str, timestep: int, ttl_seconds: float) -> bool:
        """Zaman adımını tüketmeyi dene.

        Args:
            secret_fp: `fingerprint()` çıktısı.
            timestep: Kodun eşleştiği TOTP zaman adımı (counter).
            ttl_seconds: Kaydın bellekte tutulacağı süre — kodun kabul
                edilebileceği kalan süreden kısa OLMAMALI, aksi hâlde kayıt
                düştükten sonra aynı kod tekrar geçer.

        Returns:
            True  → ilk kullanım, doğrulama sürebilir.
            False → bu kod bu pencerede zaten kullanılmış (replay).
        """
        now = time.time()
        key = (secret_fp, timestep)
        with self._lock:
            self._prune(now)
            if key in self._consumed:
                return False
            self._consumed[key] = now + ttl_seconds
            return True

    def _prune(self, now: float) -> None:
        """Kabul penceresi kapanmış kayıtları at (lock çağıran tarafından tutulur)."""
        expired = [key for key, expires_at in self._consumed.items() if expires_at <= now]
        for key in expired:
            del self._consumed[key]
