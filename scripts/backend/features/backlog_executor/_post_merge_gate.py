"""EXEC-MERGE-GENERATED-CONFLICT-1 — `post-merge` kancası kırmızıysa birleştirme taban dalda kalmaz.

Olay (2026-11-28): birleştirme ajanının iki tarafı birden tuttuğu üretilmiş dosya derlenmeyen bir ağaçla taban
dala girdi; `post-merge` kancasının hatası yalnız bir not oluyordu, arıza ancak sonraki worktree kurulumunda
görüldü ve zincir durdu. Artık kanca bir kapıdır:

  * kuyruk adımı zaten geri alınmıştır (`QueueApplier`, `_queue_rollback.py`) — madde `[x]` yapılmadı,
  * birleştirme commit'i geri alınır (`MergeCoordinator.undo_merge`): taban dal birleştirme öncesi uca döner,
  * kancanın son satırları maddenin BACKLOG satırına ve Telegram'a yazılır; dal korunur, sonuç `BROKEN`
    (çağıran maddeyi `⚠️ birleştirilemedi` yapar, bağımlıları engellenir),
  * geri alma tamamlanamazsa (yerel değişiklik `reset --keep`'i reddetti, ana klon kirli kaldı) bozuk ağaç
    taban dalda olabilir: koşu nedenle durur, sıradaki dallar onun üstüne birleşmez.

SRP: yalnız bu kararın uygulanması; kancayı çalıştırmak `QueueApplier`'ın, satır işareti çağıranın işidir.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

from ._merge import MergeAttempt, MergeCoordinator, MergeStatus
from ._queue import QueueApplyResult, last_lines
from ._queue_commit_failure import NotifyOwner, no_notify
from .parser import BacklogParser

logger = logging.getLogger(__name__)


def post_merge_note(output: str) -> str:
    """Maddenin satırına yazılan not (tek satır)."""
    return f"⚠️ post-merge kancası kırmızı ({output}) — birleştirme geri alındı"


class PostMergeFailureHandler:
    """Kırmızı `post-merge` sonrası: birleştirmeyi geri al, not + bildirim, gerekirse koşuyu durdur."""

    def __init__(
        self,
        *,
        merger: MergeCoordinator,
        parser: BacklogParser,
        backlog_path: Path,
        file_lock: asyncio.Lock,
        halt: Callable[[str], None],
        notify: NotifyOwner | None = None,
    ) -> None:
        self._merger = merger
        self._parser = parser
        self._backlog = backlog_path
        self._file_lock = file_lock
        self._halt = halt
        self._notify = notify or no_notify

    async def handle(self, item_id: str, attempt: MergeAttempt, result: QueueApplyResult) -> MergeAttempt:
        """Çağıran `merger.lock`'u tutmalı. Dönen deneme her zaman `BROKEN`."""
        output = last_lines(result.post_merge_error)
        undone = result.restored and await self._merger.undo_merge(attempt)
        async with self._file_lock:
            self._parser.annotate(self._backlog, item_id, post_merge_note(output))
        halt = "" if undone else (
            f"{item_id} post-merge kancası kırmızı ve birleştirme geri alınamadı ({output}) — "
            f"{self._merger.base_branch} elle denetlenmeli"
        )
        if halt:
            logger.error("PostMergeFailureHandler: %s", halt)
            self._halt(halt)
        try:
            await self._notify(
                "backlog.post_merge_failed_halt" if halt else "backlog.post_merge_failed",
                item=item_id, output=output, reason=halt,
            )
        except Exception:  # noqa: BLE001 — bildirim best-effort; birleştirme akışını bozmasın
            logger.exception("PostMergeFailureHandler: %s bildirimi gönderilemedi", item_id)
        return MergeAttempt(MergeStatus.BROKEN, output, pre_head=attempt.pre_head)
