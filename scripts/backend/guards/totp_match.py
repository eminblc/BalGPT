"""TOTP kodunun eşleştiği zaman adımını bulma — SEC-AUTH-3 / SEC-REMOTE-TOTP-REPLAY-1 (SRP).

Replay koruması (`TotpReplayGuard`) "hangi zaman adımı tüketildi?" bilgisine
ihtiyaç duyar; `pyotp.TOTP.verify()` ise yalnızca True/False döndürür. Bu
yardımcı aynı karşılaştırmayı yapıp eşleşen adımı döndürür. Mesajlaşma
kanalı (`PermissionManager`) ve uzak web girişi (`_RemoteTotpAuthenticator`)
aynı fonksiyonu kullanır — iki kopya karşılaştırma mantığı birbirinden
ayrışmasın diye.
"""
from __future__ import annotations

import datetime

import pyotp
from pyotp.utils import strings_equal


def match_timestep(totp: pyotp.TOTP, code: str, valid_window: int) -> int | None:
    """Kodun eşleştiği TOTP zaman adımını döndür; eşleşme yoksa None.

    `pyotp.TOTP.verify(code, valid_window=N)` ile birebir aynı
    karşılaştırmayı yapar; tek farkı True/False yerine eşleşen adımı
    döndürmesi — replay kaydı için hangi kodun tüketildiğini bilmek gerekir.
    Karşılaştırma pyotp'un kendi `strings_equal`'i ile yapılır: hem
    zamanlama saldırısına dirençli, hem de ASCII olmayan rakamlarda
    (`"٣٤٥٦٧٨".isdigit()` → True) `hmac.compare_digest`'in fırlattığı
    TypeError'a düşmez.
    """
    now = datetime.datetime.now()
    base = totp.timecode(now)
    for offset in range(-valid_window, valid_window + 1):
        if strings_equal(code, totp.at(now, offset)):
            return base + offset
    return None


def replay_ttl_seconds(totp: pyotp.TOTP, valid_window: int) -> int:
    """Tüketilmiş bir adımın replay kaydında tutulması gereken süre.

    Kod, kabul penceresinin iki ucunu da kapsayan süre boyunca geçerli
    kalabilir; kayıt bundan önce düşerse aynı kod tekrar geçer.
    """
    return (2 * valid_window + 1) * totp.interval
