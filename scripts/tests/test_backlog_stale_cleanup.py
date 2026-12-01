"""EXEC-STALE-CLEANUP-1 — eski `exec/` dallarının emekliliği + yetim çalışma ağaçlarının süpürülmesi.

Gerçek geçici git deposu (taban dal `develop`) kurulur; zincir başı / sonu ve zorla iptal yolunun
bağlantısı sahte bağımlılıklarla sınanır.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.features.backlog_executor._branch_retire import (
    BranchFate,
    RemoteBranchCleaner,
    StaleBranchRetirer,
    branch_fate,
    mentions_item,
)
from backend.features.backlog_executor._hygiene import (
    ChainHygiene,
    ExecutorHygiene,
    HygieneReport,
    backlog_files,
    live_runs,
)
from backend.features.backlog_executor._orphans import ItemLine, LineState
from backend.features.backlog_executor._worktree_sweep import PRESERVE_MARKER, StaleWorktreeSweeper
from backend.features.backlog_executor._git import GitClient

_PROJECT_ID = "demo"
_OLD = "aaaaaaaa"     # bitmiş (eski) koşu
_NEW = "bbbbbbbb"     # yeni deneme
_LIVE = "cccccccc"    # süren koşu


# ── Yardımcılar ──────────────────────────────────────────────────────────────

def _git(path: Path | str, *args: str, check: bool = True) -> str:
    res = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=False)
    if check and res.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {res.stderr}")
    return res.stdout


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _commit(repo: Path, rel: str, content: str, message: str) -> str:
    _write(repo / rel, content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _make_repo(tmp_path: Path, items: str) -> Path:
    repo = tmp_path / "projects" / _PROJECT_ID
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "develop")
    _git(repo, "config", "user.email", "exec@test")
    _git(repo, "config", "user.name", "exec-test")
    _git(repo, "config", "commit.gpgsign", "false")
    _write(repo / "BACKLOG.md", f"# BACKLOG\n\n## 🟠 Yüksek\n{items}")
    _commit(repo, "app.txt", "taban\n", "init")
    return repo


def _branch_with_commit(repo: Path, branch: str, rel: str, content: str, message: str) -> str:
    """Taban daldan dal kes, bir commit at, tabana geri dön (dal commit'iyle kalır)."""
    _git(repo, "switch", "-q", "-c", branch, "develop")
    sha = _commit(repo, rel, content, message)
    _git(repo, "switch", "-q", "develop")
    return sha


def _set_backlog(repo: Path, items: str) -> None:
    _commit(repo, "BACKLOG.md", f"# BACKLOG\n\n## 🟠 Yüksek\n{items}", "docs(backlog): satırlar")


def _exec_branches(repo: Path) -> list[str]:
    out = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/exec/")
    return sorted(b for b in out.splitlines() if b)


def _all_branches(repo: Path) -> list[str]:
    out = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/")
    return sorted(b for b in out.splitlines() if b)


def _wt_dir(repo: Path) -> Path:
    return repo.parent / ".exec-worktrees" / _PROJECT_ID


def _add_tree(repo: Path, run8: str, slot: str = "w1", branch: str | None = None) -> Path:
    path = _wt_dir(repo) / run8 / slot
    path.parent.mkdir(parents=True, exist_ok=True)
    if branch:
        _git(repo, "worktree", "add", "-q", "-b", branch, str(path), "develop")
    else:
        _git(repo, "worktree", "add", "-q", "--detach", str(path), "develop")
    return path


class _Hook:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def run(self, phase, cwd, slot, item_id=None):
        self.calls.append((phase.value, Path(cwd).name, slot))
        return MagicMock(ok=True)


def _hygiene(git: GitClient | None = None, hook: _Hook | None = None, gate=None) -> ExecutorHygiene:
    git = git or GitClient()
    hook = hook or _Hook()
    return ExecutorHygiene(
        git,
        StaleBranchRetirer(git, RemoteBranchCleaner(git, gate)),
        lambda root: StaleWorktreeSweeper(git, hook),
    )


async def _tidy(repo: Path, live=(), **kw) -> HygieneReport:
    return await _hygiene(**kw).tidy(repo, _PROJECT_ID, None, live=live)


# ── Karar tablosu (saf) ───────────────────────────────────────────────────────

def _line(state: LineState, marker_branch: str | None = None) -> ItemLine:
    return ItemLine("A-1", state, "- [?] [A-1] iş", Path("BACKLOG.md"),
                    marker="merge_failed" if marker_branch else "", marker_branch=marker_branch)


@pytest.mark.parametrize(("line", "cherry_empty", "superseded", "fate"), [
    (_line(LineState.PENDING), True, False, BranchFate.RETIRE_MERGED),
    (_line(LineState.DONE), True, False, BranchFate.RETIRE_MERGED),
    (_line(LineState.DONE), False, True, BranchFate.RETIRE_SUPERSEDED),
    (None, False, True, BranchFate.RETIRE_SUPERSEDED),                  # DONE'a taşınmış
    (_line(LineState.DONE), False, False, BranchFate.KEEP_NO_EVIDENCE),
    (None, False, False, BranchFate.KEEP_NO_EVIDENCE),
    (_line(LineState.PENDING), False, True, BranchFate.KEEP_OPEN),       # açık madde: kanıt yetmez
    (_line(LineState.LOCKED), False, True, BranchFate.KEEP_OPEN),        # [!]
    (_line(LineState.IN_PROGRESS), False, False, BranchFate.KEEP_OPEN),
    (_line(LineState.IN_PROGRESS, "exec/aaaaaaaa/A-1"), True, False, BranchFate.KEEP_MARKED),  # ⚠️ dalı anıyor
    (_line(LineState.IN_PROGRESS, "exec/bbbbbbbb/A-1"), True, False, BranchFate.RETIRE_MERGED),
])
def test_branch_fate_table(line, cherry_empty, superseded, fate):
    assert branch_fate("exec/aaaaaaaa/A-1", line, cherry_empty=cherry_empty, superseded=superseded) is fate


def test_mentions_item_is_exact():
    assert mentions_item("feat(x): iş (A-1)", "A-1")
    assert mentions_item("Merge branch 'exec/bbbbbbbb/A-1' into develop", "A-1")
    assert not mentions_item("feat(x): takip (A-1-FU1)", "A-1")
    assert not mentions_item("feat(x): XA-1 başka", "A-1")
    assert not mentions_item("feat(x): A-12", "A-1")


# ── Dallar (gerçek git) ──────────────────────────────────────────────────────

async def test_cherry_empty_branch_is_deleted(tmp_path):
    repo = _make_repo(tmp_path, "- [x] [A-1] bitti\n")
    sha = _branch_with_commit(repo, f"exec/{_OLD}/A-1", "a.txt", "A\n", "feat: a (A-1)")
    _git(repo, "cherry-pick", sha)      # aynı yama tabanda, farklı commit

    report = await _tidy(repo)

    assert _exec_branches(repo) == []
    assert [(o.branch, o.fate) for o in report.branches.retired] == [(f"exec/{_OLD}/A-1", BranchFate.RETIRE_MERGED)]


async def test_branch_already_ancestor_is_deleted_even_if_item_open(tmp_path):
    repo = _make_repo(tmp_path, "- [ ] [A-1] açık\n")
    _git(repo, "branch", f"exec/{_OLD}/A-1")       # tabanda olmayan commit yok

    await _tidy(repo)

    assert _exec_branches(repo) == []


async def test_done_item_merged_through_another_branch_retires_old_attempt(tmp_path):
    """Olayın kendisi: ilk deneme ⚠️ kaldı, ikinci deneme yeni tabanda yeniden yapılıp birleşti."""
    repo = _make_repo(tmp_path, "- [ ] [A-1] iş\n")
    old = f"exec/{_OLD}/A-1"
    _branch_with_commit(repo, old, "a.txt", "ilk deneme\n", "feat: ilk deneme (A-1)")
    _commit(repo, "app.txt", "taban ilerledi\n", "feat: başka iş (B-2)")
    new = f"exec/{_NEW}/A-1"
    _branch_with_commit(repo, new, "a.txt", "ikinci deneme\n", "feat: ikinci deneme (A-1)")
    _git(repo, "merge", "-q", "--no-ff", "-m", f"Merge branch '{new}' into develop", new)
    _git(repo, "branch", "-D", new)
    _set_backlog(repo, "- [x] [A-1] iş\n")
    assert "+" in _git(repo, "cherry", "develop", old)   # yama farklı: cherry "+" gösteriyor

    report = await _tidy(repo)

    assert _exec_branches(repo) == []
    assert report.branches.retired[0].fate is BranchFate.RETIRE_SUPERSEDED


async def test_item_moved_to_done_file_and_merged_elsewhere_is_retired(tmp_path):
    repo = _make_repo(tmp_path, "- [ ] [A-1] iş\n")
    _branch_with_commit(repo, f"exec/{_OLD}/A-1", "a.txt", "ilk\n", "feat: ilk (A-1)")
    _commit(repo, "a.txt", "ikinci\n", "feat: yeniden yapıldı (A-1)")
    _set_backlog(repo, "- [ ] [B-2] başka\n")              # satır BACKLOG'dan kalktı

    await _tidy(repo)

    assert _exec_branches(repo) == []


async def test_open_item_branch_is_kept(tmp_path):
    repo = _make_repo(tmp_path, "- [ ] [A-1] açık\n- [!] [C-3] kilitli\n")
    _branch_with_commit(repo, f"exec/{_OLD}/A-1", "a.txt", "yarım\n", "wip (A-1)")
    _branch_with_commit(repo, f"exec/{_OLD}/C-3", "c.txt", "yarım\n", "wip (C-3)")
    _commit(repo, "x.txt", "x\n", "feat: A-1 ve C-3 anıldı ama madde açık (A-1, C-3)")

    report = await _tidy(repo)

    assert _exec_branches(repo) == [f"exec/{_OLD}/A-1", f"exec/{_OLD}/C-3"]
    assert {o.fate for o in report.branches.kept} == {BranchFate.KEEP_OPEN}
    assert report.retired == 0


async def test_marked_unmergeable_branch_is_kept(tmp_path):
    branch = f"exec/{_OLD}/A-1"
    repo = _make_repo(tmp_path, f"- [~] [A-1] iş ⚠️ birleştirilemedi: {branch}\n")
    _branch_with_commit(repo, branch, "a.txt", "iş\n", "feat (A-1)")

    report = await _tidy(repo)

    assert _exec_branches(repo) == [branch]
    assert report.branches.kept[0].fate is BranchFate.KEEP_MARKED


async def test_done_item_without_merge_evidence_is_kept(tmp_path):
    repo = _make_repo(tmp_path, "- [x] [A-1] elle kapatıldı\n")
    _branch_with_commit(repo, f"exec/{_OLD}/A-1", "a.txt", "iş\n", "feat (A-1)")
    _commit(repo, "q.txt", "q\n", "chore(executor): A-1 kuyruk dosyaları")   # defter commit'i kanıt değil

    report = await _tidy(repo)

    assert _exec_branches(repo) == [f"exec/{_OLD}/A-1"]
    assert report.branches.kept[0].fate is BranchFate.KEEP_NO_EVIDENCE


async def test_follow_up_item_merge_is_not_evidence_for_parent(tmp_path):
    repo = _make_repo(tmp_path, "- [x] [A-1] üst\n")
    _branch_with_commit(repo, f"exec/{_OLD}/A-1", "a.txt", "iş\n", "feat (A-1)")
    _commit(repo, "f.txt", "f\n", "feat: takip (A-1-FU1)")

    await _tidy(repo)

    assert _exec_branches(repo) == [f"exec/{_OLD}/A-1"]


async def test_live_run_branches_and_trees_are_untouched(tmp_path):
    repo = _make_repo(tmp_path, "- [x] [A-1] bitti\n")
    _git(repo, "branch", f"exec/{_LIVE}/A-1")                 # cherry boş — ama süren koşunun
    tree = _add_tree(repo, _LIVE)

    report = await _tidy(repo, live={_LIVE})

    assert _exec_branches(repo) == [f"exec/{_LIVE}/A-1"]
    assert tree.exists() and report.removed_trees == 0


async def test_non_exec_branches_are_never_touched(tmp_path):
    repo = _make_repo(tmp_path, "- [x] [A-1] bitti\n")
    for name in ("feature/A-1", "execx/aaaaaaaa/A-1", "A-1", f"exec/{_OLD}/_merge/A-1"):
        _git(repo, "branch", name)

    await _tidy(repo)

    assert set(_all_branches(repo)) == {"develop", "feature/A-1", "execx/aaaaaaaa/A-1", "A-1", f"exec/{_OLD}/_merge/A-1"}


async def test_branch_checked_out_in_kept_tree_is_skipped(tmp_path):
    repo = _make_repo(tmp_path, "- [x] [A-1] bitti\n")
    tree = _add_tree(repo, _OLD, branch=f"exec/{_OLD}/A-1")
    _write(tree / "yarım.txt", "commit'lenmemiş\n")

    report = await _tidy(repo)

    assert tree.exists() and report.kept_trees and report.branches.failed == []
    assert _exec_branches(repo) == [f"exec/{_OLD}/A-1"]


# ── Uzak dal ─────────────────────────────────────────────────────────────────

async def test_pushed_branch_is_deleted_from_remote_too(tmp_path):
    repo = _make_repo(tmp_path, "- [x] [A-1] bitti\n- [x] [B-2] bitti\n")
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    _git(repo, "remote", "add", "gitea", str(remote))
    _git(repo, "push", "-q", "gitea", "develop")
    _git(repo, "branch", f"exec/{_OLD}/A-1")
    _git(repo, "branch", f"exec/{_OLD}/B-2")
    _git(repo, "push", "-q", "gitea", f"exec/{_OLD}/A-1")    # yalnız A-1 gönderilmiş

    report = await _tidy(repo)

    assert _exec_branches(repo) == []
    assert _git(remote, "for-each-ref", "--format=%(refname:short)", "refs/heads/").split() == ["develop"]
    remotes = {o.branch: o.remotes for o in report.branches.retired}
    assert remotes == {f"exec/{_OLD}/A-1": ("gitea",), f"exec/{_OLD}/B-2": ()}


async def test_remote_deletion_respects_forbidden_remote_and_push_lock(tmp_path):
    git = MagicMock()
    git.run = AsyncMock(return_value=MagicMock(ok=True))
    cleaner = RemoteBranchCleaner(git, MagicMock(check=lambda root: MagicMock(locked=False)))
    deleted, problems = await cleaner.delete(tmp_path, "exec/aaaaaaaa/A-1", ["github"])
    assert deleted == [] and problems and git.run.await_count == 0

    locked = RemoteBranchCleaner(git, MagicMock(check=lambda root: MagicMock(locked=True)))
    deleted, problems = await locked.delete(tmp_path, "exec/aaaaaaaa/A-1", ["gitea"])
    assert deleted == [] and "kilidi" in problems[0] and git.run.await_count == 0


# ── Çalışma ağaçları ─────────────────────────────────────────────────────────

async def test_orphan_clean_tree_removed_dirty_kept(tmp_path):
    repo = _make_repo(tmp_path, "")
    clean = _add_tree(repo, _OLD, "w1")
    dirty = _add_tree(repo, _OLD, "w2")
    _write(dirty / "app.txt", "commit'lenmemiş değişiklik\n")
    other = _add_tree(repo, "dddddddd", "w1")
    hook = _Hook()

    report = await _tidy(repo, hook=hook)

    assert not clean.exists() and not other.exists()
    assert not (_wt_dir(repo) / "dddddddd").exists()
    assert dirty.exists() and (dirty / "app.txt").read_text() == "commit'lenmemiş değişiklik\n"
    assert [k.path for k in report.kept_trees] == [dirty] and "app.txt" in report.kept_trees[0].reason
    assert ("teardown", "w1", 1) in hook.calls and all(c[1] != "w2" for c in hook.calls)
    listed = _git(repo, "worktree", "list", "--porcelain")
    assert str(clean) not in listed and str(dirty) in listed


async def test_untracked_file_counts_as_dirty(tmp_path):
    repo = _make_repo(tmp_path, "")
    tree = _add_tree(repo, _OLD)
    _write(tree / "yeni.txt", "izlenmeyen\n")

    report = await _tidy(repo)

    assert tree.exists() and len(report.kept_trees) == 1


async def test_force_cancelled_run_clean_trees_removed_by_full_tidy(tmp_path):
    repo = _make_repo(tmp_path, "")
    tree = _add_tree(repo, _OLD)
    (_wt_dir(repo) / _OLD / PRESERVE_MARKER).write_text("{}", encoding="utf-8")
    git, hook = GitClient(), _Hook()

    # Koşu başındaki kısa temizlik (cleanup_stale) işaretli dizini açmaz…
    await StaleWorktreeSweeper(git, hook).sweep(repo, _wt_dir(repo), live={_NEW}, respect_preserve=True)
    assert tree.exists()
    # …tam temizlik temiz ağacı siler, işaretle birlikte dizin de gider.
    report = await _tidy(repo)
    assert not tree.exists() and not (_wt_dir(repo) / _OLD).exists() and report.removed_trees == 1
    assert not (repo.parent / ".exec-worktrees").exists()


async def test_stray_non_worktree_slot_dir_is_removed(tmp_path):
    repo = _make_repo(tmp_path, "")
    stray = _wt_dir(repo) / _OLD / "w1"
    stray.mkdir(parents=True)

    await _tidy(repo)

    assert not (_wt_dir(repo) / _OLD).exists()


async def test_non_git_project_is_noop(tmp_path):
    report = await _hygiene().tidy(tmp_path, _PROJECT_ID)
    assert not report.worth_announcing


# ── Yardımcılar: dosyalar, süren koşu ────────────────────────────────────────

def test_backlog_files_order(tmp_path):
    for name in ("BACKLOG.md", "POSTPONED_BACKLOG.md", "OTHER.md"):
        _write(tmp_path / name, "")
    assert backlog_files(tmp_path, None) == [tmp_path / "BACKLOG.md", tmp_path / "POSTPONED_BACKLOG.md"]


def test_live_runs_from_progress(tmp_path):
    path = tmp_path / "p.json"
    assert live_runs(path) == frozenset()
    path.write_text(json.dumps({"status": "running", "run_id": f"{_LIVE}-xyz"}), encoding="utf-8")
    assert live_runs(path) == {_LIVE}
    path.write_text(json.dumps({"status": "running", "run_id": _LIVE, "post_run": "closing"}), encoding="utf-8")
    assert live_runs(path) == frozenset()     # koşu bitti, yalnız koşu sonrası adımı sürüyor
    path.write_text(json.dumps({"status": "cancelled", "run_id": _LIVE}), encoding="utf-8")
    assert live_runs(path) == frozenset()


# ── Zincir başı / sonu ───────────────────────────────────────────────────────

def _report(retired: int = 0, removed: int = 0) -> HygieneReport:
    from backend.features.backlog_executor._branch_retire import BranchOutcome

    report = HygieneReport()
    report.branches.retired = [BranchOutcome(f"exec/{_OLD}/A-{i}", f"A-{i}", "0" * 40, BranchFate.RETIRE_MERGED)
                               for i in range(retired)]
    report.trees.removed = [Path(f"/x/{_OLD}/w{i}") for i in range(removed)]
    return report


async def test_chain_hygiene_runs_at_start_and_end_and_reports_once(tmp_path, monkeypatch):
    from backend.features.backlog_executor import _hygiene_report

    reports = [_report(retired=1, removed=2), _report(retired=2)]
    hygiene = MagicMock()
    hygiene.tidy = AsyncMock(side_effect=reports)
    sent = AsyncMock()
    monkeypatch.setattr(_hygiene_report.HygieneMessenger, "report", sent)
    chain = ChainHygiene(project_id=_PROJECT_ID, project_root=str(tmp_path), project_name="Demo",
                         backlog_file=None, progress_path=tmp_path / "p.json", enabled=True,
                         hygiene_factory=lambda: hygiene)

    await chain.before()
    result: dict = {}
    await chain.after(result)

    assert hygiene.tidy.await_count == 2
    assert len(result["hygiene"]["branches"]["retired"]) == 3 and len(result["hygiene"]["trees"]["removed"]) == 2
    sent.assert_awaited_once()
    combined = sent.await_args.args[0]
    assert combined.retired == 3


async def test_chain_hygiene_disabled_on_dry_run(tmp_path):
    factory = MagicMock()
    chain = ChainHygiene(project_id=_PROJECT_ID, project_root=str(tmp_path), project_name="Demo",
                         backlog_file=None, progress_path=tmp_path / "p.json", enabled=False,
                         hygiene_factory=factory)
    await chain.before()
    result: dict = {}
    await chain.after(result)
    factory.assert_not_called()
    assert "hygiene" not in result


async def test_chain_hygiene_failure_never_breaks_the_run(tmp_path):
    hygiene = MagicMock()
    hygiene.tidy = AsyncMock(side_effect=RuntimeError("git bozuk"))
    chain = ChainHygiene(project_id=_PROJECT_ID, project_root=str(tmp_path), project_name="Demo",
                         backlog_file=None, progress_path=tmp_path / "p.json", enabled=True,
                         hygiene_factory=lambda: hygiene)
    await chain.before()
    result: dict = {}
    await chain.after(result)
    assert "hygiene" not in result


def test_summary_line_counts():
    from backend.features.backlog_executor._hygiene_report import hygiene_lines
    from backend.i18n import t

    lines = hygiene_lines(t, "tr", _report(retired=2, removed=1), "Demo")
    assert lines == ["🧹 Demo: 2 eski dal temizlendi · 1 yetim ağaç silindi"]
    assert hygiene_lines(t, "tr", HygieneReport(), "Demo") == []


# ── Zorla iptal ──────────────────────────────────────────────────────────────

def _canceller(tmp_path, tidy):
    from backend.features.backlog_executor._force_cancel import ForceCanceller

    git = MagicMock()
    git.run = AsyncMock(return_value=MagicMock(ok=True))
    return ForceCanceller(
        bridge_cancel=AsyncMock(return_value="no_active_session"),
        read_progress=lambda pid: {"run_id": f"{_OLD}ff", "status": "running", "backlog_file": "BACKLOG.md"},
        write_progress=lambda pid, data: None,
        project_root=AsyncMock(return_value=tmp_path),
        mark_runs_cancelled=AsyncMock(return_value=0),
        reset_stranded=lambda path: 0,
        git=git,
        tidy=tidy,
    )


async def test_force_cancel_tidies_after_cleanup(tmp_path):
    tidy = AsyncMock(return_value={"trees": {"removed": ["w1"], "kept": []}, "branches": {"retired": []}})
    report = await _canceller(tmp_path, tidy).cancel("stale-p")
    tidy.assert_awaited_once()
    assert tidy.await_args.args[0] == "stale-p" and report.hygiene["trees"]["removed"] == ["w1"]


async def test_force_cancel_skips_tidy_while_a_task_is_still_alive(tmp_path, monkeypatch):
    from backend.features.backlog_executor import _force_cancel
    from backend.guards.runtime_state import register_backlog_task, unregister_backlog_task

    monkeypatch.setattr(_force_cancel, "TASK_WAIT_S", 0.01)

    release = asyncio.Event()

    async def stubborn():
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    task = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    register_backlog_task("stale-p2", task)
    tidy = AsyncMock()
    try:
        report = await _canceller(tmp_path, tidy).cancel("stale-p2")
    finally:
        unregister_backlog_task("stale-p2", task)
        release.set()
        await task
    tidy.assert_not_awaited()
    assert report.hygiene is None


async def test_force_cancel_tidy_failure_becomes_a_problem(tmp_path):
    tidy = AsyncMock(side_effect=RuntimeError("bum"))
    report = await _canceller(tmp_path, tidy).cancel("stale-p3")
    assert any("temizlik" in p for p in report.problems)


@pytest.fixture(autouse=True)
def _clean_flags():
    from backend.guards.runtime_state import clear_backlog_cancel

    yield
    for pid in ("stale-p", "stale-p2", "stale-p3"):
        clear_backlog_cancel(pid)
