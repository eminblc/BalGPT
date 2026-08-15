"""Yetki kontrolü — komut → izin seviyesi eşlemesi (SRP).

Tek kullanıcı sistemi: settings.owner_id dışındaki kimlikler OWNER komutlarına erişemez.

İzin seviyesi SSOT: Her komut kendi sınıfında `perm` attribute'u taşır.
required_perm() önce registry'den okur; kayıtlı değilse None döner.
"""
from __future__ import annotations

import datetime
import logging
from enum import Enum

import pyotp
from pyotp.utils import strings_equal

from ..config import settings
from .totp_replay import TotpReplayGuard

logger = logging.getLogger(__name__)

# Adjust for clock skew: her iki yönde kabul edilecek 30 saniyelik TOTP penceresi sayısı.
# 1 = mevcut + önceki + sonraki pencere (±30 sn). Saat kayması sorununda 2'ye çıkar.
_TOTP_VALID_WINDOW = 1


class Perm(str, Enum):
    PUBLIC          = "public"       # Herkese açık (şu an sadece owner var, ilerisi için)
    OWNER           = "owner"        # Sadece owner
    OWNER_TOTP      = "owner_totp"   # Owner + TOTP doğrulaması
    # PUBGATE-CONFIRM-1: Owner + evet/hayır onayı — TOTP'suz. Fail-safe yöndeki
    # acil komutlar için (ör. /public-off): TOTP brute-force kilidi acil erişim
    # kapatmayı engellememeli (2026-07-13 olayı: kuyrukta bekleyen TOTP kodları
    # geç işlenince süresi dolmuş sayıldı → 15 dk kilit → kill-switch erişilemedi).
    OWNER_CONFIRM   = "owner_confirm"


class PermissionManager:
    """Komut yetki kontrolü ve TOTP doğrulaması."""

    def __init__(self, replay_guard: TotpReplayGuard | None = None) -> None:
        # SEC-AUTH-3: tüketilmiş kodların kaydı. Tek örnek (guards/__init__.py'deki
        # `perm_mgr`) tüm çağıranlar tarafından paylaşılır — WhatsApp akışında
        # kullanılan bir kod /internal/verify-admin-totp veya desktop gate
        # üzerinden tekrar oynatılamaz.
        self._replay_guard = replay_guard or TotpReplayGuard()

    def is_owner(self, number: str) -> bool:
        # owner_id messenger tipine göre doğru kimliği döndürür (WhatsApp: telefon, Telegram: chat_id)
        owner = settings.owner_id.lstrip("+")
        return number.lstrip("+") == owner

    def required_perm(self, cmd: str) -> Perm | None:
        """Komut için gereken izin seviyesini döndürür.

        Komut sınıfındaki `perm` attribute'undan okur (SSOT).
        Kayıtlı komut yoksa None döner.
        """
        # Geç import — guards/__init__.py yüklenirken commands henüz hazır olmayabilir
        from .commands.registry import registry
        command = registry.get(cmd)
        if command is not None:
            return getattr(command, "perm", None)
        return None

    def verify_totp(self, code: str) -> bool:
        if not settings.totp_secret:
            logger.warning("TOTP secret tanımlı değil")
            return False
        if not code or len(code) < 6 or not code.isdigit():
            return False
        secret = settings.totp_secret.get_secret_value().strip()
        try:
            secret.encode("ascii")
        except UnicodeEncodeError:
            logger.error("TOTP secret ASCII olmayan karakter içeriyor — .env dosyasını kontrol et")
            return False
        totp = pyotp.TOTP(secret)
        timestep = self._match_timestep(totp, code)
        if timestep is None:
            logger.warning(
                "TOTP verify failed: code_len=%d secret_len=%d valid_window=%d",
                len(code), len(secret), _TOTP_VALID_WINDOW,
            )
            return False

        # SEC-AUTH-3: kod doğru ama daha önce kullanılmışsa reddet. TTL, kodun
        # kabul edilebileceği kalan azami süreyi (pencerenin iki ucu) kapsar.
        ttl = (2 * _TOTP_VALID_WINDOW + 1) * totp.interval
        if not self._replay_guard.try_consume(
            TotpReplayGuard.fingerprint(secret), timestep, ttl
        ):
            # Çağıranlar False'u "yanlış kod" sayar → replay denemeleri de
            # brute-force sayacını doldurur; istenen davranış budur.
            logger.warning("TOTP replay reddedildi: kod bu pencerede zaten kullanılmış")
            return False
        return True

    @staticmethod
    def _match_timestep(totp: pyotp.TOTP, code: str) -> int | None:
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
        for offset in range(-_TOTP_VALID_WINDOW, _TOTP_VALID_WINDOW + 1):
            if strings_equal(code, totp.at(now, offset)):
                return base + offset
        return None

