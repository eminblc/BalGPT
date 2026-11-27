"""Sahip onayı kayıt defteri (OWNER-APPROVAL-1) — saf durum makinesi, I/O yok.

Bir istek iki ayrı rastgele kimlik taşır:
  - `request_id`  — isteği açana döner; yalnız durum sorgulamak içindir.
  - `answer_token` — yalnız sahibe giden düğmenin `callback_data`'sında durur.
İsteği açan taraf (ör. yerel bir ajan) `answer_token`'ı hiç görmez; durum kimliğini
bilmek onu yanıtlamaya yetmez.

Yaşam döngüsü: PENDING → APPROVED | DENIED | EXPIRED. İlk geçerli cevap kazanır,
sonrakiler kaydı değiştirmez. Süresi dolan bekleyen kayıt okunurken EXPIRED olur.
Kayıt bellekte durur: süreç yeniden başlarsa bekleyen istek kaybolur ve sorgu
"bulunamadı" döner — onay isteyen taraf bunu ret sayar (güvenli yön).
"""
from __future__ import annotations

import asyncio
import secrets
import threading
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Callable

#: Bir isteğin en kısa / en uzun bekleme süresi (saniye).
MIN_TTL_SECONDS = 30
MAX_TTL_SECONDS = 3600
#: Kapanmış kayıtların sorgulanabilir kaldığı süre (saniye).
RETAIN_CLOSED_SECONDS = 3600
#: Aynı anda bekleyebilecek en çok istek (yerel bir döngü sohbeti boğmasın).
MAX_PENDING = 5


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"

    @property
    def closed(self) -> bool:
        return self is not ApprovalStatus.PENDING


class AnswerOutcome(str, Enum):
    """Bir düğme cevabının sonucu — sahibe dönecek kısa mesajı seçer."""

    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    ALREADY_CLOSED = "already_closed"
    UNKNOWN = "unknown"


class TooManyPendingError(RuntimeError):
    """MAX_PENDING bekleyen istek varken yenisi açılamaz."""


@dataclass(frozen=True)
class ApprovalRecord:
    request_id: str
    answer_token: str
    title: str
    status: ApprovalStatus
    created_at: float
    expires_at: float
    answered_at: float | None = None

    def public_view(self, now: float) -> dict:
        """İsteği açana dönen görünüm — `answer_token` yoktur."""
        return {
            "request_id": self.request_id,
            "title": self.title,
            "status": self.status.value,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "answered_at": self.answered_at,
            "remaining_seconds": max(0, int(self.expires_at - now)) if not self.status.closed else 0,
        }


def clamp_ttl(ttl_seconds: int) -> int:
    return max(MIN_TTL_SECONDS, min(MAX_TTL_SECONDS, int(ttl_seconds)))


@dataclass
class _Slot:
    record: ApprovalRecord
    event: asyncio.Event = field(default_factory=asyncio.Event)


class OwnerApprovalRegistry:
    """request_id → kayıt. İş parçacığı güvenli; saat enjekte edilebilir (testler)."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._slots: dict[str, _Slot] = {}
        self._by_token: dict[str, str] = {}

    # ── Açma ───────────────────────────────────────────────────────
    def create(self, title: str, ttl_seconds: int) -> ApprovalRecord:
        now = self._clock()
        with self._lock:
            self._sweep(now)
            pending = sum(1 for s in self._slots.values() if s.record.status is ApprovalStatus.PENDING)
            if pending >= MAX_PENDING:
                raise TooManyPendingError(f"en çok {MAX_PENDING} bekleyen onay isteği olabilir")
            record = ApprovalRecord(
                request_id=secrets.token_hex(8),
                answer_token=secrets.token_hex(8),
                title=title,
                status=ApprovalStatus.PENDING,
                created_at=now,
                expires_at=now + clamp_ttl(ttl_seconds),
            )
            self._slots[record.request_id] = _Slot(record)
            self._by_token[record.answer_token] = record.request_id
        return record

    # ── Cevap (yalnız sahibin düğmesinden) ─────────────────────────
    def answer(self, answer_token: str, approved: bool) -> tuple[AnswerOutcome, ApprovalRecord | None]:
        now = self._clock()
        with self._lock:
            request_id = self._by_token.get(answer_token)
            slot = self._slots.get(request_id) if request_id else None
            if slot is None:
                return AnswerOutcome.UNKNOWN, None
            self._expire_if_due(slot, now)
            if slot.record.status is ApprovalStatus.EXPIRED:
                return AnswerOutcome.EXPIRED, slot.record
            if slot.record.status.closed:
                return AnswerOutcome.ALREADY_CLOSED, slot.record
            status = ApprovalStatus.APPROVED if approved else ApprovalStatus.DENIED
            slot.record = replace(slot.record, status=status, answered_at=now)
            slot.event.set()
            outcome = AnswerOutcome.APPROVED if approved else AnswerOutcome.DENIED
            return outcome, slot.record

    # ── Sorgu ──────────────────────────────────────────────────────
    def get(self, request_id: str) -> ApprovalRecord | None:
        now = self._clock()
        with self._lock:
            slot = self._slots.get(request_id)
            if slot is None:
                return None
            self._expire_if_due(slot, now)
            return slot.record

    async def wait(self, request_id: str, timeout_seconds: float) -> ApprovalRecord | None:
        """Kayıt kapanana, süresi dolana ya da `timeout_seconds` geçene dek bekler."""
        with self._lock:
            slot = self._slots.get(request_id)
        if slot is None:
            return None
        remaining = slot.record.expires_at - self._clock()
        budget = max(0.0, min(float(timeout_seconds), remaining))
        if budget > 0 and not slot.record.status.closed:
            try:
                await asyncio.wait_for(slot.event.wait(), timeout=budget)
            except asyncio.TimeoutError:
                pass
        return self.get(request_id)

    # ── İç ─────────────────────────────────────────────────────────
    def _expire_if_due(self, slot: _Slot, now: float) -> None:
        if slot.record.status is ApprovalStatus.PENDING and now >= slot.record.expires_at:
            slot.record = replace(slot.record, status=ApprovalStatus.EXPIRED)
            slot.event.set()

    def _sweep(self, now: float) -> None:
        for request_id, slot in list(self._slots.items()):
            self._expire_if_due(slot, now)
            closed_at = slot.record.answered_at or slot.record.expires_at
            if slot.record.status.closed and now - closed_at > RETAIN_CLOSED_SECONDS:
                self._slots.pop(request_id, None)
                self._by_token.pop(slot.record.answer_token, None)
