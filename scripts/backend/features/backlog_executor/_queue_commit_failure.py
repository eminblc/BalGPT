"""EXEC-QUEUE-COMMIT-FAIL-1 — reddedilen kuyruk commit'inin bildirilmesi ve koşu kararı.

`QueueApplier` reddi geri alır (`_queue_rollback.py`); bu sınıf sonucu görünür kılar:

  * kancanın/git'in çıktısının son satırları maddenin BACKLOG satırına not olarak yazılır,
  * aynı çıktı Telegram'a gider (`notify` — i18n anahtarı + parametre; metni runner kurar),
  * geri alma tamamlanamadıysa ya da kuyruk commit'leri art arda reddediliyorsa (kanca her
    commit'i reddediyor: kimlik yok, defter dosyasını reddeden denetim …) koşu nedenle durur —
    kirli klonda birleştirme denenmez, sıradaki maddeler de boşuna koşmaz.

Önceden ret yalnız `ERROR` log satırıydı; koşu sürüyor, ardından gelen dallar tek tek düşüyordu.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from ._queue import QueueApplyResult, last_lines
from ._worktrees import QUEUE_RELDIR
from .parser import BacklogParser

logger = logging.getLogger(__name__)

# `halt`: `CleanCheckoutGate.halt` — koşu durur, kuyrukta bekleyen dallar "birleştirilemedi" değil ⏸ kalır.
# Bu kadar madde art arda reddedilirse sorun maddenin kuyruğunda değil, deponun kendisindedir.
MAX_CONSECUTIVE_REJECTIONS = 2

NotifyOwner = Callable[..., Awaitable[None]]


async def _no_notify(_key: str, **_params: object) -> None:
    return None


def queue_commit_note(item_id: str, output: str) -> str:
    """Maddenin satırına yazılan not (tek satır)."""
    return f"⚠️ kuyruk commit'i reddedildi ({output}) — kuyruk {QUEUE_RELDIR}/{item_id}/ altında"


class QueueCommitFailureReporter:
    """Her kuyruk adımının sonucunu alır; ret varsa not + bildirim + gerekirse koşuyu durdurur."""

    def __init__(
        self,
        *,
        parser: BacklogParser,
        backlog_path: Path,
        file_lock: asyncio.Lock,
        halt: Callable[[str], None],
        notify: NotifyOwner | None = None,
        max_consecutive: int = MAX_CONSECUTIVE_REJECTIONS,
    ) -> None:
        self._parser = parser
        self._backlog = backlog_path
        self._file_lock = file_lock
        self._halt = halt
        self._notify = notify or _no_notify
        self._max = max_consecutive
        self._streak = 0

    async def record(self, result: QueueApplyResult) -> None:
        if not result.rejected:
            if result.committed:
                self._streak = 0
            return
        self._streak += 1
        output = last_lines(result.error)
        async with self._file_lock:
            self._parser.annotate(self._backlog, result.item_id, queue_commit_note(result.item_id, output))
        halt = self._halt_reason(result, output)
        if halt:
            self._halt(halt)
        try:
            await self._notify(
                "backlog.queue_commit_failed_halt" if halt else "backlog.queue_commit_failed",
                item=result.item_id, output=output, reason=halt,
            )
        except Exception:  # noqa: BLE001 — bildirim best-effort; birleştirme akışını bozmasın
            logger.exception("QueueCommitFailureReporter: %s bildirimi gönderilemedi", result.item_id)

    def _halt_reason(self, result: QueueApplyResult, output: str) -> str:
        if not result.restored:
            return f"{result.item_id} kuyruk commit'i reddedildi ve ana klon geri alınamadı ({output})"
        if self._streak >= self._max:
            return f"kuyruk commit'i art arda {self._streak} maddede reddedildi (son: {result.item_id}: {output})"
        return ""
