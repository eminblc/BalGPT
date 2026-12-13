"""EXEC-ORPHAN-1 — Yarıda kalan worktree koşularının sahipsiz dalları ve takılı `[~]` maddeleri.

Olay (2026-09-28, my-project, koşu 663f7fa7): koşunun sonuna doğru Bridge OOM ile
öldü → altyapı hatası koşuyu durdurdu (`RunAbort`) → `_resolve_pending`
birleştirme ajanını çağırmadan çakışmış 7 dalı doğrudan `⚠️ birleştirilemedi`
işaretledi. İşaretli `[~]` satırları tasarım gereği ne `reset_stranded_items` ile
pending'e döner ne de `get_pending_items`'a girer; dalı geri getiren hiçbir yol
yoktu. Sonraki koşu temiz bitti, 7 madde 3 gün sessiz kaldı. Sert çöküş/restart'ta
da benzeri olur: `[~]` satırı pending'e döner, madde baştan yapılır, eski dal
(commit'leriyle) sahipsiz kalır.

Bu modül:
  * `scan_orphans` — salt okuma: taban dala birleşmemiş `exec/<run8>/<ID>` dalları
    + BACKLOG'daki `[~]` satırları. Koşu başında (progress + kapanış özeti) ve
    `backlog_status`'ta kullanılır.
  * `plan_recovery` / `claim_recovery` — `recover` kipinde hangi dalın bu koşuda
    sahiplenileceği. Sahiplenilen dal NORMAL birleştirme fazından geçer
    (`WorktreeRun.recover`): temiz merge → `[x]` + kuyruk + post-merge kancası;
    çakışma → birleştirme çalışanı (`_merge_worker.py`) + `--is-ancestor` doğrulaması. O da
    birleştiremezse madde `[ ]`'e döner, satıra "(önceki deneme <dal> dalında,
    commit <sha>)" yazılır, dal SİLİNMEZ.

Kip (`BACKLOG_ORPHAN_RECOVERY`): `report` (varsayılan — yalnız tespit + rapor;
hiçbir dala/satıra dokunulmaz), `recover`, `off`.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable

from ._formats import (
    _CHECKBOX_RE,
    _IN_PROGRESS_MARKER,
    _TABLE_ROW_RE,
    _find_id,
    merge_marker,
    previous_attempt_branch,
)
from ._git import GitClient
from ._worktrees import BRANCH_NAMESPACE
from .parser import BacklogParser

logger = logging.getLogger(__name__)

# `exec/<run8>/<ID>` — madde dalı (çözüm dalı `exec/<run8>/_merge/<ID>` bilerek uymaz).
ITEM_BRANCH_RE = re.compile(rf"^{BRANCH_NAMESPACE}/([0-9a-f]{{8}})/([A-Z][A-Z0-9-]*)$")
_CHECKBOX_STATE_RE = re.compile(r"^- \[([ x~!])\]")
_SUMMARY_BRANCH_LIMIT = 10


class OrphanMode(str, Enum):
    OFF = "off"
    REPORT = "report"
    RECOVER = "recover"


def orphan_mode_from_settings(settings: object) -> OrphanMode:
    """`BACKLOG_ORPHAN_RECOVERY` (yoksa/geçersizse `report` — hiçbir şeye dokunmayan kip)."""
    raw = getattr(settings, "backlog_orphan_recovery", OrphanMode.REPORT.value)
    try:
        return OrphanMode(str(raw).strip().lower())
    except ValueError:
        logger.warning("BACKLOG_ORPHAN_RECOVERY=%r geçersiz — 'report' kullanılıyor", raw)
        return OrphanMode.REPORT


class LineState(str, Enum):
    IN_PROGRESS = "in_progress"   # `- [~]` / 🔄
    PENDING = "pending"           # `- [ ]`
    DONE = "done"                 # `- [x]`
    LOCKED = "locked"             # `- [!]`
    MISSING = "missing"           # BACKLOG'da satırı yok


@dataclass(frozen=True)
class ItemLine:
    item_id: str
    state: LineState
    text: str
    path: Path
    marker: str = ""                 # "pending_merge" | "merge_failed" | ""
    marker_branch: str | None = None
    noted_branch: str | None = None  # "(önceki deneme <dal> dalında …)"


@dataclass(frozen=True)
class OrphanBranch:
    branch: str
    run8: str
    item_id: str
    sha: str
    line: LineState
    parked: bool   # satırda "önceki deneme" notuyla zaten geri verilmiş


@dataclass(frozen=True)
class StuckItem:
    item_id: str
    marker: str
    branch: str | None


@dataclass(frozen=True)
class RecoveryCandidate:
    """Bu koşunun birleştirme fazına alınacak önceki koşu dalı."""

    item_id: str
    item_text: str
    branch: str
    sha: str


@dataclass
class OrphanReport:
    mode: OrphanMode
    branches: list[OrphanBranch] = field(default_factory=list)
    stuck: list[StuckItem] = field(default_factory=list)
    lines: dict[str, ItemLine] = field(default_factory=dict)
    merged_marker_branches: dict[str, str] = field(default_factory=dict)  # dal → sha

    @property
    def orphans(self) -> list[OrphanBranch]:
        return [b for b in self.branches if not b.parked]

    @property
    def parked(self) -> list[OrphanBranch]:
        return [b for b in self.branches if b.parked]

    @property
    def clean(self) -> bool:
        return not self.orphans and not self.stuck

    def to_dict(self) -> dict:
        return {
            "mode": self.mode.value,
            "orphan_branches": len(self.orphans),
            "stuck_items": len(self.stuck),
            "parked_branches": len(self.parked),
            "branches": [
                {
                    "branch": b.branch, "item_id": b.item_id, "sha": b.sha[:12],
                    "line": b.line.value, "parked": b.parked,
                }
                for b in self.branches
            ],
            "stuck": [
                {"item_id": s.item_id, "marker": s.marker, "branch": s.branch} for s in self.stuck
            ],
        }


# ── BACKLOG satırları ────────────────────────────────────────────────────────

def _line_info(line: str, path: Path) -> ItemLine | None:
    state: LineState | None = None
    m = _CHECKBOX_STATE_RE.match(line)
    if m:
        state = {
            " ": LineState.PENDING, "~": LineState.IN_PROGRESS,
            "x": LineState.DONE, "!": LineState.LOCKED,
        }[m.group(1)]
        item_id = _find_id(line)
    else:
        t = _TABLE_ROW_RE.match(line)
        if not t:
            return None
        state = LineState.IN_PROGRESS if t.group(1) == _IN_PROGRESS_MARKER else LineState.PENDING
        item_id = t.group(2)
    if not item_id:
        return None
    marker = merge_marker(line)
    return ItemLine(
        item_id=item_id,
        state=state,
        text=line.rstrip("\n"),
        path=path,
        marker=marker[0] if marker else "",
        marker_branch=marker[1] if marker else None,
        noted_branch=previous_attempt_branch(line),
    )


def read_item_lines(paths: Iterable[Path]) -> dict[str, ItemLine]:
    """BACKLOG dosyalarındaki madde satırları (ID başına ilk satır)."""
    lines: dict[str, ItemLine] = {}
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if not _CHECKBOX_RE.search(text) and not _TABLE_ROW_RE.search(text):
            continue
        for raw in text.splitlines():
            info = _line_info(raw, path)
            if info is not None and info.item_id not in lines:
                lines[info.item_id] = info
    return lines


# ── Tarama ──────────────────────────────────────────────────────────────────

async def _exec_branches(git: GitClient, root: Path, *extra: str) -> list[tuple[str, str]]:
    res = await git.run(
        root, "for-each-ref", *extra, "--sort=-committerdate",
        "--format=%(refname:short) %(objectname)", f"refs/heads/{BRANCH_NAMESPACE}/",
    )
    if not res.ok:
        return []
    out: list[tuple[str, str]] = []
    for row in res.stdout.splitlines():
        name, _, sha = row.strip().partition(" ")
        if name and sha:
            out.append((name, sha))
    return out


async def scan_orphans(
    git: GitClient,
    main_root: Path,
    backlog_paths: Iterable[Path],
    *,
    mode: OrphanMode,
    base_ref: str = "HEAD",
    exclude_run8: str = "",
) -> OrphanReport:
    """Taban dala birleşmemiş madde dalları + takılı `[~]` satırları (salt okuma).

    Git deposu değilse ya da git hata verirse dal listesi boş döner — tarama
    koşuyu/durum ucunu hiçbir zaman bozmaz.
    """
    lines = read_item_lines(backlog_paths)
    report = OrphanReport(mode=mode, lines=lines)
    all_branches = await _exec_branches(git, main_root)
    unmerged = {name for name, _ in await _exec_branches(git, main_root, f"--no-merged={base_ref}")}

    for name, sha in all_branches:
        m = ITEM_BRANCH_RE.match(name)
        if not m or m.group(1) == exclude_run8:
            continue
        if name not in unmerged:
            report.merged_marker_branches[name] = sha
            continue
        item_id = m.group(2)
        line = lines.get(item_id)
        report.branches.append(OrphanBranch(
            branch=name,
            run8=m.group(1),
            item_id=item_id,
            sha=sha,
            line=line.state if line else LineState.MISSING,
            parked=bool(line and line.noted_branch == name),
        ))
    # Birleşmiş dallardan yalnız bir satırın işaretinde anılanlar ilgilendirir.
    marker_branches = {ln.marker_branch for ln in lines.values() if ln.marker_branch}
    report.merged_marker_branches = {
        b: sha for b, sha in report.merged_marker_branches.items() if b in marker_branches
    }

    # Takılı `[~]` = işaretli (⏸/⚠️) satır ya da sahipsiz dalı duran işaretsiz satır.
    # Dalsız işaretsiz `[~]` takılı sayılmaz: koşu başındaki stranded reset onu onarır.
    orphan_items = {b.item_id for b in report.orphans}
    for line in lines.values():
        if line.state is not LineState.IN_PROGRESS:
            continue
        if not line.marker and line.item_id not in orphan_items:
            continue
        if exclude_run8 and line.marker_branch and f"/{exclude_run8}/" in line.marker_branch:
            continue
        report.stuck.append(StuckItem(line.item_id, line.marker, line.marker_branch))
    return report


def plan_recovery(report: OrphanReport, backlog: Path) -> list[RecoveryCandidate]:
    """`recover` kipinde bu koşunun birleştirme fazına alınacak dallar.

    Yalnız satırı bu koşunun BACKLOG dosyasında `[~]` olan maddeler sahiplenilir
    (`[ ]`, `[x]`, `[!]` ya da satırı olmayan dal yalnız raporlanır — biri bilerek
    yeniden başlatmış/kapatmış olabilir). Satırın işaretindeki dal varsa o, yoksa
    maddenin en yeni sahipsiz dalı seçilir. İşaretteki dal zaten taban dala
    birleşmişse de aday olur: normal faz onu "zaten birleşik" görüp `[x]`'e çeker.
    """
    by_item: dict[str, list[OrphanBranch]] = {}
    for b in report.orphans:
        by_item.setdefault(b.item_id, []).append(b)   # en yeni önce (committerdate)
    out: list[RecoveryCandidate] = []
    for item_id, line in report.lines.items():
        if line.state is not LineState.IN_PROGRESS or line.path != backlog:
            continue
        options = by_item.get(item_id, [])
        chosen = next((b for b in options if b.branch == line.marker_branch), None)
        if chosen is None and line.marker_branch in report.merged_marker_branches:
            out.append(RecoveryCandidate(
                item_id, line.text, line.marker_branch,
                report.merged_marker_branches[line.marker_branch],
            ))
            continue
        chosen = chosen or (options[0] if options else None)
        if chosen is not None:
            out.append(RecoveryCandidate(item_id, line.text, chosen.branch, chosen.sha))
    return out


def claim_recovery(parser: BacklogParser, backlog: Path, candidates: list[RecoveryCandidate]) -> None:
    """Adayları `[~] ⏸ birleştirme bekliyor: <dal>` yap — stranded reset ve dağıtım dışında kalsınlar."""
    for c in candidates:
        parser.mark_pending_merge(backlog, c.item_id, c.branch)
    if candidates:
        logger.warning(
            "EXEC-ORPHAN-1: %d sahipsiz dal bu koşuda birleştirme fazına alındı: %s",
            len(candidates), ", ".join(c.branch for c in candidates),
        )


# ── Durum ucu + özet ────────────────────────────────────────────────────────

def _backlog_candidates(project_root: Path, backlog_file: str | None) -> list[Path]:
    paths = [project_root / "BACKLOG.md"]
    if backlog_file and backlog_file != "BACKLOG.md":
        paths.append(project_root / backlog_file)
    return [p for p in paths if p.is_file()]


async def project_orphan_status(
    project_root: str, backlog_file: str | None, mode: OrphanMode, git: GitClient | None = None,
) -> dict | None:
    """`backlog_status` için projenin sahipsiz dal / takılı `[~]` özeti (kip `off` → None)."""
    if mode is OrphanMode.OFF:
        return None
    root = Path(project_root)
    report = await scan_orphans(
        git or GitClient(), root, _backlog_candidates(root, backlog_file), mode=mode,
    )
    return report.to_dict()


def orphan_summary_lines(
    translate: Callable[..., str],
    lang: str,
    report: OrphanReport | None,
    recovered: list[str],
    handed_back: list[str],
) -> list[str]:
    """Kapanış bildiriminin sahipsiz dal satırları (temizse boş)."""
    lines: list[str] = []
    if report is not None and not report.clean:
        branches = "\n".join(f"• `{b.branch}`" for b in report.orphans[:_SUMMARY_BRANCH_LIMIT])
        if len(report.orphans) > _SUMMARY_BRANCH_LIMIT:
            branches += f"\n• … (+{len(report.orphans) - _SUMMARY_BRANCH_LIMIT})"
        lines.append(translate(
            "backlog.orphans_found", lang,
            branches=len(report.orphans), stuck=len(report.stuck), mode=report.mode.value,
            list=branches or "—",
        ))
    if recovered or handed_back:
        lines.append(translate(
            "backlog.orphans_recovered", lang, merged=len(recovered), handed=len(handed_back),
        ))
    return lines
