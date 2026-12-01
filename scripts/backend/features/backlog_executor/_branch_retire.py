"""EXEC-STALE-CLEANUP-1 — Artık gerekmeyen `exec/<run8>/<ID>` dallarını emekliye ayırır (SRP: yalnız dallar).

Olay (2026-12-01): bir madde ilk denemede `post-merge` kancası kırmızı döndüğü için ⚠️ birleştirilemedi,
dalı korundu; aynı zincirin sonraki turunda yeniden koşup başka bir dalla birleşti ve `[x]` oldu — ilk
denemenin dalı (yeni taban üzerinde yeniden yapıldığı için `git cherry` "+" gösteriyordu) klonda kaldı.
Commit'leri taban dalda olan bir başka dal da silinmemişti.

Karar tablosu (`branch_fate`, saf):

  1. Satırın ⏸/⚠️ işareti bu dalı anıyor ve madde `[x]` değil → KORU (birleştirme/kurtarma onu bekliyor).
  2. Dalın commit'leri taban dalda (`git cherry <taban> <dal>` "+" satırı yok) → SİL.
  3. Madde `[x]` ya da BACKLOG'dan kalkmış (DONE'a taşınmış) VE taban dalda, bu dalın erişemediği bir
     commit madde kimliğini anıyor (yeni denemenin birleştirmesi / commit'i) → SİL (yerini yenisi aldı).
     Executor'ın kendi `chore(executor)` defter commit'leri kanıt sayılmaz.
  4. Diğer her durum (açık `[ ]`, `[~]`, `[!]`, kanıtsız `[x]`) → KORU — owner'in elle bakacağı iş.

Yalnız `exec/` ad alanındaki madde dallarına bakılır; süren koşunun (`live`) ve bir çalışma ağacında
checkout'lu dallara dokunulmaz. Silinen dal bir uzağa gönderilmişse (yerelde `refs/remotes/<uzak>/<dal>`
izi varsa) oradan da silinir — `github` uzağı ve push kilidi açıkken hariç; iz yoksa uzağa gidilmez.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Collection, Mapping, Protocol

from ._closing import FORBIDDEN_REMOTES
from ._git import GitClient
from ._orphans import ITEM_BRANCH_RE, ItemLine, LineState
from ._worktrees import BRANCH_NAMESPACE

logger = logging.getLogger(__name__)

_NETWORK_TIMEOUT = 120.0
_BOOKKEEPING_SUBJECT = "chore(executor)"


class BranchFate(str, Enum):
    RETIRE_MERGED = "merged"            # commit'leri taban dalda
    RETIRE_SUPERSEDED = "superseded"    # madde kapandı, başka dal/commit'le birleşti
    KEEP_MARKED = "marked"              # ⏸/⚠️ işareti bu dalı anıyor
    KEEP_OPEN = "open"                  # madde açık / [~] / [!]
    KEEP_NO_EVIDENCE = "no_evidence"    # madde kapalı ama birleşme kanıtı yok

    @property
    def retire(self) -> bool:
        return self in (BranchFate.RETIRE_MERGED, BranchFate.RETIRE_SUPERSEDED)


def item_closed(line: ItemLine | None) -> bool:
    """Madde `[x]` ya da BACKLOG'dan kalkmış (DONE'a taşınmış / silinmiş)."""
    return line is None or line.state is LineState.DONE


def branch_fate(branch: str, line: ItemLine | None, *, cherry_empty: bool, superseded: bool) -> BranchFate:
    """Karar tablosu (modül belgesi) — git'e gitmez."""
    if line is not None and line.marker_branch == branch and line.state is not LineState.DONE:
        return BranchFate.KEEP_MARKED
    if cherry_empty:
        return BranchFate.RETIRE_MERGED
    if item_closed(line):
        return BranchFate.RETIRE_SUPERSEDED if superseded else BranchFate.KEEP_NO_EVIDENCE
    return BranchFate.KEEP_OPEN


def mentions_item(message: str, item_id: str) -> bool:
    """Mesaj kimliği tam olarak anıyor mu (`A-1` ≠ `A-1-FU1`, `XA-1`)."""
    return re.search(rf"(?<![A-Za-z0-9-]){re.escape(item_id)}(?![A-Za-z0-9-])", message) is not None


@dataclass(frozen=True)
class BranchOutcome:
    branch: str
    item_id: str
    sha: str
    fate: BranchFate
    remotes: tuple[str, ...] = ()   # dalın da silindiği uzaklar
    error: str = ""                 # silme başarısızsa


@dataclass
class BranchReport:
    retired: list[BranchOutcome] = field(default_factory=list)
    kept: list[BranchOutcome] = field(default_factory=list)
    failed: list[BranchOutcome] = field(default_factory=list)

    def to_dict(self) -> dict:
        def row(o: BranchOutcome) -> dict:
            return {
                "branch": o.branch, "item_id": o.item_id, "sha": o.sha[:12], "fate": o.fate.value,
                **({"remotes": list(o.remotes)} if o.remotes else {}),
                **({"error": o.error} if o.error else {}),
            }
        return {
            "retired": [row(o) for o in self.retired],
            "kept": [row(o) for o in self.kept],
            "failed": [row(o) for o in self.failed],
        }


class PushGate(Protocol):
    """Push kilidi (`git_push_lock.GitPushLock`) — yalnız `check` kullanılır."""

    def check(self, repo_path: str | Path): ...


