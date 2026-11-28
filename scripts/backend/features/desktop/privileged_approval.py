"""Ayrıcalıklı masaüstü eylemleri için komut başına sahip onayı (SEC-SKILL-P16A-011).

Masaüstü TOTP kapısı başarılı bir koddan sonra süreç geneli 900 sn'lik bir
pencere açar; o pencerede loopback'e ulaşan herhangi bir çağıran (ör. aynı
makinede koşan bir executor oturumu) `sudo_exec` / `run` ile root alabiliyordu.
Bu kayıt defteri ayrıcalıklı eylemleri pencereden ayırır:

  - Onay tek bir `PrivilegedRequest`'e bağlıdır: eylem + tam argv + çağıran
    (`session_id`). Parmak izi bunların SHA-256'sıdır; başka argv ya da başka
    çağıran aynı onayı kullanamaz.
  - Aynı anda yalnız BİR bekleyen istek olur. Sahibe giden mesaj o isteğin
    komutunu gösterir ve gelen kod yalnız onu onaylar; bekleyen varken farklı
    bir istek açılamaz (sahip A'yı okurken B'nin araya girip onayı çalması
    engellenir).
  - Onay tek kullanımlıktır: `consume_if_approved` ilk eşleşmede kaydı siler.

Saf durum makinesi; I/O yok, saat enjekte edilebilir. Bellekte durur — süreç
yeniden başlarsa bekleyen/onaylı istekler kaybolur (güvenli yön: onaysız).
"""
from __future__ import annotations

import hashlib
import json
import shlex
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable

#: Sahibin kodu girmesi için süre (saniye).
PENDING_TTL_SECONDS = 300
#: Onaydan sonra çağıranın isteği tekrar göndermesi için süre (saniye).
APPROVED_TTL_SECONDS = 120
#: Aynı anda tutulabilecek en çok onaylı-tüketilmemiş istek.
MAX_APPROVED = 5


@dataclass(frozen=True)
class PrivilegedRequest:
    """Onayın bağlandığı birim: eylem + tam argv + çağıran."""

    action: str
    argv: tuple[str, ...]
    caller: str

    @property
    def fingerprint(self) -> str:
        payload = json.dumps([self.action, list(self.argv), self.caller], ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @property
    def display_command(self) -> str:
        """Sahibe gösterilen, kabukta birebir yeniden üretilebilir komut metni."""
        return shlex.join(self.argv)


class OpenOutcome(str, Enum):
    CREATED = "created"            # yeni bekleyen istek açıldı → sahibe bildir
    ALREADY_PENDING = "pending"    # aynı istek zaten bekliyor → tekrar bildirme
    BUSY = "busy"                  # başka bir istek bekliyor → reddet


@dataclass(frozen=True)
class _Pending:
    request: PrivilegedRequest
    expires_at: float


class PrivilegedApprovalRegistry:
    """Tek bekleyen yuva + tek kullanımlık onaylar. İş parçacığı güvenli."""

    def __init__(
        self,
        clock: Callable[[], float] = time.time,
        *,
        pending_ttl: float = PENDING_TTL_SECONDS,
        approved_ttl: float = APPROVED_TTL_SECONDS,
    ) -> None:
        self._clock = clock
        self._pending_ttl = float(pending_ttl)
        self._approved_ttl = float(approved_ttl)
        self._lock = threading.Lock()
        self._pending: _Pending | None = None
        self._approved: dict[str, float] = {}

    @property
    def pending_ttl_seconds(self) -> int:
        return int(self._pending_ttl)

    def consume_if_approved(self, request: PrivilegedRequest) -> bool:
        """İstek onaylıysa onayı tüketir ve True döner (tek kullanım)."""
        now = self._clock()
        with self._lock:
            self._sweep(now)
            return self._approved.pop(request.fingerprint, None) is not None

    def open(self, request: PrivilegedRequest) -> OpenOutcome:
        now = self._clock()
        with self._lock:
            self._sweep(now)
            if self._pending is not None:
                if self._pending.request.fingerprint == request.fingerprint:
                    return OpenOutcome.ALREADY_PENDING
                return OpenOutcome.BUSY
            self._pending = _Pending(request, now + self._pending_ttl)
            return OpenOutcome.CREATED

    def pending(self) -> PrivilegedRequest | None:
        with self._lock:
            self._sweep(self._clock())
            return self._pending.request if self._pending else None

    def pending_remaining_seconds(self) -> int:
        now = self._clock()
        with self._lock:
            self._sweep(now)
            return max(0, int(self._pending.expires_at - now)) if self._pending else 0

    def approve_pending(self) -> PrivilegedRequest | None:
        """Bekleyen isteği onaylı yapar; bekleyen yoksa None."""
        now = self._clock()
        with self._lock:
            self._sweep(now)
            if self._pending is None:
                return None
            request = self._pending.request
            self._pending = None
            if len(self._approved) >= MAX_APPROVED:
                oldest = min(self._approved, key=self._approved.__getitem__)
                self._approved.pop(oldest, None)
            self._approved[request.fingerprint] = now + self._approved_ttl
            return request

    def cancel_pending(self) -> PrivilegedRequest | None:
        with self._lock:
            pending, self._pending = self._pending, None
            return pending.request if pending else None

    def _sweep(self, now: float) -> None:
        if self._pending is not None and now >= self._pending.expires_at:
            self._pending = None
        for fp in [fp for fp, exp in self._approved.items() if now >= exp]:
            self._approved.pop(fp, None)


__all__ = [
    "APPROVED_TTL_SECONDS",
    "OpenOutcome",
    "PENDING_TTL_SECONDS",
    "PrivilegedApprovalRegistry",
    "PrivilegedRequest",
]
