"""EXEC-CLOSING-1 — koşu sonu kapanışı: ana klonu commit'le + Gitea'ya ileri sar, kardeş depoları eşitle.

Tasarım notu, my-project depo ayrımından sonra — Mac / sunucu / Gitea üç kopya ayrışıyordu):
  1. Koşu (otomatik devam zinciri dahil) TEMİZ bittiyse ana klondaki İZLENEN değişiklikler tek
     `chore(executor)` commit'inde toplanır; izlenmeyen dosyaya dokunulmaz (sır sızıntısı riski).
  2. Dal yalnız İLERİ SARMA ile uzağa gönderilir. Uzak ilerlemişse (ayrışma) durulur ve bildirilir —
     rebase, force, `--no-verify` YOK (GUARDRAILS 8/8b; `github` remote'una push reddedilir; push kilidi okunur).
  3. Kardeş depolar (ör. my-project-docs) temiz ve geride ise `merge --ff-only` ile çekilir; kirli / önde /
     ayrışmışsa dokunulmaz, yalnız raporlanır.
  4. Sonuç tek Telegram mesajıyla bildirilir (`_closing_report.py`).

Açma: proje `metadata.executor_closing = {"remote": "gitea", "branch": "develop", "siblings": ["../my-project-docs"]}`
(kuruluma özel — remote adı klondan kloda değişir) + `BACKLOG_CLOSING_ENABLED` (varsayılan açık; metadata yoksa iş yok).
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Protocol

from ._git import GitClient

logger = logging.getLogger(__name__)

FORBIDDEN_REMOTES = frozenset({"github"})
_NETWORK_TIMEOUT = 120.0


class RepoState(str, Enum):
    PUSHED = "pushed"
    PULLED = "pulled"
    UP_TO_DATE = "up_to_date"
    DIVERGED = "diverged"
    AHEAD = "ahead"
    DIRTY = "dirty"
    LOCKED = "locked"
    WRONG_BRANCH = "wrong_branch"
    NO_UPSTREAM = "no_upstream"
    MISSING = "missing"
    REFUSED = "refused"
    FAILED = "failed"


@dataclass(frozen=True)
class RepoReport:
    name: str
    state: RepoState
    detail: str = ""
    committed: int = 0  # kapanış commit'ine giren izlenen dosya sayısı (yalnız ana klon)


@dataclass(frozen=True)
class ClosingReport:
    main: RepoReport
    siblings: list[RepoReport] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "main": {**asdict(self.main), "state": self.main.state.value},
            "siblings": [{**asdict(s), "state": s.state.value} for s in self.siblings],
        }


@dataclass(frozen=True)
class ClosingConfig:
    root: Path
    remote: str
    branch: str
    siblings: tuple[Path, ...] = ()

    @classmethod
    def from_project(cls, project: dict, projects_dir: Path) -> "ClosingConfig | None":
        """Proje metadata'sından kapanış ayarı; yoksa ya da bozuksa None (kapanış yok)."""
        try:
            meta = json.loads(project.get("metadata") or "{}")
        except (TypeError, ValueError):
            return None
        raw = meta.get("executor_closing") if isinstance(meta, dict) else None
        if not isinstance(raw, dict) or not raw.get("remote") or not raw.get("branch") or not project.get("path"):
            return None
        root = Path(project["path"]).resolve()
        base = projects_dir.resolve()
        siblings: list[Path] = []
        for rel in raw.get("siblings") or []:
            candidate = (root / str(rel)).resolve()
            if candidate != root and base in candidate.parents:
                siblings.append(candidate)
            else:
                logger.warning("EXEC-CLOSING: kardeş depo proje dizini dışında, yok sayıldı: %s", rel)
        return cls(root=root, remote=str(raw["remote"]), branch=str(raw["branch"]), siblings=tuple(siblings))


def is_clean_finish(result: dict, *, dry_run: bool, cancel_requested: bool) -> bool:
    """Kapanış yalnız temiz bitişte: kuru çalışma, iptal, altyapı arızası ve atlanan koşu hariç."""
    if dry_run or cancel_requested or not result.get("run_id") or result.get("fault"):
        return False
    stop = (result.get("chain") or {}).get("stop")
    return stop not in {"cancelled", "fault"}


class PushLockCheck(Protocol):
    def check(self, repo_path: str | Path): ...