class RemoteBranchCleaner:
    """Silinen yerel dalın uzaktaki kopyasını siler — yalnız yerelde izi olan, izinli uzaklarda."""

    def __init__(self, git: GitClient, push_gate: PushGate | None = None) -> None:
        self._git = git
        self._gate = push_gate

    async def tracked_remotes(self, root: Path, branch: str) -> list[str]:
        res = await self._git.run(root, "for-each-ref", "--format=%(refname)", f"refs/remotes/*/{branch}")
        if not res.ok:
            return []
        suffix = f"/{branch}"
        remotes: list[str] = []
        for ref in res.stdout.split():
            if ref.startswith("refs/remotes/") and ref.endswith(suffix):
                remotes.append(ref[len("refs/remotes/"):-len(suffix)])
        return remotes

    async def delete(self, root: Path, branch: str, remotes: Collection[str]) -> tuple[list[str], list[str]]:
        """(silinen uzaklar, sorunlar)."""
        deleted: list[str] = []
        problems: list[str] = []
        if remotes and self._gate is not None:
            state = self._gate.check(root)
            if getattr(state, "locked", False):
                return [], [f"push kilidi açık — uzaktaki {branch} silinmedi"]
        for remote in remotes:
            if remote in FORBIDDEN_REMOTES:
                problems.append(f"{remote} uzağına gidilmez — {branch} orada kaldı")
                continue
            res = await self._git.run(root, "push", "-q", remote, "--delete", branch, timeout=_NETWORK_TIMEOUT)
            if res.ok:
                deleted.append(remote)
            else:
                problems.append(f"{remote}/{branch} silinemedi: {res.tail(200)}")
        return deleted, problems


class StaleBranchRetirer:
    """Projenin `exec/` madde dallarını karar tablosuna göre siler ya da korur."""

    def __init__(self, git: GitClient, remote: RemoteBranchCleaner) -> None:
        self._git = git
        self._remote = remote

    async def retire(
        self, root: Path, base: str, lines: Mapping[str, ItemLine], *, live: Collection[str] = (),
    ) -> BranchReport:
        report = BranchReport()
        busy = await self._checked_out(root)
        for name, sha in await self._branches(root):
            match = ITEM_BRANCH_RE.match(name)
            if not match or match.group(1) in live or name in busy:
                continue
            item_id = match.group(2)
            fate = await self._fate(root, base, name, item_id, lines.get(item_id))
            if fate is None:
                continue
            outcome = BranchOutcome(name, item_id, sha, fate)
            if not fate.retire:
                report.kept.append(outcome)
                continue
            await self._delete(root, outcome, report)
        return report

    async def _fate(self, root: Path, base: str, branch: str, item_id: str, line: ItemLine | None) -> BranchFate | None:
        cherry = await self._git.run(root, "cherry", base, branch)
        if not cherry.ok:
            logger.warning("Dal emekliliği: %s için git cherry okunamadı — dokunulmadı (%s)", branch, cherry.tail(200))
            return None
        cherry_empty = not any(row.startswith("+") for row in cherry.stdout.splitlines())
        superseded = False
        if not cherry_empty and item_closed(line):
            superseded = await self._merged_elsewhere(root, base, branch, item_id)
        return branch_fate(branch, line, cherry_empty=cherry_empty, superseded=superseded)

    async def _merged_elsewhere(self, root: Path, base: str, branch: str, item_id: str) -> bool:
        """Taban dalda, bu dalın erişemediği ve kimliği anan (defter dışı) bir commit var mı?"""
        res = await self._git.run(
            root, "log", "--fixed-strings", f"--grep={item_id}", "--format=%s%x1f%b%x1e", f"{branch}..{base}",
        )
        if not res.ok:
            return False
        for record in res.stdout.split("\x1e"):
            subject, _, body = record.strip("\n").partition("\x1f")
            if not subject or subject.startswith(_BOOKKEEPING_SUBJECT):
                continue
            if mentions_item(f"{subject}\n{body}", item_id):
                return True
        return False

    async def _delete(self, root: Path, outcome: BranchOutcome, report: BranchReport) -> None:
        remotes = await self._remote.tracked_remotes(root, outcome.branch)
        res = await self._git.run(root, "branch", "-D", outcome.branch)
        if not res.ok:
            failed = BranchOutcome(outcome.branch, outcome.item_id, outcome.sha, outcome.fate, error=res.tail(200))
            report.failed.append(failed)
            logger.warning("Dal emekliliği: %s silinemedi: %s", outcome.branch, failed.error)
            return
        deleted, problems = await self._remote.delete(root, outcome.branch, remotes)
        for problem in problems:
            logger.warning("Dal emekliliği: %s", problem)
        report.retired.append(BranchOutcome(
            outcome.branch, outcome.item_id, outcome.sha, outcome.fate, remotes=tuple(deleted),
        ))
        logger.warning(
            "Dal emekliliği: %s silindi (%s, madde %s, commit %s%s)",
            outcome.branch, outcome.fate.value, outcome.item_id, outcome.sha[:12],
            f", uzak: {', '.join(deleted)}" if deleted else "",
        )

    async def _branches(self, root: Path) -> list[tuple[str, str]]:
        res = await self._git.run(
            root, "for-each-ref", "--format=%(refname:short) %(objectname)", f"refs/heads/{BRANCH_NAMESPACE}/",
        )
        if not res.ok:
            return []
        out: list[tuple[str, str]] = []
        for row in res.stdout.splitlines():
            name, _, sha = row.strip().partition(" ")
            if name and sha:
                out.append((name, sha))
        return out

    async def _checked_out(self, root: Path) -> set[str]:
        """Herhangi bir çalışma ağacında checkout'lu dallar (git onları silmez; biz de denemeyiz)."""
        res = await self._git.run(root, "worktree", "list", "--porcelain")
        if not res.ok:
            return set()
        prefix = "branch refs/heads/"
        return {row[len(prefix):].strip() for row in res.stdout.splitlines() if row.startswith(prefix)}
