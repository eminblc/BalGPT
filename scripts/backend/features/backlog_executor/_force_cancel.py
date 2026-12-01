"""EXEC-FORCE-CANCEL-1 — backlog executor'ı ZORLA durdurma.

Normal durdurma (`/backlog` Durdur, rcc cancel) madde sınırında bekler: süren maddeler biter. Zorla iptal
beklemez (owner kararları 2026-10-30):

  1. İptal + zorla iptal bayrakları kalkar (yeni madde başlamaz; kesilen madde başarısız sayılmaz — K3).
  2. Koşunun Bridge oturumları öldürülür: işlenen maddeler (`executor_<ITEM_ID>`), birleştirme ajanı
     (`executor_merge_<run8>`) ve not analizi (`executor_notes_<run8>`). Bridge süreç grubunu öldürür —
     maddenin başlattığı test / derleme süreçleri de ölür.
  3. Koşu görevi `cancel()` edilir; kapanış ve not analizi koşmaz (K2). Worktree ağaçları silinmez, işaretlenir (K3).
  4. Temizlik: yarım `git merge` geri alınır, takılı `[~]` maddeler `[ ]`'e döner, ilerleme dosyası ve
     `agent_runs` 'cancelled' yazılır. Zincir kaydı (`chain`, EXEC-AUTO-CONTINUE-1) da kapanır
     (EXEC-FORCE-CANCEL-CHAIN-1): görev iptali `AutoContinueChain`'i raporlayıcıya uğramadan keser, kapatmazsak
     `chain.status` "running" kalırdı.
  5. EXEC-STALE-CLEANUP-1: görev bittiyse ve proje kilidi boşsa tam temizlik (`_hygiene.py`) — işaretli
     ağaçlardan temiz olanlar silinir, kirli olanlar korunur; artık gerekmeyen `exec/` dalları emekliye ayrılır.

Çağıran iki aşamalı onayı kendisi sorar (`menu_backlog_force_cancel.py`); bu modül yalnız işi yapar.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from ._auto_continue import ChainStop
from ._git import GitClient

logger = logging.getLogger(__name__)

TASK_WAIT_S = 30.0
_KILLED_REASONS = {"sigterm_sent", "approval_cancelled"}
CHAIN_FORCE_CANCEL_DETAIL = "zorla durduruldu (EXEC-FORCE-CANCEL-1)"


@dataclass
class ForceCancelReport:
    project_id: str
    running: bool
    sessions_killed: list[str] = field(default_factory=list)
    tasks_cancelled: int = 0
    items_reset: int = 0
    merge_aborted: bool = False
    runs_marked: int = 0
    problems: list[str] = field(default_factory=list)
    hygiene: dict | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def executor_sessions(progress: dict) -> list[str]:
    """Koşunun Bridge oturum kimlikleri (ilerleme dosyasından)."""
    run8 = str(progress.get("run_id") or "")[:8]
    sessions = [f"executor_{item}" for item in progress.get("in_progress") or [] if item]
    if run8:
        sessions += [f"executor_merge_{run8}", f"executor_notes_{run8}"]
    return sessions


def close_chain(progress: dict) -> bool:
    """İlerleme dosyasındaki süren zinciri `stopped/cancelled` kapat; kapattıysa True.

    Zincir yoksa (otomatik devamsız koşu) ya da zaten durmuşsa (kendi nedeniyle bitmiş) dokunulmaz.
    """
    chain = progress.get("chain")
    if not isinstance(chain, dict) or chain.get("status") == "stopped":
        return False
    chain.update({"status": "stopped", "stop": ChainStop.CANCELLED.value, "detail": CHAIN_FORCE_CANCEL_DETAIL})
    return True


class ForceCanceller:
    """Zorla iptalin akışı. Bağımlılıklar enjekte edilir (DIP; testte sahteleri verilir)."""

    def __init__(
        self,
        *,
        bridge_cancel: Callable[[str], Awaitable[str]],
        read_progress: Callable[[str], dict],
        write_progress: Callable[[str, dict], None],
        project_root: Callable[[str], Awaitable[Path | None]],
        mark_runs_cancelled: Callable[[str], Awaitable[int]],
        reset_stranded: Callable[[Path], int],
        git: GitClient | None = None,
        tidy: Callable[[str, dict], Awaitable[dict | None]] | None = None,
    ) -> None:
        self._bridge_cancel = bridge_cancel
        self._read_progress = read_progress
        self._write_progress = write_progress
        self._project_root = project_root
        self._mark_runs_cancelled = mark_runs_cancelled
        self._reset_stranded = reset_stranded
        self._git = git or GitClient()
        self._tidy = tidy

    async def cancel(self, project_id: str) -> ForceCancelReport:
        from ...guards.runtime_state import backlog_tasks, request_backlog_force_cancel

        progress = self._read_progress(project_id)
        tasks = [task for task in backlog_tasks(project_id) if not task.done()]
        report = ForceCancelReport(project_id, running=bool(tasks) or progress.get("status") == "running")
        request_backlog_force_cancel(project_id)

        for session in executor_sessions(progress):
            reason = await self._bridge_cancel(session)
            if reason in _KILLED_REASONS:
                report.sessions_killed.append(session)

        for task in tasks:
            task.cancel()
        pending: set = set()
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=TASK_WAIT_S)
            report.tasks_cancelled = len(done)
            if pending:
                report.problems.append(f"{len(pending)} görev {int(TASK_WAIT_S)} sn içinde bitmedi")

        await self._clean_up(project_id, progress, report)
        if not pending:
            await self._tidy_up(project_id, progress, report)
        logger.warning("EXEC-FORCE-CANCEL %s: %s", project_id, report.to_dict())
        return report

    async def _tidy_up(self, project_id: str, progress: dict, report: ForceCancelReport) -> None:
        """EXEC-STALE-CLEANUP-1: kesilen koşunun temiz ağaçları + eski dallar (bitmeyen görev varsa hiç)."""
        if self._tidy is None:
            return
        try:
            report.hygiene = await self._tidy(project_id, progress)
        except Exception as exc:  # noqa: BLE001
            report.problems.append(f"temizlik: {exc}")

    async def _clean_up(self, project_id: str, progress: dict, report: ForceCancelReport) -> None:
        root = await self._project_root(project_id)
        if root is not None:
            if (root / ".git" / "MERGE_HEAD").exists():
                aborted = await self._git.run(root, "merge", "--abort")
                report.merge_aborted = aborted.ok
                if not aborted.ok:
                    report.problems.append(f"merge --abort: {aborted.tail()}")
            backlog = root / (progress.get("backlog_path") or "BACKLOG.md")
            if backlog.is_file():
                try:
                    report.items_reset = self._reset_stranded(backlog)
                except Exception as exc:  # noqa: BLE001
                    report.problems.append(f"[~] sıfırlanamadı: {exc}")
        if progress:
            progress.update({"status": "cancelled", "force_cancelled": True, "in_progress": [], "merging": None})
            close_chain(progress)
            try:
                self._write_progress(project_id, progress)
            except Exception as exc:  # noqa: BLE001
                report.problems.append(f"ilerleme dosyası yazılamadı: {exc}")
        report.runs_marked = await self._mark_runs_cancelled(project_id)


def create_force_canceller() -> ForceCanceller:
    """Gerçek bağımlılıklarla kur (Bridge, ilerleme dosyası, proje kaydı, agent_runs, parser)."""
    from ...store.repositories.agent_run_repo import agent_run_cancel, agent_run_list_active
    from ...store.repositories.project_repo import project_get
    from ..remote_cc.job_cancel import _cancel_bridge_session
    from .parser import BacklogParser
    from .runner import _progress_file_path

    def read_progress(project_id: str) -> dict:
        path = _progress_file_path(project_id)
        try:
            return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except (OSError, ValueError):
            return {}

    def write_progress(project_id: str, data: dict) -> None:
        path = _progress_file_path(project_id)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    async def project_root(project_id: str) -> Path | None:
        project = await project_get(project_id)
        return Path(project["path"]) if project and project.get("path") else None

    async def mark_runs_cancelled(project_id: str) -> int:
        runs = [r for r in await agent_run_list_active()
                if r.get("agent_type") == "backlog_executor" and r.get("project_id") == project_id]
        for run in runs:
            await agent_run_cancel(run["id"])
        return len(runs)

    async def tidy(project_id: str, progress: dict) -> dict | None:
        # Kilit bir koşuda (kuyrukta bekleyen dahil) ise ona dokunulmaz; sonraki zincir başı temizler.
        from ._hygiene import create_executor_hygiene
        from .runner import _get_run_lock

        root = await project_root(project_id)
        lock = _get_run_lock(project_id)
        if root is None or lock.locked():
            return None
        async with lock:
            report = await create_executor_hygiene().tidy(root, project_id, progress.get("backlog_file"))
        return report.to_dict()

    return ForceCanceller(
        bridge_cancel=_cancel_bridge_session,
        read_progress=read_progress,
        write_progress=write_progress,
        project_root=project_root,
        mark_runs_cancelled=mark_runs_cancelled,
        reset_stranded=lambda path: BacklogParser().reset_stranded_items(path),
        tidy=tidy,
    )
