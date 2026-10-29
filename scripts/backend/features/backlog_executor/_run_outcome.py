"""EXEC-RUN-CANCELLED-1 — bir koşu turunun nasıl bittiği (SRP).

Önceden kullanıcının durdurduğu (`/backlog` Durdur, rcc cancel) koşu da `completed` kapanıyordu: ilerleme
dosyası, `agent_runs` ve Telegram mesajı "tamamlandı" diyordu. Artık üç sonuç ayrıdır:

  * ``CANCELLED`` — iptal bayrağı kalkmış (madde sınırında durdu ya da bağlantı beklerken kesildi).
  * ``FAILED``    — altyapı hatası koşuyu kesti (abort; AUDIT-004).
  * ``COMPLETED`` — tur kendi bitti.

İptal, altyapı hatasından önce gelir: kullanıcı bağlantı beklenirken durdurursa tur abort olur ama
sebebi kullanıcıdır. Kapanış ve koşu sonu analizi `is_clean_finish` ile aynı bayrağı okur.
"""
from __future__ import annotations

from enum import Enum


class RunOutcome(str, Enum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"

    @property
    def message_key(self) -> str:
        """Kapanış bildiriminin i18n anahtarı."""
        return {
            RunOutcome.COMPLETED: "backlog.done_summary",
            RunOutcome.CANCELLED: "backlog.run_cancelled",
            RunOutcome.FAILED: "backlog.run_aborted",
        }[self]


def resolve_outcome(aborted: bool, cancel_requested: bool) -> RunOutcome:
    if cancel_requested:
        return RunOutcome.CANCELLED
    if aborted:
        return RunOutcome.FAILED
    return RunOutcome.COMPLETED
