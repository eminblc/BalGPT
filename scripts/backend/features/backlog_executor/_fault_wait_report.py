"""EXEC-NET-RESILIENCE-1 — Bağlantı beklemesinin kullanıcıya ve durum yüzeylerine taşınması.

`_fault_wait.FaultWaitReporter` portunun uygulaması; ikisi de best-effort'tur:

  * **İlerleme dosyası** — koşunun `ProgressStore`'una `fault_wait` alanını yazar
    (`waiting`, `reason`, `waits`, `waited_seconds`, `budget_seconds`, `items`,
    `outcome`); `/backlog durum`, iç durum ucu ve rcc `backlog_status` oradan okur.
  * **Mesaj** — beklemeye girerken "Bağlantı koptu — koşu bekliyor (en çok N dk)",
    bağlantı dönünce "Bağlantı döndü — N madde yeniden kuyruğa alındı, sürüyor".
    Bütçe dolunca / iptalde ayrı mesaj gitmez: koşunun kendi kapanış bildirimi
    nedeni taşır.

SRP: karar ve bekleme `_fault_wait.py`'de; burada yalnız metin + gönderim.
"""
from __future__ import annotations

import logging
import math

from ._fault_wait import FaultWaitStatus
from ._progress import ProgressStore

logger = logging.getLogger(__name__)


def _minutes(seconds: float) -> int:
    """Dakikaya yukarı yuvarla (en az 1) — "en çok N dk" eksik söylemesin."""
    return max(1, math.ceil(seconds / 60))


class FaultWaitMessenger:
    """Bekleme durumunu koşunun ilerleme kaydına yazar ve sahibine bildirir."""

    def __init__(self, *, progress: ProgressStore, project: str, lang: str = "tr") -> None:
        self._progress = progress
        self._project = project
        self._lang = lang

    async def waiting(self, status: FaultWaitStatus) -> None:
        await self._progress.update(fault_wait=status.to_dict())
        await self._send(self.waiting_text(status))

    async def still_waiting(self, status: FaultWaitStatus) -> None:
        await self._progress.update(fault_wait=status.to_dict())

    async def finished(self, status: FaultWaitStatus) -> None:
        await self._progress.update(fault_wait=status.to_dict())
        if status.outcome == "resumed":
            await self._send(self.resumed_text(status))

    # ── Metinler ─────────────────────────────────────────────────────────

    def waiting_text(self, status: FaultWaitStatus) -> str:
        from ...i18n import t

        if status.kind == "quota":
            return t(
                "backlog.quota_wait_started", self._lang,
                project=self._project,
                resume_at=status.resume_at or "?",
                minutes=_minutes(status.budget_seconds - status.waited_seconds),
                items=", ".join(status.subjects) or "-",
            )
        return t(
            "backlog.fault_wait_started", self._lang,
            project=self._project,
            minutes=_minutes(status.remaining_seconds),
            reason=status.reason.replace("`", "'"),
            detail=status.detail.replace("`", "'") or "-",
            items=", ".join(status.subjects) or "-",
            n=status.waits,
        )

    def resumed_text(self, status: FaultWaitStatus) -> str:
        from ...i18n import t

        if status.kind == "quota":
            return t(
                "backlog.quota_wait_resumed", self._lang,
                project=self._project,
                count=len(status.subjects),
                minutes=_minutes(status.episode_seconds),
            )
        return t(
            "backlog.fault_wait_resumed", self._lang,
            project=self._project,
            count=len(status.subjects),
            minutes=_minutes(status.episode_seconds),
            n=status.waits,
        )

    async def _send(self, text: str) -> None:
        try:
            from ...adapters.messenger import get_messenger
            from ...config import settings

            await get_messenger().send_text(settings.owner_id, text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("FaultWaitMessenger: bekleme bildirimi gönderilemedi: %s", exc)
