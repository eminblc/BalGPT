"""EXEC-MERGE-WORKER-1 — birleştirme ajanının ayrı çalışma ağacı (`<run_dir>/merge`).

Ajan ana checkout'ta çalışırsa ya işçilerin `[~]` işaretleriyle çakışır ya da kilidi dakikalarca tutup
temiz birleşmeleri bekletir. Bu yüzden çakışma, slot sayısına ek bu ağaçta, taban dalın güncel ucundan
kesilen geçici dalda çözülür.

Ağaç ilk çakışmada açılır (çakışmasız koşu kurulum bedeli ödemez) ve slotlar gibi `setup` / `refresh` /
`teardown` kancalarından geçer: projenin bağımlılıkları, slot DB'si ve commit kancaları (mimari kapı)
burada da hazır olmalı — yoksa ajanın merge commit'i kapısız geçer.

SRP: yalnız ağacın yaşam döngüsü ve geçici dal. Ne zaman çözüleceği ve taban dala alınması
`_merge_worker.py`'nin işidir. Dal kesme / silme `MergeCoordinator.lock` altında çağrılmalıdır.
"""
from __future__ import annotations

import logging
from pathlib import Path

from ._git import GitClient
from ._hooks import HookPhase, WorktreeHook
from ._process_reaper import NO_REAP, ProcessReaperPort
from ._worktrees import (
    BRANCH_NAMESPACE,
    MERGE_BRANCH_SEGMENT,
    MERGE_HOOK_SLOT,
    WorktreeInfraError,
    WorktreeLayout,
    remove_worktree,
)

logger = logging.getLogger(__name__)


class MergeWorkspace:
    """Birleştirme çalışma ağacı: aç → geçici dala geç → temizle → sök."""

    def __init__(
        self, git: GitClient, layout: WorktreeLayout, hook: WorktreeHook,
        reaper: ProcessReaperPort = NO_REAP,
    ) -> None:
        self._git = git
        self._layout = layout
        self._hook = hook
        self._reaper = reaper   # EXEC-WORKTREE-PROC-REAP-001: ajanın ağaçta bıraktığı süreçler
        self._created = False
        self._ready = False

    @property
    def path(self) -> Path:
        return self._layout.merge_path

    async def ensure(self) -> None:
        """Ağaç yoksa aç + `setup` kancası. Raises: WorktreeInfraError."""
        if self._ready:
            return
        root = self._layout.main_root
        self._layout.run_dir.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            await remove_worktree(self._git, root, self.path)   # önceki yarım kurulumun artığı
        res = await self._git.run(
            root, "worktree", "add", "--detach", str(self.path), self._layout.base_branch, timeout=600,
        )
        if not res.ok:
            raise WorktreeInfraError(f"birleştirme ağacı açılamadı: {res.tail(300)}")
        self._created = True
        hook_res = await self._hook.run(HookPhase.SETUP, self.path, MERGE_HOOK_SLOT)
        if not hook_res.ok:
            raise WorktreeInfraError(f"birleştirme ağacı setup kancası {hook_res.describe(300)}")
        self._ready = True
        logger.info("MergeWorkspace: %s hazır", self.path)

    async def checkout(self, temp_branch: str) -> None:
        """Taban dalın o anki ucundan geçici dal kes. Raises: WorktreeInfraError."""
        await self.discard(temp_branch)
        res = await self._git.run(
            self.path, "switch", "-q", "--no-guess", "-c", temp_branch, self._layout.base_branch,
        )
        if not res.ok:
            raise WorktreeInfraError(f"geçici dal açılamadı ({temp_branch}): {res.tail(300)}")

    async def refresh(self, item_id: str) -> None:
        """`refresh` kancası (taban dal değişti → DB göçü, kilit dosyası …). Raises: WorktreeInfraError."""
        res = await self._hook.run(HookPhase.REFRESH, self.path, MERGE_HOOK_SLOT, item_id)
        if not res.ok:
            raise WorktreeInfraError(f"birleştirme ağacı refresh kancası {res.describe(300)}")

    async def settle(self, temp_branch: str) -> None:
        """Ajanın yarım bıraktığını geri al; commit'lenmiş iş kalır, ağaç geçici dala döner."""
        if await self._git.has_ref(self.path, "MERGE_HEAD"):
            res = await self._git.run(self.path, "merge", "--abort")
            logger.warning(
                "MergeWorkspace: ajan yarım merge bıraktı — abort (%s)", "ok" if res.ok else res.tail(200),
            )
        await self._git.run(self.path, "reset", "--hard", "-q")
        await self._git.run(self.path, "clean", "-fdq")
        if await self._git.current_branch(self.path) != temp_branch:
            await self._git.run(self.path, "switch", "-q", temp_branch)

    async def discard(self, temp_branch: str) -> None:
        """Ağacı temizle, dalı bırak, geçici dalı sil (idempotent; ağaç yoksa no-op)."""
        if not self._created or not self.path.exists():
            return
        await self._reaper.reap(self.path)
        if await self._git.has_ref(self.path, "MERGE_HEAD"):
            await self._git.run(self.path, "merge", "--abort")
        await self._git.run(self.path, "reset", "--hard", "-q")
        await self._git.run(self.path, "clean", "-fdq")
        await self._git.run(self.path, "switch", "-q", "--detach")
        await self._delete_branch(temp_branch)

    async def teardown(self) -> None:
        """`teardown` kancası + ağaç + koşunun kalan geçici dalları (her çıkış yolunda; idempotent)."""
        if self._created or self.path.exists():
            await self._reaper.reap(self.path)
            res = await self._hook.run(HookPhase.TEARDOWN, self.path, MERGE_HOOK_SLOT)
            if not res.ok:
                logger.warning("MergeWorkspace: teardown kancası %s", res.describe())
            await remove_worktree(self._git, self._layout.main_root, self.path)
        self._created = self._ready = False
        prefix = f"refs/heads/{BRANCH_NAMESPACE}/{self._layout.run8}/{MERGE_BRANCH_SEGMENT}/"
        listed = await self._git.run(
            self._layout.main_root, "for-each-ref", "--format=%(refname:short)", prefix,
        )
        for branch in (listed.stdout.splitlines() if listed.ok else ()):
            await self._delete_branch(branch.strip())

    async def _delete_branch(self, branch: str) -> None:
        root = self._layout.main_root
        if await self._git.has_ref(root, f"refs/heads/{branch}"):
            res = await self._git.run(root, "branch", "-D", branch)
            if not res.ok:
                logger.warning("MergeWorkspace: %s silinemedi: %s", branch, res.tail(200))
