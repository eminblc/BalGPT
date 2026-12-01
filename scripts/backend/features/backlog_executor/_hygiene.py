"""EXEC-STALE-CLEANUP-1 — Executor kalıntılarının kendiliğinden temizliği (yetim ağaç + eski dal).

Tasarım notu: "eski dalı otomatik silmeliydi". Birleştirilemediği için korunan dallar ve yarım
kalan koşuların çalışma ağaçları, artık gerekmedikleri hâlde elle silinene dek birikiyordu.

Ne zaman koşar (her iki yol — worktree ve eski yol; kuru çalışmada hiç):
  * zincir başında (proje kilidi alındıktan sonra, ilk koşudan önce),
  * zincir sonunda (not analizinden ve defterden sonra, kapanıştan önce; ilerleme dosyası `post_run`),
  * zorla iptalden sonra (`_force_cancel.py`; proje kilidi boşsa — bir koşu hâlâ tutuyorsa atlanır).

Sıra: önce ağaçlar (`_worktree_sweep.py` — temiz olan silinir, kirli olan korunur), sonra dallar
(`_branch_retire.py` — karar tablosu orada). Süren koşu (`live`, ilerleme dosyasındaki `running`
koşu) iki adımda da dışarıda kalır. Hiçbir hata koşuyu düşürmez.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Collection

from ._branch_retire import BranchReport, RemoteBranchCleaner, StaleBranchRetirer
from ._git import GitClient
from ._hooks import WorktreeHook
from ._orphans import read_item_lines
from ._post_run_state import PHASE_KEY
from ._worktree_sweep import StaleWorktreeSweeper, SweepReport
from ._worktrees import EXEC_WORKTREES_DIRNAME

logger = logging.getLogger(__name__)

_HOOK_RUN_ID = "temizlik"


@dataclass
class HygieneReport:
    trees: SweepReport = field(default_factory=SweepReport)
    branches: BranchReport = field(default_factory=BranchReport)

    @property
    def retired(self) -> int:
        return len(self.branches.retired)

    @property
    def removed_trees(self) -> int:
        return len(self.trees.removed)

    @property
    def kept_trees(self) -> list:
        return self.trees.kept

    @property
    def worth_announcing(self) -> bool:
        return bool(self.retired or self.removed_trees or self.kept_trees or self.branches.failed)

    def absorb(self, other: "HygieneReport | None") -> "HygieneReport":
        """Zincir başı + sonu tek rapora: silinenler toplanır, korunan ağaçlar en son taramadan."""
        if other is None:
            return self
        self.trees.removed += other.trees.removed
        self.trees.kept = list(other.trees.kept)
        self.branches.retired += other.branches.retired
        self.branches.failed += other.branches.failed
        self.branches.kept = list(other.branches.kept)
        return self

    def to_dict(self) -> dict:
        return {"trees": self.trees.to_dict(), "branches": self.branches.to_dict()}


def backlog_files(root: Path, backlog_file: str | None) -> list[Path]:
    """Maddelerin durumu için okunacak dosyalar: `BACKLOG.md`, koşunun dosyası, öteki `*BACKLOG.md`'ler."""
    ordered = [root / "BACKLOG.md"]
    if backlog_file:
        ordered.append(root / backlog_file)
    ordered += sorted(root.glob("*BACKLOG.md"))
    seen: set[Path] = set()
    out: list[Path] = []
    for path in ordered:
        if path not in seen and path.is_file():
            seen.add(path)
            out.append(path)
    return out