class MainRepoCloser:
    """Ana klon: izlenen değişiklikleri commit'le, ileri sarma ile uzağa gönder."""

    def __init__(self, git: GitClient, push_lock: PushLockCheck) -> None:
        self._git = git
        self._lock = push_lock

    async def close(self, cfg: ClosingConfig, label: str) -> RepoReport:
        name = cfg.root.name
        if cfg.remote in FORBIDDEN_REMOTES:
            return RepoReport(name, RepoState.REFUSED, f"remote={cfg.remote}")
        branch = await self._git.current_branch(cfg.root)
        if branch != cfg.branch:
            return RepoReport(name, RepoState.WRONG_BRANCH, f"{branch or 'detached'} ≠ {cfg.branch}")
        committed, failure = await self._commit_tracked(cfg.root, label)
        if failure:
            return RepoReport(name, RepoState.FAILED, f"commit: {failure}")
        state = self._lock.check(cfg.root)
        if getattr(state, "locked", False):
            return RepoReport(name, RepoState.LOCKED, getattr(state, "reason", ""), committed)
        return await self._push_ff(cfg, name, committed)

    async def _commit_tracked(self, root: Path, label: str) -> tuple[int, str]:
        dirty = await self._git.dirty_paths(root)
        if dirty is None:
            return 0, "git status okunamadı"
        if not dirty:
            return 0, ""
        added = await self._git.run(root, "add", "-u")
        if not added.ok:
            return 0, added.tail()
        message = f"chore(executor): {label or 'koşu'} koşu sonu kapanışı — {len(dirty)} izlenen dosya"
        done = await self._git.run(root, "commit", "-q", "-m", message)
        return (len(dirty), "") if done.ok else (0, done.tail())

    async def _push_ff(self, cfg: ClosingConfig, name: str, committed: int) -> RepoReport:
        remote_ref = f"{cfg.remote}/{cfg.branch}"
        fetched = await self._git.run(cfg.root, "fetch", "-q", cfg.remote, cfg.branch, timeout=_NETWORK_TIMEOUT)
        if not fetched.ok:
            return RepoReport(name, RepoState.FAILED, f"fetch: {fetched.tail()}", committed)
        if not (await self._git.run(cfg.root, "merge-base", "--is-ancestor", remote_ref, "HEAD")).ok:
            return RepoReport(name, RepoState.DIVERGED, f"{remote_ref} ilerlemiş — eşitleme gerekiyor", committed)
        count = await self._git.run(cfg.root, "rev-list", "--count", f"{remote_ref}..HEAD")
        ahead = int(count.stdout.strip() or 0) if count.ok else 0
        if ahead == 0:
            return RepoReport(name, RepoState.UP_TO_DATE, remote_ref, committed)
        pushed = await self._git.run(cfg.root, "push", "-q", cfg.remote, f"HEAD:refs/heads/{cfg.branch}", timeout=_NETWORK_TIMEOUT)
        if not pushed.ok:
            return RepoReport(name, RepoState.FAILED, f"push: {pushed.tail()}", committed)
        return RepoReport(name, RepoState.PUSHED, f"{ahead} commit → {remote_ref}", committed)


class SiblingSyncer:
    """Kardeş depo: temiz ve geride ise ileri sar; aksi hâlde dokunmadan raporla."""

    def __init__(self, git: GitClient) -> None:
        self._git = git

    async def sync(self, path: Path) -> RepoReport:
        name = path.name
        top = await self._git.toplevel(path)
        if top is None or top.resolve() != path.resolve():
            return RepoReport(name, RepoState.MISSING, str(path))
        dirty = await self._git.dirty_paths(path)
        if dirty is None or dirty:
            return RepoReport(name, RepoState.DIRTY, f"{len(dirty or ())} izlenen dosya")
        upstream = await self._git.run(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        if not upstream.ok or "/" not in upstream.stdout:
            return RepoReport(name, RepoState.NO_UPSTREAM)
        remote = upstream.stdout.strip().split("/", 1)[0]
        fetched = await self._git.run(path, "fetch", "-q", remote, timeout=_NETWORK_TIMEOUT)
        if not fetched.ok:
            return RepoReport(name, RepoState.FAILED, f"fetch: {fetched.tail()}")
        counts = await self._git.run(path, "rev-list", "--left-right", "--count", "HEAD...@{u}")
        ahead, behind = (int(x) for x in counts.stdout.split()) if counts.ok else (0, 0)
        if ahead and behind:
            return RepoReport(name, RepoState.DIVERGED, f"{ahead} önde, {behind} geride")
        if ahead:
            return RepoReport(name, RepoState.AHEAD, f"{ahead} commit gönderilmemiş")
        if not behind:
            return RepoReport(name, RepoState.UP_TO_DATE)
        merged = await self._git.run(path, "merge", "-q", "--ff-only", "@{u}")
        if not merged.ok:
            return RepoReport(name, RepoState.FAILED, f"pull: {merged.tail()}")
        return RepoReport(name, RepoState.PULLED, f"{behind} commit")


class ClosingReporter(Protocol):
    async def report(self, report: ClosingReport, project_name: str) -> None: ...


class RunCloser:
    """Kapanışın akışı: ana klon → kardeşler → tek rapor."""

    def __init__(self, main: MainRepoCloser, siblings: SiblingSyncer, reporter: ClosingReporter) -> None:
        self._main = main
        self._siblings = siblings
        self._reporter = reporter

    async def close(self, cfg: ClosingConfig, *, label: str, project_name: str) -> ClosingReport:
        main = await self._main.close(cfg, label)
        siblings = [await self._siblings.sync(path) for path in cfg.siblings]
        report = ClosingReport(main, siblings)
        logger.info("EXEC-CLOSING %s: %s", project_name, report.to_dict())
        await self._reporter.report(report, project_name)
        return report


def create_run_closer() -> RunCloser:
    """Kompozisyon kökü — üretim bağımlılıkları."""
    from ..git_push_lock import get_push_lock
    from ._closing_report import ClosingMessenger

    git = GitClient()
    return RunCloser(MainRepoCloser(git, get_push_lock()), SiblingSyncer(git), ClosingMessenger())
