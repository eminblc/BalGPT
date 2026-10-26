"""EXEC-ITEM-MODEL-1 — worktree modunda kirli ana checkout: executor'ın kendi dosyaları commit'lenir.

Worktree modu temiz bir ana checkout ister (`WorktreeModeSelector`). Ana checkout'u kirleten
şey YALNIZ executor'ın kendi defter dosyalarıysa (`CheckoutCommitter.own_paths()`: koşunun
BACKLOG dosyası, kök `BACKLOG.md`, `EXECUTORS_COMMENTS.md` — runner'ın her koşuda yazdığı
liste) koşu reddedilmez: bu dosyalar `chore(executor): …` mesajıyla commit'lenir ve koşu
sürer. Başka herhangi bir dosya kirliyse hiçbir şey commit'lenmez, ret eskisi gibi verilir
(yabancı değişiklik süpürülmez).
"""
from __future__ import annotations

import logging
from pathlib import Path

from ._git import GitClient
from ._queue import CheckoutCommitter

logger = logging.getLogger(__name__)


class OwnFilesSettler:
    """`dirty` yalnız executor'ın dosyalarıysa onları commit'le; kalan kirli yolları döndür."""

    def __init__(self, git: GitClient, backlog_path: Path) -> None:
        self._git = git
        self._backlog = backlog_path

    async def settle(self, root: Path, base: str, dirty: set[str]) -> set[str] | None:
        committer = CheckoutCommitter(self._git, root, self._backlog)
        own = committer.own_paths()
        if not dirty or not dirty <= own:
            return dirty
        committed = await committer.commit_bookkeeping(
            f"chore(executor): koşu öncesi defter değişiklikleri ({', '.join(sorted(dirty))})",
        )
        remaining = await self._git.dirty_paths(root)
        logger.warning(
            "Worktree modu: ana checkout (%s) yalnız executor dosyalarıyla kirliydi — commit=%s, kalan=%s",
            base, committed, sorted(remaining or []),
        )
        return remaining