def live_runs(progress_path: Path) -> frozenset[str]:
    """İlerleme dosyasında hâlâ süren koşunun run8'i (koşu sonrası adımındaki koşu süren sayılmaz)."""
    try:
        data = json.loads(progress_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    if not isinstance(data, dict) or data.get("status") != "running" or data.get(PHASE_KEY):
        return frozenset()
    run8 = str(data.get("run_id") or "")[:8]
    return frozenset({run8}) if run8 else frozenset()


class ExecutorHygiene:
    """Bir projenin yetim ağaçlarını ve eski `exec/` dallarını temizler."""

    def __init__(
        self,
        git: GitClient,
        retirer: StaleBranchRetirer,
        sweeper_for: Callable[[Path], StaleWorktreeSweeper],
    ) -> None:
        self._git = git
        self._retirer = retirer
        self._sweeper_for = sweeper_for

    async def tidy(
        self, project_root: Path | str, project_id: str, backlog_file: str | None = None,
        *, live: Collection[str] = (),
    ) -> HygieneReport:
        report = HygieneReport()
        root = Path(os.path.realpath(project_root))
        top = await self._git.toplevel(root)
        if top is None or Path(os.path.realpath(top)) != root:
            return report
        project_dir = root.parent / EXEC_WORKTREES_DIRNAME / project_id
        report.trees = await self._sweeper_for(root).sweep(root, project_dir, live=live)
        base = await self._git.current_branch(root)
        if not base:
            logger.warning("Executor temizliği %s: ana klon detached HEAD — dallara bakılmadı", project_id)
            return report
        lines = read_item_lines(backlog_files(root, backlog_file))
        report.branches = await self._retirer.retire(root, base, lines, live=live)
        if report.worth_announcing:
            logger.warning(
                "Executor temizliği %s: %d dal silindi, %d ağaç silindi, %d kirli ağaç korundu, %d dal korundu",
                project_id, report.retired, report.removed_trees, len(report.kept_trees),
                len(report.branches.kept),
            )
        return report


def create_executor_hygiene(git: GitClient | None = None) -> ExecutorHygiene:
    """Kompozisyon kökü — üretim bağımlılıkları (push kilidi, süreç biçici, proje kancası)."""
    from ..git_push_lock import get_push_lock
    from ._process_reaper import default_process_reaper

    git = git or GitClient()
    reaper = default_process_reaper()
    return ExecutorHygiene(
        git,
        StaleBranchRetirer(git, RemoteBranchCleaner(git, get_push_lock())),
        lambda root: StaleWorktreeSweeper(git, WorktreeHook(root, _HOOK_RUN_ID, 1), reaper),
    )


class ChainHygiene:
    """Zincirin başında ve sonunda temizlik; sonda tek rapor (sonuç + tek Telegram satırı).

    Kuru çalışmada ya da projenin yolu yokken hiçbir şey yapmaz.
    """

    def __init__(
        self,
        *,
        project_id: str,
        project_root: str | None,
        project_name: str,
        backlog_file: str | None,
        progress_path: Path,
        enabled: bool,
        hygiene_factory: Callable[[], ExecutorHygiene] = create_executor_hygiene,
    ) -> None:
        self._project_id = project_id
        self._root = project_root
        self._name = project_name
        self._backlog_file = backlog_file
        self._progress_path = progress_path
        self._enabled = enabled and bool(project_root)
        self._factory = hygiene_factory
        self._start: HygieneReport | None = None

    async def before(self) -> None:
        self._start = await self._tidy("zincir başı")

    async def after(self, result: dict) -> None:
        end = await self._tidy("zincir sonu")
        if self._start is None and end is None:
            return
        combined = (self._start or HygieneReport()).absorb(end)
        if isinstance(result, dict):
            result["hygiene"] = combined.to_dict()
        if combined.worth_announcing:
            from ._hygiene_report import HygieneMessenger

            await HygieneMessenger().report(combined, self._name)

    async def _tidy(self, moment: str) -> HygieneReport | None:
        if not self._enabled:
            return None
        try:
            return await self._factory().tidy(
                self._root, self._project_id, self._backlog_file, live=live_runs(self._progress_path),
            )
        except Exception:  # noqa: BLE001
            logger.exception("Executor temizliği %s (%s) düştü — koşu etkilenmedi", self._project_id, moment)
            return None
