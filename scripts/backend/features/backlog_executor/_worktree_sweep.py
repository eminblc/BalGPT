"""EXEC-STALE-CLEANUP-1 — Bitmiş koşuların yetim çalışma ağaçlarını süpürür (SRP: yalnız ağaçlar).

Olay: yarıda kalan / zorla kesilen koşuların ağaçları (`.exec-worktrees/<proje>/<run8>/w<k>`) haftalarca
kaldı. Zorla iptalin `ZORLA-KESILDI.json` işareti onları her temizliğin dışında tutuyordu; eski yol
(paralel = 1) koşuları ise hiç temizlik yapmıyordu.

Kural (Tasarım notu:
  * Süren koşunun dizinine (`live` kümesindeki run8) asla dokunulmaz.
  * Ağaç temizse (`git status --porcelain` boş — izlenmeyen dosya dahil) `teardown` kancası → süreçler
    öldürülür → `git worktree remove` → boş koşu dizini silinir → `git worktree prune`.
  * Ağaç kirliyse dokunulmaz (kanca da koşmaz); rapora yazılır. Dalı zaten durduğu için commit'lenmiş iş
    kaybolmaz; commit'lenmemiş iş owner'in elle bakacağı iştir.
  * `.git` girdisi olmayan alt dizin (yarım kalmış `worktree add`, boş slot) ağaç değildir → silinir;
    `.git`'i olup durumu okunamayan ağaç korunur (kanıtsız silme yok).

`respect_preserve=True` (koşu başında `WorktreePool.cleanup_stale`) zorla kesilen koşunun dizinini
hiç açmaz; tam temizlik (`_hygiene.py`) işareti olan dizini de aynı kuralla süpürür.
"""
from __future__ import annotations

import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Collection, Protocol

from ._git import GitClient
from ._hooks import HookPhase
from ._process_reaper import NO_REAP, ProcessReaperPort

logger = logging.getLogger(__name__)

RUN_DIR_RE = re.compile(r"^[0-9a-f]{8}$")
PRESERVE_MARKER = "ZORLA-KESILDI.json"
MERGE_DIRNAME = "merge"
# Kanca slot numarasıyla kaynak adlandırır (slot DB'si); slotlarla çakışmasın diye HARD_CAP'ten büyük sabit.
MERGE_HOOK_SLOT = 99
_SLOT_DIR_RE = re.compile(r"^w(\d+)$")
_DIRTY_PREVIEW = 5


def hook_slot_of(dirname: str) -> int | None:
    """Koşu dizinindeki alt dizinin kanca slot numarası (slot ya da birleştirme ağacı değilse None)."""
    if dirname == MERGE_DIRNAME:
        return MERGE_HOOK_SLOT
    match = _SLOT_DIR_RE.match(dirname)
    return int(match.group(1)) if match else None


async def remove_worktree(git: GitClient, main_root: Path, path: Path) -> None:
    """`git worktree remove --force`; olmazsa dizini sil (`prune` kaydı sonra düşürür)."""
    res = await git.run(main_root, "worktree", "remove", "--force", str(path), timeout=600)
    if not res.ok and path.exists():
        logger.warning("Worktree: remove başarısız (%s) — dizin siliniyor: %s", path, res.tail())
        shutil.rmtree(path, ignore_errors=True)


class TeardownHookPort(Protocol):
    async def run(self, phase: HookPhase, cwd: Path, slot: int, item_id: str | None = None): ...


@dataclass(frozen=True)
class KeptTree:
    path: Path
    reason: str          # "kirli: a.txt, b.txt" | "durumu okunamadı"


@dataclass
class SweepReport:
    removed: list[Path] = field(default_factory=list)
    kept: list[KeptTree] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "removed": [str(p) for p in self.removed],
            "kept": [{"path": str(k.path), "reason": k.reason} for k in self.kept],
        }


class StaleWorktreeSweeper:
    """`<project_dir>/<run8>/*` altındaki bitmiş koşu ağaçlarını süpürür."""

    def __init__(self, git: GitClient, hook: TeardownHookPort, reaper: ProcessReaperPort = NO_REAP) -> None:
        self._git = git
        self._hook = hook
        self._reaper = reaper

    async def sweep(
        self,
        main_root: Path,
        project_dir: Path,
        *,
        live: Collection[str] = (),
        respect_preserve: bool = False,
    ) -> SweepReport:
        report = SweepReport()
        if project_dir.is_dir():
            for run_dir in sorted(project_dir.iterdir()):
                if not run_dir.is_dir() or not RUN_DIR_RE.match(run_dir.name) or run_dir.name in live:
                    continue
                if respect_preserve and (run_dir / PRESERVE_MARKER).exists():
                    logger.warning("Worktree süpürme: zorla kesilen koşunun ağaçları korunuyor: %s", run_dir)
                    continue
                await self._sweep_run(main_root, run_dir, report)
        # Dizini elle silinmiş ama git kaydında kalmış worktree'ler de düşsün.
        await self._git.run(main_root, "worktree", "prune")
        for directory in (project_dir, project_dir.parent):
            try:
                directory.rmdir()
            except OSError:
                break
        return report

    async def _sweep_run(self, main_root: Path, run_dir: Path, report: SweepReport) -> None:
        kept = 0
        for tree in sorted(p for p in run_dir.iterdir() if p.is_dir()):
            reason = await self._dirty_reason(tree)
            if reason:
                kept += 1
                report.kept.append(KeptTree(tree, reason))
                logger.warning("Worktree süpürme: %s korunuyor (%s) — elle incele", tree, reason)
                continue
            await self._remove(main_root, tree)
            report.removed.append(tree)
        if kept == 0:
            shutil.rmtree(run_dir, ignore_errors=True)
            logger.warning("Worktree süpürme: bitmiş koşunun dizini temizlendi: %s", run_dir)

    async def _dirty_reason(self, tree: Path) -> str:
        """Boş → silinebilir; dolu → korunma nedeni."""
        if not (tree / ".git").exists():
            return ""
        status = await self._git.run(tree, "status", "--porcelain=v1")
        if not status.ok:
            return "durumu okunamadı"
        paths = [line[3:] for line in status.stdout.splitlines() if line.strip()]
        if not paths:
            return ""
        more = f" (+{len(paths) - _DIRTY_PREVIEW})" if len(paths) > _DIRTY_PREVIEW else ""
        return "kirli: " + ", ".join(paths[:_DIRTY_PREVIEW]) + more

    async def _remove(self, main_root: Path, tree: Path) -> None:
        await self._reaper.reap(tree)
        hook_slot = hook_slot_of(tree.name)
        if hook_slot is not None and (tree / ".git").exists():
            res = await self._hook.run(HookPhase.TEARDOWN, tree, hook_slot)
            if not res.ok:
                logger.warning("Worktree süpürme: %s teardown kancası %s", tree, res.describe())
        await remove_worktree(self._git, main_root, tree)
        if tree.exists():
            shutil.rmtree(tree, ignore_errors=True)
