"""EXEC-QUEUE-COMMIT-FAIL-1 — kuyruk commit'i düşünce ana klon kirli kalıp sonraki birleştirmeleri düşürmesin.

2026-11-28 olayı (koşu 3f4edfe8): bir maddenin dalı temiz birleşti, kuyruğu uygulandı, ama kuyruk
commit'ini projenin pre-commit kancası reddetti. Ana klonda sahnelenmiş değişiklik kaldı; git, index'i
HEAD'den farklı bir depoda birleştirmeyi başlatmadığı için ardından gelen 12 dalın hepsi "Your local
changes … would be overwritten by merge" ile `⚠️ birleştirilemedi` oldu.

Gerçek geçici git deposu + gerçek bir `.git/hooks/pre-commit` + sahte Bridge.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from tests import test_backlog_executor_worktree as worktree_tests
from tests.test_backlog_executor_worktree import (
    FakeBridge,
    _assert_no_worktrees,
    _backlog,
    _commit_all,
    _exec_branches,
    _git,
    _make_repo,
    _ok,
    _run,
    _write,
)
from tests.test_backlog_merge_worker import _item_id, _is_merge, _until_done

env = worktree_tests.env
_reset_runtime_state = worktree_tests._reset_runtime_state

_HOOK_MESSAGE = "checklist/A-1.json: şema doğrulaması başarısız"


def _install_pre_commit(repo: Path, body: str) -> None:
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    os.chmod(hook, 0o755)


def _reject_queue_of(repo: Path, item_id: str) -> None:
    """Yalnız `<item_id>` kuyruğunu silen commit'i (= kuyruk commit'i) reddeden kanca."""
    _install_pre_commit(repo, (
        f"if git diff --cached --name-only --diff-filter=D | grep -q '^.executor/queue/{item_id}/'; then\n"
        f'  echo "{_HOOK_MESSAGE}" >&2\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n"
    ))


def _reject_backlog_commits(repo: Path) -> None:
    """BACKLOG.md'yi içeren her commit'i reddeden kanca (ajan commit'leri BACKLOG'a dokunmaz)."""
    _install_pre_commit(repo, (
        "if git diff --cached --name-only | grep -qx 'BACKLOG.md'; then\n"
        '  echo "BACKLOG.md: biçim denetimi reddetti" >&2\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n"
    ))


def _staged(repo: Path) -> str:
    return _git(repo, "diff", "--cached", "--name-only")


def _line(repo: Path, item_id: str) -> str:
    return next(ln for ln in _backlog(repo).splitlines() if f"[{item_id}]" in ln)


def _sent_texts(messenger) -> list[str]:
    return [c.args[1] for c in messenger.send_text.call_args_list]


class FirstThenOthers:
    """A-1 önce birleşir (kuyruğuyla); öteki maddeler A-1 `[x]` olunca kendi dosyalarını yazar."""

    def __init__(self, repo: Path, *, queue: bool = True) -> None:
        self._repo = repo
        self._queue = queue

    async def __call__(self, body: dict) -> str:
        if _is_merge(body):
            return "Birleştirme ajanı çağrılmamalıydı.\nSTATUS: failed"
        item_id = _item_id(body)
        wt = Path(body["project_path"])
        if item_id != "A-1":
            await _until_done(self._repo, "A-1")
        _write(wt / f"{item_id}.txt", f"{item_id}\n")
        if item_id == "A-1" and self._queue:
            _write(wt / ".executor/queue/A-1/comments.md", "- [A-1] kuyruk notu\n")
            _write(wt / ".executor/queue/A-1/backlog.md", "- [ ] [FOLLOW-1] takip işi\n")
        _commit_all(wt, f"feat: {item_id}")
        return _ok(item_id)


class TestQueueCommitRejected:

    async def test_rejected_queue_commit_rolls_back_and_others_merge(self, env, _no_real_messenger_sends):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n- [ ] [C-3] üçüncü\n")
        _reject_queue_of(repo, "A-1")
        bridge = FakeBridge(FirstThenOthers(repo))

        result = await _run(env, repo, bridge, parallel=2)

        # Yalnız A-1 etkilendi: kodu birleşti, kuyruğu geri alındı; B-2 ve C-3 birleşti.
        assert (result["completed"], result["failed"]) == (3, 0)
        assert result["unmerged_branches"] == []
        assert bridge.merge_calls() == []
        for item_id in ("A-1", "B-2", "C-3"):
            assert (repo / f"{item_id}.txt").read_text() == f"{item_id}\n"
            assert f"- [x] [{item_id}]" in _backlog(repo)
        assert "birleştirilemedi" not in _backlog(repo)
        # Kuyruk girdileri `.executor/queue/A-1/` olarak geri geldi (ne uygulandı ne silindi).
        assert _git(repo, "ls-files", ".executor/queue/A-1").split() == [
            ".executor/queue/A-1/backlog.md", ".executor/queue/A-1/comments.md",
        ]
        assert (repo / ".executor/queue/A-1/comments.md").read_text() == "- [A-1] kuyruk notu\n"
        assert "kuyruk notu" not in (repo / "EXECUTORS_COMMENTS.md").read_text()
        assert "FOLLOW-1" not in _backlog(repo)
        # Kancanın çıktısı maddenin satırına ve Telegram bildirimine girdi.
        assert _HOOK_MESSAGE in _line(repo, "A-1")
        assert any(_HOOK_MESSAGE in text and "A-1" in text for text in _sent_texts(_no_real_messenger_sends))
        assert _exec_branches(repo) == []
        _assert_no_worktrees(env, repo)
        assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""

    async def test_every_queue_commit_rejected_stops_run_with_reason(self, env, _no_real_messenger_sends):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n- [ ] [C-3] üçüncü\n")
        _reject_backlog_commits(repo)

        async def serial(body: dict) -> str:
            item_id = _item_id(body)
            wt = Path(body["project_path"])
            if item_id == "C-3":
                await _until_done(repo, "B-2")
            elif item_id == "B-2":
                await _until_done(repo, "A-1")
            _write(wt / f"{item_id}.txt", f"{item_id}\n")
            _commit_all(wt, f"feat: {item_id}")
            return _ok(item_id)

        bridge = FakeBridge(serial)
        result = await _run(env, repo, bridge, parallel=2)

        # İki kuyruk commit'i art arda reddedildi → koşu nedenini söyleyerek durdu.
        assert result["fault"], result
        assert "kuyruk commit" in result["fault"]
        assert "birleştirilemedi" not in _backlog(repo)
        # Hiçbir değişiklik sahnede kalmadı — git birleştirmeyi engellemez.
        assert _staged(repo) == ""
        progress = json.loads(env.progress_file.read_text())
        assert progress["status"] == "failed"
        assert progress["merge_failed"] == []
        closing = _no_real_messenger_sends.send_text.call_args_list[-1].args[1]
        assert "kuyruk commit" in closing


class TestDirtyCheckoutGate:

    async def test_dirty_main_checkout_keeps_branch_pending_and_stops_run(self, env, _no_real_messenger_sends):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")

        async def dirtying_agent(body: dict) -> str:
            if _is_merge(body):
                return "Birleştirme ajanı çağrılmamalıydı.\nSTATUS: failed"
            wt = Path(body["project_path"])
            _write(wt / "A-1.txt", "A\n")
            _commit_all(wt, "feat: A-1")
            # Ana klona yabancı bir sahnelenmiş değişiklik (ör. elle yarım bırakılmış iş).
            _write(repo / "app.txt", "kullanıcının yarım işi\n")
            _git(repo, "add", "app.txt")
            return _ok("A-1")

        bridge = FakeBridge(dirtying_agent)
        result = await _run(env, repo, bridge, parallel=2)

        # Kirli klonda birleştirme denenmedi; dal "birleştirme bekliyor" kaldı, "birleştirilemedi" sayılmadı.
        assert bridge.merge_calls() == []
        assert result["unmerged_branches"] == []
        assert result["completed"] == 0
        line = _line(repo, "A-1")
        assert "⏸ birleştirme bekliyor: exec/" in line and "birleştirilemedi" not in line
        branch = line.rsplit(" ", 1)[1]
        assert _exec_branches(repo) == [branch]
        assert not (repo / "A-1.txt").exists()
        assert result["fault"] and "app.txt" in result["fault"]
        # Yabancı değişiklik ne süpürüldü ne commit'lendi.
        assert _staged(repo) == "app.txt\n"
        assert "kullanıcının yarım işi" not in _git(repo, "show", "HEAD:app.txt")
        progress = json.loads(env.progress_file.read_text())
        assert progress["merge_failed"] == [] and progress["pending_merge"] == ["A-1"]
        _assert_no_worktrees(env, repo)


# ─────────────────────────────────────────────────────────────────────────────
# Birimler
# ─────────────────────────────────────────────────────────────────────────────

def _plain_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "develop")
    _git(repo, "config", "user.email", "exec@test")
    _git(repo, "config", "user.name", "exec-test")
    _write(repo / "BACKLOG.md", "## 🟠 Yüksek\n- [~] [A-1] bir\n")
    _write(repo / "EXECUTORS_COMMENTS.md", "# notlar\n")
    _write(repo / "app.txt", "x\n")
    _commit_all(repo, "init")
    return repo


class TestUnits:

    def test_undo_removes_only_queue_additions(self, tmp_path):
        from backend.features.backlog_executor._queue import append_comments, insert_backlog_items
        from backend.features.backlog_executor._queue_rollback import QueueUndo

        comments = tmp_path / "EXECUTORS_COMMENTS.md"
        backlog = tmp_path / "BACKLOG.md"
        comments.write_text("# notlar\n- [X-1] eski\n", encoding="utf-8")
        backlog.write_text("## 🟠 Yüksek\n- [~] [A-1] bir\n- [ ] [B-2] iki\n", encoding="utf-8")
        append_comments(comments, "- [A-1] kuyruk notu\n")
        insert_backlog_items(backlog, ["- [ ] [FOLLOW-1] takip", "- [ ] [B-2] tekrar"])
        # Adım sürerken başka bir işçi de yazdı — o değişiklik korunmalı.
        append_comments(comments, "- [B-2] başka işçinin notu\n")
        backlog.write_text(backlog.read_text().replace("- [ ] [B-2]", "- [~] [B-2]"), encoding="utf-8")

        QueueUndo(comments, backlog, "- [A-1] kuyruk notu\n", {"FOLLOW-1"}).revert()

        assert comments.read_text() == "# notlar\n- [X-1] eski\n- [B-2] başka işçinin notu\n"
        assert backlog.read_text() == "## 🟠 Yüksek\n- [~] [A-1] bir\n- [~] [B-2] iki\n"

    def test_annotate_done_line_checkbox_and_missing_table_row(self, tmp_path):
        from backend.features.backlog_executor.parser import BacklogParser

        parser = BacklogParser()
        cb = tmp_path / "BACKLOG.md"
        cb.write_text("## 🟠 Yüksek\n- [x] [A-1] bir\n", encoding="utf-8")
        assert parser.annotate(cb, "A-1", "⚠️ not")
        assert cb.read_text() == "## 🟠 Yüksek\n- [x] [A-1] bir ⚠️ not\n"
        table = tmp_path / "T.md"
        table.write_text("| ID | Başlık |\n|---|---|\n| B-2 | iki |\n", encoding="utf-8")
        assert parser.annotate(table, "B-2", "a|b")
        assert "| B-2 | iki | a/b" in table.read_text()
        assert not parser.annotate(table, "Z-9", "yok")

    async def test_bookkeeping_commit_unstages_on_rejection_and_skips_foreign(self, tmp_path):
        from backend.features.backlog_executor._git import GitClient
        from backend.features.backlog_executor._queue import CheckoutCommitter

        repo = _plain_repo(tmp_path)
        committer = CheckoutCommitter(GitClient(), repo, repo / "BACKLOG.md")
        _write(repo / "BACKLOG.md", "## 🟠 Yüksek\n- [x] [A-1] bir\n")
        _reject_backlog_commits(repo)
        assert await committer.commit_bookkeeping("chore: işaretler") is False
        assert _staged(repo) == ""                       # sahnede bir şey kalmadı
        assert "- [x] [A-1]" in _backlog(repo)            # içerik korunur, sonra commit'lenir

        (repo / ".git" / "hooks" / "pre-commit").unlink()
        _write(repo / "app.txt", "kullanıcının işi\n")
        _git(repo, "add", "app.txt")
        assert await committer.commit_bookkeeping("chore: işaretler") is False
        assert _git(repo, "show", "HEAD:app.txt") == "x\n"   # yabancı değişiklik süpürülmedi

    async def test_gate_allows_own_bookkeeping_dirt_only(self, tmp_path):
        from backend.features.backlog_executor._checkout_gate import CleanCheckoutGate
        from backend.features.backlog_executor._failures import RunAbort
        from backend.features.backlog_executor._git import GitClient
        from backend.features.backlog_executor._queue import CheckoutCommitter

        repo = _plain_repo(tmp_path)
        abort = RunAbort()
        gate = CleanCheckoutGate(GitClient(), repo, CheckoutCommitter(GitClient(), repo, repo / "BACKLOG.md"), abort)
        _write(repo / "BACKLOG.md", "## 🟠 Yüksek\n- [~] [A-1] bir ⏸ birleştirme bekliyor: exec/x/A-1\n")
        assert await gate.blocking_reason() == ""
        assert not abort.triggered

        _git(repo, "add", "BACKLOG.md")                  # defter dosyası bile sahnedeyse git birleştirmez
        assert "sahnelenmiş" in await gate.blocking_reason()
        assert abort.triggered and "BACKLOG.md" in abort.reason
