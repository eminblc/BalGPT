"""EXEC-QUEUE-COMMIT-FAIL-1 — reddedilen kuyruk commit'inin ana klondan geri alınması.

`QueueApplier` bir maddenin kuyruğunu ana checkout'a uygular ve tek commit atar. Commit düşerse
(projenin pre-commit kancası reddetti, commit kimliği yok …) değişiklikler sahnede kalıyordu; git,
index'i HEAD'den farklı bir depoda birleştirmeyi başlatmadığı için ardından gelen bütün dallar
"Your local changes … would be overwritten by merge" ile düşüyordu (2026-11-28, koşu 3f4edfe8).

Geri alma yalnız bu adımın kendi etkisine dokunur:

  * index → HEAD (adımın stage'lediği yollar),
  * `post-merge` kancasının değiştirdiği izlenen dosyalar ve `.executor/queue/<ID>/` → HEAD
    (birleştirme commit'i kuyruk dosyalarını içerir: girdiler olduğu gibi geri gelir),
  * defter dosyalarından yalnız kuyruğun eklediği metin çıkarılır (`QueueUndo`) — dosyayı
    eski haline yazmak, adım sürerken öteki işçilerin koyduğu `[~]`/⏸ işaretlerini silerdi.

Birleştirme commit'i ve maddenin `[x]` işareti kalır: kodu taban dalda, eksik olan yalnız kuyruk.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ._formats import _atomic_write, _find_id
from ._git import GitClient

if TYPE_CHECKING:
    from ._queue import CheckoutCommitter

logger = logging.getLogger(__name__)


@dataclass
class QueueUndo:
    """Kuyruğun defter dosyalarına eklediği metin — commit düşerse yalnız bu çıkarılır."""

    comments_path: Path
    backlog_path: Path
    comments_chunk: str = ""
    backlog_ids: set[str] = field(default_factory=set)

    def revert(self) -> None:
        """Eklenen not bloğunu ve madde satırlarını çıkar (çağıran dosya kilidini tutar)."""
        if self.comments_chunk and self.comments_path.exists():
            text = self.comments_path.read_text(encoding="utf-8")
            at = text.rfind(self.comments_chunk)
            if at >= 0:
                self.comments_path.write_text(text[:at] + text[at + len(self.comments_chunk):], encoding="utf-8")
        if self.backlog_ids and self.backlog_path.exists():
            lines = self.backlog_path.read_text(encoding="utf-8").splitlines(keepends=True)
            pending = set(self.backlog_ids)
            kept: list[str] = []
            for line in lines:
                item_id = _find_id(line) if line.startswith("- [ ] ") else None
                if item_id in pending:
                    pending.discard(item_id)
                    continue
                kept.append(line)
            if len(kept) != len(lines):
                _atomic_write(self.backlog_path, kept)


class QueueRollback:
    """Reddedilen kuyruk commit'inden sonra ana klonu birleştirme commit'inin haline döndürür."""

    def __init__(self, git: GitClient, committer: "CheckoutCommitter", file_lock: asyncio.Lock) -> None:
        self._git = git
        self._committer = committer
        self._file_lock = file_lock

    async def restore(
        self, root: Path, qrel: str, changed: set[str], before: set[str], undo: QueueUndo,
    ) -> bool:
        """Geri al; ana klon birleştirmeye hazır mı (index temiz, adımdan yabancı kir kalmadı)?

        `changed`: adımın stage'lediği yollar (defter dosyaları hariç tutulur),
        `before`: adımdan önce zaten kirli olan yabancı yollar (onlara dokunulmaz).
        """
        own = self._committer.own_paths()
        restorable = (changed - own - before) | {qrel}
        async with self._file_lock:
            await self._committer.unstage(own | changed | {qrel})
            for rel in sorted(restorable):
                res = await self._git.run(root, "restore", "--source=HEAD", "--worktree", "--", rel)
                if not res.ok:   # ör. maddenin kuyruğu yoktu — kalan kir aşağıda ölçülür
                    logger.debug("QueueRollback: %s HEAD'den geri getirilemedi: %s", rel, res.tail(200))
            undo.revert()
        staged = await self._committer.staged_paths()
        dirty = await self._git.dirty_paths(root)
        if staged is None or dirty is None:
            return False
        leftover = (dirty - own - before) | staged
        if leftover:
            logger.error("QueueRollback: geri almadan sonra ana klonda kalan değişiklikler: %s", sorted(leftover))
        return not leftover
