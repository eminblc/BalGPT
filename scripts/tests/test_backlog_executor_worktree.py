"""EXEC-WT-1 — Backlog executor worktree modu testleri.

Gerçek geçici git deposu (taban dal `develop`) kullanılır; Bridge HTTP çağrısı
sahte bir "ajan"la değiştirilir: ajan, kendisine `project_path` olarak verilen
worktree'de dosya yazar ve commit atar. Böylece dal kesme, temiz birleştirme,
çakışma, birleştirme ajanı, kuyruk uygulaması ve söküm uçtan uca sınanır.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_RUNNER = "backend.features.backlog_executor.runner"
_PROJECT_ID = "proj"


# ─────────────────────────────────────────────────────────────────────────────
# Yardımcılar
# ─────────────────────────────────────────────────────────────────────────────

def _git(path: Path | str, *args: str, check: bool = True) -> str:
    res = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=False,
    )
    if check and res.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {res.stderr}")
    return res.stdout


def _commit_all(path: Path, message: str) -> None:
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", message)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


_BASE_BACKLOG = (
    "# Proje — BACKLOG\n\n"
    "## 🟠 Yüksek\n"
    "{items}"
    "\n## 🟡 Kullanıcı Eylemi Gereken\n\n"
    "- [ ] [USER-1] owner'in işi\n"
    "\n## ✅ Tamamlandı\n"
)


def _make_repo(projects_dir: Path, items: str, extra_files: dict[str, str] | None = None) -> Path:
    repo = projects_dir / _PROJECT_ID
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "develop")
    _git(repo, "config", "user.email", "exec@test")
    _git(repo, "config", "user.name", "exec-test")
    _git(repo, "config", "commit.gpgsign", "false")
    _write(repo / "BACKLOG.md", _BASE_BACKLOG.format(items=items))
    _write(repo / "app.txt", "satır-1\nortak satır\nsatır-3\n")
    _write(repo / "EXECUTORS_COMMENTS.md", "# Executor notları\n")
    for rel, content in (extra_files or {}).items():
        _write(repo / rel, content)
        if rel.endswith("worktree-hook"):
            os.chmod(repo / rel, 0o755)
    _commit_all(repo, "init")
    return repo


def _hook_script(log: Path, fail_phase: str = "", fail_item: str = "") -> str:
    """Çağrıları log'a yazan kanca; istenen fazda (ve maddede) rc=1 döner."""
    return (
        "#!/bin/sh\n"
        f'echo "$1 $3 ${{4:-}} $EXECUTOR_SLOT $EXECUTOR_PARALLEL" >> "{log}"\n'
        f'if [ "$1" = "{fail_phase}" ] && {{ [ -z "{fail_item}" ] || [ "${{4:-}}" = "{fail_item}" ]; }}; then\n'
        '  echo "kanca bilerek başarısız" >&2\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n"
    )


class FakeBridge:
    """`httpx.AsyncClient` yerine geçen sahte Bridge; handler ajan gibi davranır."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def client(self, *_args, **_kwargs):
        bridge = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def post(self, url, json=None, headers=None):
                bridge.calls.append(json)
                answer = await bridge.handler(json)
                resp = MagicMock()
                resp.status_code = 200
                resp.json.return_value = {"answer": answer, "session_id": json["session_id"]}
                return resp

        return _Client()

    def item_calls(self) -> list[str]:
        return [
            c["session_id"].removeprefix("executor_")
            for c in self.calls if not c["session_id"].startswith("executor_merge_")
        ]

    def merge_calls(self) -> list[dict]:
        return [c for c in self.calls if c["session_id"].startswith("executor_merge_")]


def _ok(item_id: str) -> str:
    return f"{item_id} tamamlandı: ilgili dosyalar güncellendi ve commit atıldı.\nSTATUS: ok"


def edit_agent(edits: dict[str, dict[str, str]], barrier: "asyncio.Barrier | None" = None,
               queue: dict[str, dict[str, str]] | None = None):
    """Madde başına {dosya: içerik} yazıp commit'leyen ajan."""

    async def handle(body: dict) -> str:
        item_id = body["session_id"].removeprefix("executor_")
        wt = Path(body["project_path"])
        if barrier is not None:
            await barrier.wait()
        for rel, content in edits.get(item_id, {}).items():
            _write(wt / rel, content)
        for rel, content in (queue or {}).get(item_id, {}).items():
            _write(wt / ".executor" / "queue" / item_id / rel, content)
        if edits.get(item_id) or (queue or {}).get(item_id):
            _commit_all(wt, f"feat: {item_id}")
        await asyncio.sleep(0)
        return _ok(item_id)

    return handle


@pytest.fixture(autouse=True)
def _reset_runtime_state():
    from backend.features.backlog_executor.runner import _RUN_LOCKS
    from backend.guards import runtime_state

    runtime_state._backlog_cancel_requested.clear()
    runtime_state._active_backlog_runs.clear()
    _RUN_LOCKS.clear()
    yield
    runtime_state._backlog_cancel_requested.clear()
    runtime_state._active_backlog_runs.clear()
    _RUN_LOCKS.clear()


@pytest.fixture
def env(tmp_path):
    """Proje dizini + ayarlar + sahte lifecycle + progress dosyası."""
    projects = Path(os.path.realpath(tmp_path)) / "projects"
    projects.mkdir()
    settings = SimpleNamespace(
        claude_bridge_url="http://bridge.test",
        api_key=MagicMock(get_secret_value=MagicMock(return_value="k")),
        projects_dir=str(projects),
        backlog_worktree_enabled=True,
    )
    lifecycle = MagicMock()
    lifecycle.start_run = AsyncMock(return_value="agent-run-1")
    lifecycle.mark_running = AsyncMock()
    lifecycle.mark_completed = AsyncMock()
    lifecycle.mark_failed = AsyncMock()
    lifecycle.mark_cancelled = AsyncMock()  # EXEC-RUN-CANCELLED-1
    progress_file = tmp_path / "progress.json"
    return SimpleNamespace(
        projects=projects, settings=settings, lifecycle=lifecycle, progress_file=progress_file,
    )


async def _run(env, repo: Path, bridge: FakeBridge, **kw):
    from backend.features.backlog_executor.runner import BacklogExecutorAgent

    project = {"path": str(repo), "id": _PROJECT_ID, "name": _PROJECT_ID}
    with patch(f"{_RUNNER}.project_get", new=AsyncMock(return_value=project)), \
         patch(f"{_RUNNER}.AgentLifecycleManager", return_value=env.lifecycle), \
         patch(f"{_RUNNER}.get_settings", return_value=env.settings), \
         patch(f"{_RUNNER}._progress_file_path", return_value=env.progress_file), \
         patch(f"{_RUNNER}.httpx.AsyncClient", side_effect=bridge.client):
        return await BacklogExecutorAgent().run(_PROJECT_ID, **kw)


def _exec_branches(repo: Path) -> list[str]:
    out = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/exec/")
    return [b for b in out.splitlines() if b]


def _worktree_root(env) -> Path:
    return env.projects / ".exec-worktrees"


def _assert_no_worktrees(env, repo: Path) -> None:
    assert not _worktree_root(env).exists(), list(_worktree_root(env).rglob("*"))[:5]
    listed = _git(repo, "worktree", "list", "--porcelain")
    assert ".exec-worktrees" not in listed


def _assert_clean(repo: Path) -> None:
    assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""


def _backlog(repo: Path) -> str:
    return (repo / "BACKLOG.md").read_text(encoding="utf-8")


# ─────────────────────────────────────────────────────────────────────────────
# Mod kararı
# ─────────────────────────────────────────────────────────────────────────────

class TestModeSelection:

    async def test_parallel_one_keeps_old_path(self, env):
        """Paralel = 1: worktree açılmaz, ajan ana checkout'ta çalışır (eski yol)."""
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}}))

        result = await _run(env, repo, bridge, parallel=1)

        assert result["completed"] == 1
        assert "worktree_mode" not in result
        assert bridge.calls[0]["project_path"] == str(repo)
        assert "worktree'sinde" not in bridge.calls[0]["message"]
        assert not _worktree_root(env).exists()
        assert _exec_branches(repo) == []

    async def test_non_git_project_falls_back(self, env):
        repo = env.projects / _PROJECT_ID
        repo.mkdir()
        _write(repo / "BACKLOG.md", "- [ ] [A-1] birinci\n")

        async def handle(body):
            return _ok("A-1")

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert result["completed"] == 1
        progress = json.loads(env.progress_file.read_text())
        assert progress["worktree_mode"] is False
        assert "git" in progress["worktree_note"]

    async def test_worktree_outside_bridge_roots_falls_back(self, env):
        """Yalnız proje kökü izinli, worktree kökü (`../.exec-worktrees`) değil → eski yol;
        EXEC-BRIDGE-ROOTS-1: eski yolda da `project_path` (ana klon) AÇIKÇA gider."""
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")
        env.settings.projects_dir = str(repo)

        async def handle(body):
            assert body["project_path"] == os.path.realpath(repo)   # aktif proje yedeği yok
            return _ok("A-1")

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert result["completed"] == 1
        assert not _worktree_root(env).exists()
        assert "PROJECTS_DIR" in json.loads(env.progress_file.read_text())["worktree_note"]

    async def test_disabled_setting_falls_back(self, env):
        env.settings.backlog_worktree_enabled = False
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}}))

        await _run(env, repo, bridge, parallel=2)

        assert not _worktree_root(env).exists()
        assert bridge.calls[0]["project_path"] == str(repo)

    async def test_dirty_checkout_refuses(self, env, _no_real_messenger_sends):
        from backend.features.backlog_executor._worktrees import WorktreeModeError

        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")
        _write(repo / "app.txt", "kirli\n")
        before = _backlog(repo)
        bridge = FakeBridge(edit_agent({}))

        with pytest.raises(WorktreeModeError, match="temiz değil"):
            await _run(env, repo, bridge, parallel=2)

        assert bridge.calls == []
        assert _backlog(repo) == before
        env.lifecycle.mark_failed.assert_awaited_once()
        sent = _no_real_messenger_sends.send_text.call_args[0][1]
        assert "app.txt" in sent
        progress = json.loads(env.progress_file.read_text())
        assert progress["status"] == "failed" and "temiz değil" in progress["error"]

    async def test_untracked_files_do_not_block(self, env):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")
        _write(repo / "scratch.log", "izlenmiyor\n")
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}}))

        result = await _run(env, repo, bridge, parallel=2)

        assert result["completed"] == 1 and result["worktree_mode"] is True


# ─────────────────────────────────────────────────────────────────────────────
# Birleştirme
# ─────────────────────────────────────────────────────────────────────────────

class TestMerging:

    async def test_two_items_merge_cleanly(self, env, _no_real_messenger_sends):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n")
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}, "B-2": {"b.txt": "B\n"}}))

        result = await _run(env, repo, bridge, parallel=2)

        assert (result["completed"], result["failed"], result["skipped"]) == (2, 0, 0)
        assert result["unmerged_branches"] == []
        assert sorted(bridge.item_calls()) == ["A-1", "B-2"]
        assert bridge.merge_calls() == []
        for call in bridge.calls:
            assert "/.exec-worktrees/proj/" in call["project_path"]
            assert "worktree'sinde" in call["message"]
        text = _backlog(repo)
        assert "- [x] [A-1]" in text and "- [x] [B-2]" in text
        assert (repo / "a.txt").read_text() == "A\n" and (repo / "b.txt").read_text() == "B\n"
        assert _exec_branches(repo) == []
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)
        assert _git(repo, "branch", "--show-current").strip() == "develop"
        summary = _no_real_messenger_sends.send_text.call_args[0][1]
        assert "Worktree modu" in summary

    async def test_conflict_resolved_by_merge_agent(self, env):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n")
        barrier = asyncio.Barrier(2)
        edits = {
            "A-1": {"app.txt": "satır-1\nA'nın satırı\nsatır-3\n"},
            "B-2": {"app.txt": "satır-1\nB'nin satırı\nsatır-3\n"},
        }
        item_agent = edit_agent(edits, barrier=barrier)

        async def handle(body):
            if not body["session_id"].startswith("executor_merge_"):
                return await item_agent(body)
            root = Path(body["project_path"])
            assert root.name == "merge" and root != repo     # EXEC-MERGE-WORKER-1: ana checkout'ta değil
            branch = re.search(r"`(exec/[0-9a-f]{8}/[A-Z0-9-]+)`", body["message"]).group(1)
            _git(root, "merge", "--no-ff", branch, check=False)
            _write(root / "app.txt", "satır-1\nA'nın satırı\nB'nin satırı\nsatır-3\n")
            _git(root, "add", "app.txt")
            _git(root, "commit", "-q", "--no-edit")
            return f"{branch} iki taraf korunarak birleştirildi.\nSTATUS: ok"

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert result["completed"] == 2
        assert result["unmerged_branches"] == []
        assert len(bridge.merge_calls()) == 1
        # Birleştirme ajanı item'larla aynı süreyi alır (BACKLOG_ITEM_TIMEOUT_SECONDS).
        assert bridge.merge_calls()[0]["timeout_ms"] == bridge.calls[0]["timeout_ms"] == 10800 * 1000
        text = _backlog(repo)
        assert "- [x] [A-1]" in text and "- [x] [B-2]" in text
        assert "birleştirme bekliyor" not in text
        assert "B'nin satırı" in (repo / "app.txt").read_text()
        assert _exec_branches(repo) == []
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)
        progress = json.loads(env.progress_file.read_text())
        assert sorted(progress["merged"]) == ["A-1", "B-2"]
        assert progress["pending_merge"] == [] and progress["merge_failed"] == []

    async def test_merge_agent_failure_keeps_branch(self, env, _no_real_messenger_sends):
        from backend.features.backlog_executor.parser import BacklogParser

        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n")
        barrier = asyncio.Barrier(2)
        edits = {
            "A-1": {"app.txt": "satır-1\nA\nsatır-3\n"},
            "B-2": {"app.txt": "satır-1\nB\nsatır-3\n"},
        }
        item_agent = edit_agent(edits, barrier=barrier)

        async def handle(body):
            if body["session_id"].startswith("executor_merge_"):
                return "Çakışma güvenle çözülemedi, dokunulmadı.\nSTATUS: failed"
            return await item_agent(body)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert result["completed"] == 1
        assert len(result["unmerged_branches"]) == 1
        branch = result["unmerged_branches"][0]
        loser = branch.rsplit("/", 1)[1]
        assert _exec_branches(repo) == [branch]           # dal korunur
        text = _backlog(repo)
        assert f"- [~] [{loser}]" in text
        assert f"⚠️ birleştirilemedi: {branch}" in text
        assert "başarısız)" not in text                   # deneme sayacına yazılmadı
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)
        progress = json.loads(env.progress_file.read_text())
        assert progress["merge_failed"] == [branch]
        assert branch in _no_real_messenger_sends.send_text.call_args[0][1]
        # Sonraki koşu: işaretli satır ne stranded sayılır ne de pending'e girer.
        parser = BacklogParser()
        assert parser.reset_stranded_items(repo / "BACKLOG.md") == 0
        assert loser not in {i["item_id"] for i in parser.get_pending_items(repo / "BACKLOG.md")}

    async def test_item_without_commits_is_done_and_branch_deleted(self, env):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n")
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}}))   # B-2 hiçbir şey yapmaz

        result = await _run(env, repo, bridge, parallel=2)

        assert result["completed"] == 2
        assert "- [x] [B-2]" in _backlog(repo)
        assert _exec_branches(repo) == []
        _assert_clean(repo)

    async def test_item_failure_counts_and_salvages_comments(self, env):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n")
        good = edit_agent({"A-1": {"a.txt": "A\n"}})

        async def handle(body):
            if body["session_id"] == "executor_B-2":
                wt = Path(body["project_path"])
                _write(wt / ".executor/queue/B-2/comments.md", "- [B-2] dosya yok, yapılamadı\n")
                return "Hedef dosya repoda yok; madde uygulanamadı.\nSTATUS: failed"
            return await good(body)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert (result["completed"], result["failed"]) == (1, 1)
        assert "(1/3 başarısız)" in _backlog(repo)
        comments = (repo / "EXECUTORS_COMMENTS.md").read_text()
        assert "- [B-2] dosya yok, yapılamadı" in comments
        assert _exec_branches(repo) == []
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)


# ─────────────────────────────────────────────────────────────────────────────
# Kuyruk
# ─────────────────────────────────────────────────────────────────────────────

class TestQueue:

    async def test_queue_applied_in_single_commit(self, env):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")
        bridge = FakeBridge(edit_agent(
            {"A-1": {"a.txt": "A\n"}},
            queue={"A-1": {
                "comments.md": "- [A-1] not: yan etki var\n",
                "backlog.md": "- [ ] [FOLLOW-1] takip işi\nbu satır madde değil\n",
            }},
        ))

        result = await _run(env, repo, bridge, parallel=2)

        assert result["completed"] == 1
        assert "- [A-1] not: yan etki var" in (repo / "EXECUTORS_COMMENTS.md").read_text()
        lines = _backlog(repo).splitlines()
        heading = lines.index("## 🟡 Kullanıcı Eylemi Gereken")
        assert lines[heading + 2] == "- [ ] [FOLLOW-1] takip işi"
        assert lines[heading + 3] == "- [ ] [USER-1] owner'in işi"
        assert "bu satır madde değil" not in _backlog(repo)
        assert _git(repo, "ls-files", ".executor/queue") == ""
        assert not (repo / ".executor" / "queue").exists()
        subjects = _git(repo, "log", "--format=%s").splitlines()
        assert "chore(executor): A-1 kuyruğu uygulandı" in subjects
        sha = _git(repo, "log", "--format=%H", "--grep=A-1 kuyruğu uygulandı").split()[0]
        changed = _git(repo, "show", "--name-status", "--format=", sha)
        assert "BACKLOG.md" in changed and "EXECUTORS_COMMENTS.md" in changed
        assert "D\t.executor/queue/A-1/comments.md" in changed
        _assert_clean(repo)

    async def test_queue_backlog_without_heading_appends(self, tmp_path):
        from backend.features.backlog_executor._queue import insert_backlog_items

        target = tmp_path / "BACKLOG.md"
        target.write_text("## 🟠 Yüksek\n- [ ] [A-1] x\n", encoding="utf-8")
        added, heading = insert_backlog_items(target, ["- [ ] [N-1] yeni", "- [ ] [A-1] tekrar"])
        assert (added, heading) == (1, False)
        assert target.read_text().endswith("- [ ] [N-1] yeni\n")

    async def test_queue_backlog_empty_section(self, tmp_path):
        from backend.features.backlog_executor._queue import insert_backlog_items

        target = tmp_path / "BACKLOG.md"
        target.write_text(
            "## 🟡 Kullanıcı Eylemi Gereken\n\n## ✅ Tamamlandı\n- [x] [D-1] eski\n",
            encoding="utf-8",
        )
        added, heading = insert_backlog_items(target, ["- [ ] [N-1] yeni"])
        assert (added, heading) == (1, True)
        assert target.read_text() == (
            "## 🟡 Kullanıcı Eylemi Gereken\n\n- [ ] [N-1] yeni\n\n## ✅ Tamamlandı\n- [x] [D-1] eski\n"
        )

    async def test_queue_backlog_sections_route_to_matching_heading(self, tmp_path):
        """EXEC-WT-QUEUE-SECTION-1: `## Orta` grubu Orta'ya, başlıksız Kullanıcı Eylemi'ne."""
        from backend.features.backlog_executor._queue import insert_backlog_items

        target = tmp_path / "BACKLOG.md"
        target.write_text(
            "## 🟠 Yüksek\n\n- [ ] [H-1] y\n\n## 🟡 Orta\n\n- [ ] [O-1] o\n\n"
            "## 🟡 Kullanıcı Eylemi Gereken\n\n- [ ] [U-1] u\n",
            encoding="utf-8",
        )
        added, placed = insert_backlog_items(target, [
            "- [ ] [UI-1] başlıksız",
            "## 🟡 Orta",
            "- [ ] [M-1] mekanik",
            "## 🟠 yüksek",
            "- [ ] [M-2] acil mekanik",
        ])
        assert (added, placed) == (3, True)
        text = target.read_text()
        assert text.index("[M-2]") < text.index("[H-1]") < text.index("## 🟡 Orta")
        assert text.index("## 🟡 Orta") < text.index("[M-1]") < text.index("[O-1]")
        assert text.index("Kullanıcı Eylemi") < text.index("[UI-1]") < text.index("[U-1]")

    async def test_queue_backlog_unknown_section_falls_back_to_user_action(self, tmp_path):
        from backend.features.backlog_executor._queue import insert_backlog_items

        target = tmp_path / "BACKLOG.md"
        target.write_text("## 🟡 Orta\n\n## 🟡 Kullanıcı Eylemi Gereken\n\n- [ ] [U-1] u\n", encoding="utf-8")
        added, placed = insert_backlog_items(target, ["## Olmayan Bölüm", "- [ ] [X-1] x"])
        assert (added, placed) == (1, True)
        text = target.read_text()
        assert text.index("Kullanıcı Eylemi") < text.index("[X-1]") < text.index("[U-1]")

    async def test_queue_backlog_empty_priority_section(self, tmp_path):
        from backend.features.backlog_executor._queue import insert_backlog_items

        target = tmp_path / "BACKLOG.md"
        target.write_text("## 🟢 Düşük\n\n## ⏸️ Ertelenmiş\n\n- [ ] [E-1] e\n", encoding="utf-8")
        added, placed = insert_backlog_items(target, ["## 🟢 Düşük", "- [ ] [L-1] l"])
        assert (added, placed) == (1, True)
        assert target.read_text().startswith("## 🟢 Düşük\n\n- [ ] [L-1] l\n\n## ⏸️ Ertelenmiş")


# ─────────────────────────────────────────────────────────────────────────────
# Sıralı maddeler (⛔)
# ─────────────────────────────────────────────────────────────────────────────

class TestDependencies:

    async def test_dependent_waits_for_predecessor(self, env):
        repo = _make_repo(
            env.projects,
            "- [ ] [B-2] ikinci ⛔ A-1 BİTMEDEN BAŞLAMA\n- [ ] [A-1] birinci\n",
        )
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}, "B-2": {"b.txt": "B\n"}}))

        result = await _run(env, repo, bridge, parallel=2)

        assert result["completed"] == 2
        assert bridge.item_calls() == ["A-1", "B-2"]

    async def test_dependent_skipped_when_predecessor_fails(self, env):
        repo = _make_repo(
            env.projects,
            "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci ⛔ A-1 ve C-3 BİTMEDEN BAŞLAMA\n",
        )

        async def handle(body):
            return "Görev uygulanamadı: bağımlılık eksik.\nSTATUS: failed"

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert bridge.item_calls() == ["A-1"]
        assert (result["failed"], result["skipped"]) == (1, 1)
        text = _backlog(repo)
        assert "- [ ] [B-2] ikinci ⛔ A-1 ve C-3 BİTMEDEN BAŞLAMA\n" in text   # dokunulmadı

    def test_required_predecessors_parsing(self):
        from backend.features.backlog_executor._work_queue import required_predecessors

        text = "- [ ] [X-9] iş ⛔ **A-1** ve B-2 BİTMEDEN BAŞLAMA · ⛔ C-3 BITMEDEN"
        assert required_predecessors(text, "X-9") == ["A-1", "B-2", "C-3"]
        assert required_predecessors("- [ ] [X-9] bağımsız", "X-9") == []

    # EXEC-DEP-PHRASE-1 — "⛔ Önce X birleşmeli" ve "⛔ X ve Y sonrası" biçimleri

    def test_required_predecessors_once_phrase(self):
        from backend.features.backlog_executor._work_queue import required_predecessors

        assert required_predecessors(
            "- [ ] [X-9] iş ⛔ Önce TEAM-CORE-001 birleşmeli. Ayrıntı…", "X-9",
        ) == ["TEAM-CORE-001"]
        assert required_predecessors(
            "- [ ] [X-9] ⛔ Önce A-1 + **B-2** + `C-3` birleşmeli (sohbet kısmı D-4)", "X-9",
        ) == ["A-1", "B-2", "C-3"]   # parantezdeki D-4 öncül değil
        assert required_predecessors("- [ ] [X-9] ⛔ önce A-1, B-2 bitmeli", "X-9") == ["A-1", "B-2"]
        assert required_predecessors("- [ ] [X-9] ⛔ Önce A-1 tamamlanmalı", "X-9") == ["A-1"]
        assert required_predecessors("- [ ] [X-9] ⛔ A-1 ve B-2 sonrası** — iş", "X-9") == ["A-1", "B-2"]

    def test_required_predecessors_ignores_free_text(self):
        from backend.features.backlog_executor._work_queue import required_predecessors

        # ⛔ ile fiil arasında kimlik listesi dışında söz varsa öncül sayılmaz.
        assert required_predecessors("- [ ] [X-9] ⛔ A-1 kararı bekleniyor; deploy sonrası bak", "X-9") == []
        assert required_predecessors("- [ ] [X-9] ⛔ A-1 kanal kararına bağlı", "X-9") == []
        assert required_predecessors("- [ ] [X-9] ⛔ A-1 ile birlikte", "X-9") == []
        assert required_predecessors("- [ ] [X-9] ⛔ Önce X-9 birleşmeli", "X-9") == []   # kendisi

    def test_order_by_predecessors_moves_predecessor_first(self):
        from backend.features.backlog_executor._work_queue import order_by_predecessors

        def item(item_id: str, text: str = "") -> dict:
            return {"item_id": item_id, "text": f"- [ ] [{item_id}] {text}", "line_no": 0}

        items = [
            item("B-2", "⛔ Önce A-1 birleşmeli"),
            item("Z-9"),
            item("C-3", "⛔ Önce B-2 + Q-7 birleşmeli"),   # Q-7 listede yok
            item("A-1"),
        ]
        assert [i["item_id"] for i in order_by_predecessors(items)] == ["A-1", "B-2", "Z-9", "C-3"]

        cycle = [item("A-1", "⛔ Önce B-2 birleşmeli"), item("B-2", "⛔ Önce A-1 birleşmeli")]
        assert sorted(i["item_id"] for i in order_by_predecessors(cycle)) == ["A-1", "B-2"]

    async def test_once_phrase_dependent_waits_for_predecessor(self, env):
        repo = _make_repo(
            env.projects,
            "- [ ] [B-2] ikinci ⛔ Önce A-1 birleşmeli.\n- [ ] [A-1] birinci\n",
        )
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}, "B-2": {"b.txt": "B\n"}}))

        result = await _run(env, repo, bridge, parallel=2)

        assert result["completed"] == 2
        assert bridge.item_calls() == ["A-1", "B-2"]

    async def test_once_phrase_dependent_skipped_not_counted_when_predecessor_fails(self, env):
        repo = _make_repo(
            env.projects,
            "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci ⛔ Önce A-1 birleşmeli.\n",
        )

        async def handle(body):
            return "Görev uygulanamadı: bağımlılık eksik.\nSTATUS: failed"

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert bridge.item_calls() == ["A-1"]
        assert (result["failed"], result["skipped"]) == (1, 1)
        assert "- [ ] [B-2] ikinci ⛔ Önce A-1 birleşmeli.\n" in _backlog(repo)   # sayaç yok

    async def test_sequential_runs_predecessor_first_and_skips_dependent_on_failure(self, env):
        repo = _make_repo(
            env.projects,
            "- [ ] [B-2] ikinci ⛔ Önce A-1 birleşmeli.\n- [ ] [A-1] birinci\n",
        )

        async def handle(body):
            return "Görev uygulanamadı: bağımlılık eksik.\nSTATUS: failed"

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=1)

        assert bridge.item_calls() == ["A-1"]          # öncül önce, bağımlı hiç denenmedi
        assert result["failed"] == 1
        assert "- [ ] [B-2] ikinci ⛔ Önce A-1 birleşmeli.\n" in _backlog(repo)


# ─────────────────────────────────────────────────────────────────────────────
# Kanca
# ─────────────────────────────────────────────────────────────────────────────

class TestHook:

    async def test_hook_phases_called(self, env, tmp_path):
        log = tmp_path / "hook.log"
        repo = _make_repo(
            env.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n",
            extra_files={".executor/worktree-hook": _hook_script(log)},
        )
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}, "B-2": {"b.txt": "B\n"}}))

        result = await _run(env, repo, bridge, parallel=2)

        assert result["completed"] == 2
        calls = log.read_text().splitlines()
        phases = [c.split()[0] for c in calls]
        assert phases.count("setup") == 2 and phases.count("teardown") == 2
        assert "refresh" in phases and "post-merge" in phases
        post = next(c for c in calls if c.startswith("post-merge"))
        assert "A-1" in post and post.endswith(" 2")          # EXECUTOR_PARALLEL
        _assert_no_worktrees(env, repo)

    async def test_setup_hook_failure_aborts_cleanly(self, env, tmp_path, _no_real_messenger_sends):
        from backend.features.backlog_executor._worktrees import WorktreeModeError

        log = tmp_path / "hook.log"
        repo = _make_repo(
            env.projects, "- [ ] [A-1] birinci\n",
            extra_files={".executor/worktree-hook": _hook_script(log, fail_phase="setup")},
        )
        before = _backlog(repo)
        bridge = FakeBridge(edit_agent({}))

        with pytest.raises(WorktreeModeError, match="setup kancası"):
            await _run(env, repo, bridge, parallel=2)

        assert bridge.calls == []
        assert _backlog(repo) == before
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)
        env.lifecycle.mark_failed.assert_awaited_once()
        assert "setup kancası" in _no_real_messenger_sends.send_text.call_args[0][1]

    async def test_refresh_failure_skips_item_without_counter(self, env, tmp_path):
        log = tmp_path / "hook.log"
        repo = _make_repo(
            env.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n",
            extra_files={".executor/worktree-hook": _hook_script(log, "refresh", "B-2")},
        )
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}, "B-2": {"b.txt": "B\n"}}))

        result = await _run(env, repo, bridge, parallel=2)

        assert bridge.item_calls() == ["A-1"]
        assert (result["completed"], result["failed"], result["skipped"]) == (1, 0, 1)
        text = _backlog(repo)
        assert "- [ ] [B-2] ikinci\n" in text and "başarısız)" not in text
        _assert_no_worktrees(env, repo)

    async def test_non_executable_hook_refuses(self, env):
        from backend.features.backlog_executor._worktrees import WorktreeModeError

        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")
        _write(repo / ".executor/worktree-hook", "#!/bin/sh\nexit 0\n")
        os.chmod(repo / ".executor/worktree-hook", 0o644)
        _commit_all(repo, "kanca")

        with pytest.raises(WorktreeModeError, match="çalıştırılabilir değil"):
            await _run(env, repo, FakeBridge(edit_agent({})), parallel=2)


# ─────────────────────────────────────────────────────────────────────────────
# Birikme yok (owner): her çıkış yolunda söküm
# ─────────────────────────────────────────────────────────────────────────────

class TestNoBuildup:

    async def test_exception_mid_run_leaves_no_worktrees(self, env):
        from backend.features.backlog_executor._merge_worker import MergeWorker
        from backend.features.backlog_executor._worktrees import WorktreeModeError

        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}}))

        with patch.object(MergeWorker, "drain", side_effect=RuntimeError("bum")):
            with pytest.raises(WorktreeModeError, match="beklenmedik hata"):
                await _run(env, repo, bridge, parallel=2)

        _assert_no_worktrees(env, repo)
        env.lifecycle.mark_failed.assert_awaited_once()

    async def test_exception_inside_item_reverts_without_counter(self, env):
        from backend.features.backlog_executor._merge import MergeCoordinator

        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}}))

        with patch.object(MergeCoordinator, "try_merge", side_effect=RuntimeError("git bozuk")):
            result = await _run(env, repo, bridge, parallel=2)

        assert result["skipped"] == 1
        text = _backlog(repo)
        assert "- [ ] [A-1] birinci\n" in text and "başarısız)" not in text
        assert _exec_branches(repo) == []
        _assert_no_worktrees(env, repo)

    async def test_stale_run_dir_removed_at_start(self, env, tmp_path):
        log = tmp_path / "hook.log"
        repo = _make_repo(
            env.projects, "- [ ] [A-1] birinci\n",
            extra_files={".executor/worktree-hook": _hook_script(log)},
        )
        stale = env.projects / ".exec-worktrees" / _PROJECT_ID / "deadbeef" / "w1"
        stale.parent.mkdir(parents=True)
        _git(repo, "worktree", "add", "-q", "--detach", str(stale), "develop")
        # Eski koşunun birleşmemiş dalı (EXEC-STALE-CLEANUP-1: commit'i tabanda olsaydı silinirdi).
        _git(repo, "switch", "-q", "-c", "exec/deadbeef/OLD-1")
        _write(repo / "old.txt", "birleşmemiş iş\n")
        _commit_all(repo, "wip: eski deneme")
        _git(repo, "switch", "-q", "develop")
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}}))

        await _run(env, repo, bridge, parallel=2)

        assert not stale.parent.exists()
        _assert_no_worktrees(env, repo)
        teardowns = [c for c in log.read_text().splitlines() if c.startswith("teardown")]
        assert any(c.split()[1] == "1" for c in teardowns)
        assert "exec/deadbeef/OLD-1" in _exec_branches(repo)    # birleşmemiş dala dokunulmaz

    async def test_cancel_stops_dispatch_and_cleans_up(self, env):
        from backend.guards.runtime_state import request_backlog_cancel

        repo = _make_repo(
            env.projects,
            "".join(f"- [ ] [T-{i}] iş {i}\n" for i in range(1, 5)),
        )
        barrier = asyncio.Barrier(2)
        edits = {f"T-{i}": {f"t{i}.txt": f"{i}\n"} for i in range(1, 5)}
        agent = edit_agent(edits, barrier=barrier)

        async def handle(body):
            request_backlog_cancel(_PROJECT_ID)
            return await agent(body)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert sorted(bridge.item_calls()) == ["T-1", "T-2"]
        assert (result["completed"], result["skipped"]) == (2, 2)
        text = _backlog(repo)
        assert "- [ ] [T-3]" in text and "- [ ] [T-4]" in text
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)


# ─────────────────────────────────────────────────────────────────────────────
# Hiçbir madde iki kez koşmaz (owner)
# ─────────────────────────────────────────────────────────────────────────────

class TestSlotSizing:

    async def test_slots_capped_by_items_and_setting(self, env, tmp_path):
        log = tmp_path / "hook.log"
        env.settings.backlog_worktree_max_slots = 2
        repo = _make_repo(
            env.projects, "".join(f"- [ ] [S-{i}] iş {i}\n" for i in range(1, 4)),
            extra_files={".executor/worktree-hook": _hook_script(log)},
        )
        bridge = FakeBridge(edit_agent({f"S-{i}": {f"s{i}.txt": "x\n"} for i in range(1, 4)}))

        result = await _run(env, repo, bridge, parallel=8)

        assert result["completed"] == 3
        assert len(json.loads(env.progress_file.read_text())["slots"]) == 2
        assert [c.split()[0] for c in log.read_text().splitlines()].count("setup") == 2

    async def test_single_item_opens_single_slot(self, env):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}}))

        await _run(env, repo, bridge, parallel=4)

        assert len(json.loads(env.progress_file.read_text())["slots"]) == 1


class TestNoDoubleDispatch:

    async def test_parallel4_six_items_with_duplicate_line(self, env):
        items = "".join(f"- [ ] [D-{i}] iş {i}\n" for i in range(1, 7))
        items += "- [ ] [D-3] aynı ID ikinci kez\n"
        repo = _make_repo(env.projects, items)
        edits = {f"D-{i}": {f"d{i}.txt": f"{i}\n"} for i in range(1, 7)}
        bridge = FakeBridge(edit_agent(edits))

        result = await _run(env, repo, bridge, parallel=4)

        calls = bridge.item_calls()
        assert sorted(calls) == [f"D-{i}" for i in range(1, 7)]
        assert len(calls) == len(set(calls)) == 6
        assert result["completed"] == 6 and result["total"] == 6
        _assert_no_worktrees(env, repo)

    async def test_concurrent_runs_same_project_serialize(self, env):
        from backend.features.backlog_executor.runner import BacklogExecutorAgent

        repo = _make_repo(env.projects, "".join(f"- [ ] [C-{i}] iş {i}\n" for i in range(1, 4)))
        edits = {f"C-{i}": {f"c{i}.txt": f"{i}\n"} for i in range(1, 4)}
        active = {"now": 0, "max": 0}
        agent = edit_agent(edits)

        async def handle(body):
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
            try:
                await asyncio.sleep(0.01)
                return await agent(body)
            finally:
                active["now"] -= 1

        bridge = FakeBridge(handle)
        project = {"path": str(repo), "id": _PROJECT_ID, "name": _PROJECT_ID}
        with patch(f"{_RUNNER}.project_get", new=AsyncMock(return_value=project)), \
             patch(f"{_RUNNER}.AgentLifecycleManager", return_value=env.lifecycle), \
             patch(f"{_RUNNER}.get_settings", return_value=env.settings), \
             patch(f"{_RUNNER}._progress_file_path", return_value=env.progress_file), \
             patch(f"{_RUNNER}.httpx.AsyncClient", side_effect=bridge.client):
            agent_obj = BacklogExecutorAgent()
            first, second = await asyncio.gather(
                agent_obj.run(_PROJECT_ID, parallel=2),
                agent_obj.run(_PROJECT_ID, parallel=2),
            )

        calls = bridge.item_calls()
        assert sorted(calls) == ["C-1", "C-2", "C-3"]          # her madde tam bir kez
        assert first["completed"] + second["completed"] == 3
        assert 0 in (first["total"], second["total"])            # ikinci koşu boş buldu
        assert active["max"] <= 2                                # tek koşunun paralelliği
        _assert_no_worktrees(env, repo)


# ─────────────────────────────────────────────────────────────────────────────
# Birim testler — iş kuyruğu, işaretler, Bridge yol kuralı, prompt
# ─────────────────────────────────────────────────────────────────────────────

def _item(item_id: str, text: str = "") -> dict:
    return {"item_id": item_id, "text": text or f"- [ ] [{item_id}] iş", "line_no": 0,
            "prefix": item_id.split("-")[0]}


class TestWorkQueue:

    async def test_dedupe_and_single_claim(self):
        from backend.features.backlog_executor._work_queue import WorkQueue

        queue = WorkQueue([_item("A-1"), _item("B-2"), _item("A-1")], is_ready=lambda _i: True)
        got = [(await queue.claim()).item["item_id"] for _ in range(2)]
        assert got == ["A-1", "B-2"]
        assert (await queue.claim()).item is None

    async def test_unready_skipped_when_nothing_running(self):
        from backend.features.backlog_executor._work_queue import WorkQueue

        queue = WorkQueue([_item("B-2")], is_ready=lambda _i: False)
        claim = await queue.claim()
        assert claim.item is None
        assert [i["item_id"] for i in claim.skipped] == ["B-2"]

    async def test_unready_item_waits_for_in_flight(self):
        from backend.features.backlog_executor._work_queue import WorkQueue

        done: set[str] = set()
        queue = WorkQueue(
            [_item("B-2"), _item("A-1")],
            is_ready=lambda i: i["item_id"] == "A-1" or "A-1" in done,
        )
        first = await queue.claim()
        assert first.item["item_id"] == "A-1"
        waiter = asyncio.create_task(queue.claim())
        await asyncio.sleep(0.01)
        assert not waiter.done()                 # öncül koşarken bekler
        done.add("A-1")
        await queue.finished("A-1")
        second = await asyncio.wait_for(waiter, 1)
        assert second.item["item_id"] == "B-2"

    async def test_ready_item_behind_blocked_item_is_claimed(self):
        """EXEC-QUEUE-READY-SCAN-1: hazır olmayan madde kuyruğun başını tıkamaz."""
        from backend.features.backlog_executor._work_queue import WorkQueue

        done: set[str] = set()
        queue = WorkQueue(
            [_item("A-1"), _item("C-3"), _item("D-4"), _item("E-5")],
            # C-3 ve D-4, A-1 bitmeden hazır değil; E-5 her zaman hazır
            is_ready=lambda i: i["item_id"] in ("A-1", "E-5") or "A-1" in done,
        )
        first = await queue.claim()
        assert first.item["item_id"] == "A-1"
        # A-1 koşarken boş slot, bekleyen C-3/D-4'ün arkasındaki hazır E-5'i alır
        second = await asyncio.wait_for(queue.claim(), 1)
        assert second.item["item_id"] == "E-5"

    async def test_waiting_slots_wake_when_predecessor_finishes(self):
        """Öncül bitince bekleyen bağımlıların hepsi aynı anda dağıtılır."""
        from backend.features.backlog_executor._work_queue import WorkQueue

        done: set[str] = set()
        queue = WorkQueue(
            [_item("A-1"), _item("B-2"), _item("C-3")],
            is_ready=lambda i: i["item_id"] == "A-1" or "A-1" in done,
        )
        assert (await queue.claim()).item["item_id"] == "A-1"
        w1 = asyncio.create_task(queue.claim())
        w2 = asyncio.create_task(queue.claim())
        await asyncio.sleep(0.01)
        assert not w1.done() and not w2.done()
        done.add("A-1")
        await queue.finished("A-1")
        got = sorted([(await asyncio.wait_for(w1, 1)).item["item_id"], (await asyncio.wait_for(w2, 1)).item["item_id"]])
        assert got == ["B-2", "C-3"]

    async def test_order_preserved_among_ready_items(self):
        from backend.features.backlog_executor._work_queue import WorkQueue

        queue = WorkQueue([_item("B-2"), _item("A-1"), _item("C-3")],
                          is_ready=lambda i: i["item_id"] != "B-2")
        assert (await queue.claim()).item["item_id"] == "A-1"
        assert (await queue.claim()).item["item_id"] == "C-3"

    async def test_concurrent_claims_never_share_an_item(self):
        from backend.features.backlog_executor._work_queue import WorkQueue

        queue = WorkQueue([_item(f"Q-{i}") for i in range(20)], is_ready=lambda _i: True)
        claims = await asyncio.gather(*(queue.claim() for _ in range(25)))
        ids = [c.item["item_id"] for c in claims if c.item]
        assert len(ids) == len(set(ids)) == 20


class TestMergeMarkers:

    def _parser(self):
        from backend.features.backlog_executor.parser import BacklogParser
        return BacklogParser()

    def test_pending_merge_then_done_strips_marker(self, tmp_path):
        f = tmp_path / "BACKLOG.md"
        f.write_text("- [~] [A-1] iş\n", encoding="utf-8")
        p = self._parser()
        assert p.mark_pending_merge(f, "A-1", "exec/abcd1234/A-1")
        assert f.read_text() == "- [~] [A-1] iş ⏸ birleştirme bekliyor: exec/abcd1234/A-1\n"
        assert p.reset_stranded_items(f) == 0
        assert p.mark_done(f, "A-1")
        assert f.read_text() == "- [x] [A-1] iş\n"

    def test_merge_failed_replaces_pending_marker(self, tmp_path):
        f = tmp_path / "BACKLOG.md"
        f.write_text("- [~] [A-1] iş ⏸ birleştirme bekliyor: exec/abcd1234/A-1\n", encoding="utf-8")
        assert self._parser().mark_merge_failed(f, "A-1", "exec/abcd1234/A-1")
        assert f.read_text() == "- [~] [A-1] iş ⚠️ birleştirilemedi: exec/abcd1234/A-1\n"

    def test_marker_lines_never_pending(self, tmp_path):
        f = tmp_path / "BACKLOG.md"
        f.write_text(
            "- [ ] [A-1] elle geri alındı ⚠️ birleştirilemedi: exec/abcd1234/A-1\n"
            "- [ ] [B-2] normal\n",
            encoding="utf-8",
        )
        ids = [i["item_id"] for i in self._parser().get_pending_items(f)]
        assert ids == ["B-2"]

    def test_marking_prefers_items_own_line(self, tmp_path):
        """Başka satırda anılan ID (⛔ A-1) madde satırından önce gelse bile doğru satır işaretlenir."""
        f = tmp_path / "BACKLOG.md"
        f.write_text(
            "- [ ] [B-2] ikinci ⛔ A-1 BİTMEDEN BAŞLAMA\n"
            "- [ ] [A-1] birinci\n",
            encoding="utf-8",
        )
        p = self._parser()
        assert p.mark_in_progress(f, "A-1")
        assert p.mark_done(f, "A-1")
        assert f.read_text() == (
            "- [ ] [B-2] ikinci ⛔ A-1 BİTMEDEN BAŞLAMA\n"
            "- [x] [A-1] birinci\n"
        )

    def test_done_item_never_marks_a_line_that_only_mentions_it(self, tmp_path):
        f = tmp_path / "BACKLOG.md"
        f.write_text("- [x] [A-1] bitti\n- [ ] [B-2] ⛔ A-1 BİTMEDEN BAŞLAMA\n", encoding="utf-8")
        assert self._parser().mark_done(f, "A-1") is False
        assert "- [ ] [B-2]" in f.read_text()

    def test_table_format_markers(self, tmp_path):
        f = tmp_path / "BACKLOG.md"
        f.write_text("| 🔄A-1 | Başlık | dosya | not |\n| B-2 | x | y | z |\n", encoding="utf-8")
        p = self._parser()
        assert p.mark_pending_merge(f, "A-1", "exec/abcd1234/A-1")
        assert p.reset_stranded_items(f) == 0
        assert [i["item_id"] for i in p.get_pending_items(f)] == ["B-2"]


class TestBridgePathPolicy:

    def test_projects_dir_extends_roots(self, tmp_path):
        from backend.features.backlog_executor._bridge_paths import BridgePathPolicy

        root = tmp_path / "99-root"
        projects = tmp_path / "projects"
        policy = BridgePathPolicy(root, str(projects))
        assert policy.allows(root / "sub")
        assert policy.allows(projects / ".exec-worktrees" / "p" / "abcd1234" / "w1")
        assert not policy.allows(tmp_path / "projects-evil" / "x")
        assert not policy.allows(tmp_path / "elsewhere")

    def test_unset_projects_dir_only_root(self, tmp_path):
        from backend.features.backlog_executor._bridge_paths import BridgePathPolicy

        policy = BridgePathPolicy(tmp_path / "99-root", "")
        assert not policy.allows(tmp_path / "projects" / "p")
        assert BridgePathPolicy.from_settings(MagicMock()).roots[1:] == ()   # MagicMock → yok say


class TestWorktreePrompt:

    def test_worktree_rules_only_in_worktree_mode(self):
        from backend.features.backlog_executor._worktree_run import WorktreePromptContext
        from backend.features.backlog_executor.runner import BacklogExecutorAgent

        item = _item("A-1")
        agent = BacklogExecutorAgent()
        legacy = agent._build_prompt(item, "/p")
        assert "worktree" not in legacy and "/p/EXECUTORS_COMMENTS.md" in legacy

        ctx = WorktreePromptContext(item_id="A-1", branch="exec/abcd1234/A-1", main_root="/main")
        prompt = agent._build_prompt(item, "/wt/w1", worktree=ctx)
        assert "`exec/abcd1234/A-1` dalında" in prompt
        assert ".executor/queue/A-1/backlog.md" in prompt
        assert "/wt/w1/.executor/queue/A-1/comments.md" in prompt
        assert 'git -C "/wt/w1"' in prompt
        assert "merge/rebase/push yapma" in prompt


class TestItemTimeout:
    """EXEC-TIMEOUT-2: item süresi ayardır, Bridge'in /query tavanına kırpılır."""

    def test_default_is_three_hours(self):
        from backend.features.backlog_executor.runner import _item_timeout_seconds

        assert _item_timeout_seconds(SimpleNamespace()) == 10800
        assert _item_timeout_seconds(MagicMock()) == 10800      # tip dışı değer → varsayılan

    def test_setting_used_and_clamped_to_bridge_cap(self):
        from backend.features.backlog_executor.runner import _item_timeout_seconds

        assert _item_timeout_seconds(SimpleNamespace(backlog_item_timeout_seconds=600)) == 600
        capped = SimpleNamespace(
            backlog_item_timeout_seconds=10800, claude_code_max_query_timeout_ms=7_200_000,
        )
        assert _item_timeout_seconds(capped) == 7200

    async def test_timeout_reaches_bridge_and_http_client(self, env):
        env.settings.backlog_item_timeout_seconds = 900
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}}))
        client_timeouts: list[float] = []
        original = bridge.client

        def _client(*args, **kwargs):
            client_timeouts.append(kwargs.get("timeout"))
            return original(*args, **kwargs)

        bridge.client = _client
        await _run(env, repo, bridge, parallel=1)

        assert bridge.calls[0]["timeout_ms"] == 900_000
        assert client_timeouts == [960.0]                       # +60 sn tampon


# ─────────────────────────────────────────────────────────────────────────────
# EXEC-ORPHAN-1 — yarıda kalan koşunun sahipsiz dalları / takılı [~] maddeleri
# ─────────────────────────────────────────────────────────────────────────────

_OLD_RUN = "deadbeef"


def _orphan_branch(repo: Path, item_id: str, files: dict[str, str], run8: str = _OLD_RUN) -> tuple[str, str]:
    """Önceki (yarıda kalmış) bir koşunun madde dalını taklit et: tek commit, ana checkout develop'ta."""
    branch = f"exec/{run8}/{item_id}"
    _git(repo, "switch", "-q", "-c", branch)
    for rel, content in files.items():
        _write(repo / rel, content)
    _commit_all(repo, f"feat: {item_id}")
    sha = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "switch", "-q", "develop")
    return branch, sha


def _branch_sha(repo: Path, branch: str) -> str:
    return _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).strip()


class TestOrphanRecovery:

    async def test_incident_abort_then_report_then_recover(self, env, _no_real_messenger_sends):
        """663f7fa7 olayı uçtan uca: çakışan dal + Bridge düşer → ⚠️ dal; sonraki koşu
        `report` kipinde dala dokunmadan sayar, `recover` kipinde normal birleştirme
        fazından (birleştirme ajanı dahil) geçirip `[x]` yapar."""
        import httpx

        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n- [ ] [C-3] üçüncü\n")
        barrier = asyncio.Barrier(2)
        item_agent = edit_agent({
            "A-1": {"app.txt": "satır-1\nA\nsatır-3\n"},
            "B-2": {"app.txt": "satır-1\nB\nsatır-3\n"},
        }, barrier=barrier)

        async def run1(body):
            # Bridge öldü: o andan sonra birleştirme ajanı dahil hiçbir çağrı başarılı olamaz.
            if body["session_id"] == "executor_C-3" or body["session_id"].startswith("executor_merge_"):
                raise httpx.ConnectError("Bridge OOM ile öldü")
            return await item_agent(body)

        first = await _run(env, repo, FakeBridge(run1), parallel=2)
        assert len(first["unmerged_branches"]) == 1
        branch = first["unmerged_branches"][0]
        loser = branch.rsplit("/", 1)[1]
        sha = _branch_sha(repo, branch)
        assert f"- [~] [{loser}]" in _backlog(repo) and f"⚠️ birleştirilemedi: {branch}" in _backlog(repo)

        # 2. koşu — varsayılan kip `report`: dal ve satır olduğu gibi kalır ama sessiz değil.
        bridge2 = FakeBridge(edit_agent({"C-3": {"c.txt": "C\n"}}))
        second = await _run(env, repo, bridge2, parallel=2)
        assert bridge2.item_calls() == ["C-3"]
        assert bridge2.merge_calls() == []
        assert _branch_sha(repo, branch) == sha
        assert f"⚠️ birleştirilemedi: {branch}" in _backlog(repo)
        assert second["orphans"]["mode"] == "report"
        assert (second["orphans"]["orphan_branches"], second["orphans"]["stuck_items"]) == (1, 1)
        assert json.loads(env.progress_file.read_text())["orphans"]["orphan_branches"] == 1
        sent = _no_real_messenger_sends.send_text.call_args[0][1]
        assert "Sahipsiz dal" in sent and branch in sent
        _assert_clean(repo)

        # 3. koşu — `recover`: dal çakışır → birleştirme ajanı çözer → [x], dal silinir.
        env.settings.backlog_orphan_recovery = "recover"

        async def run3(body):
            assert body["session_id"].startswith("executor_merge_")
            assert f"`{branch}`" in body["message"]
            root = Path(body["project_path"])
            _git(root, "merge", "--no-ff", branch, check=False)
            _write(root / "app.txt", "satır-1\nA\nB\nsatır-3\n")
            _git(root, "add", "app.txt")
            _git(root, "commit", "-q", "--no-edit")
            return "birleştirildi.\nSTATUS: ok"

        bridge3 = FakeBridge(run3)
        third = await _run(env, repo, bridge3, parallel=2)
        assert len(bridge3.merge_calls()) == 1 and bridge3.item_calls() == []
        assert f"- [x] [{loser}]" in _backlog(repo)
        assert "birleştirilemedi" not in _backlog(repo)
        assert _exec_branches(repo) == []
        assert third["total"] == 0                       # sahiplenilen dal madde sayımına girmez
        progress = json.loads(env.progress_file.read_text())
        assert progress["recovered"] == [loser]
        assert "♻️" in _no_real_messenger_sends.send_text.call_args[0][1]
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)

    async def test_report_mode_never_touches_branch(self, env):
        """`report`: davranış eskisi gibi (işaretsiz `[~]` stranded reset → yeniden dağıtılır),
        eski dal olduğu gibi kalır; fark yalnız tespitin raporlanması."""
        repo = _make_repo(env.projects, "- [~] [A-1] yarım kaldı\n- [ ] [B-2] ikinci\n")
        branch, sha = _orphan_branch(repo, "A-1", {"a.txt": "A\n"})
        bridge = FakeBridge(edit_agent({"B-2": {"b.txt": "B\n"}}))

        result = await _run(env, repo, bridge, parallel=2)

        assert sorted(bridge.item_calls()) == ["A-1", "B-2"]
        assert bridge.merge_calls() == []
        assert _exec_branches(repo) == [branch] and _branch_sha(repo, branch) == sha
        assert result["orphans"]["branches"][0] == {
            "branch": branch, "item_id": "A-1", "sha": sha[:12], "line": "in_progress", "parked": False,
        }
        assert result["orphans"]["stuck"] == [{"item_id": "A-1", "marker": "", "branch": None}]

    async def test_crash_leftover_merges_cleanly_without_worktrees(self, env):
        """Sert çöküş: işaretsiz `[~]` + commit'li dal. `recover` → temiz merge, ajan/worktree yok."""
        env.settings.backlog_orphan_recovery = "recover"
        repo = _make_repo(env.projects, "- [~] [A-1] çöküşte yarım kaldı\n")
        branch, _ = _orphan_branch(repo, "A-1", {
            "a.txt": "A\n", ".executor/queue/A-1/comments.md": "- [A-1] eski koşudan not\n",
        })
        bridge = FakeBridge(edit_agent({}))

        result = await _run(env, repo, bridge, parallel=2)

        assert bridge.calls == []
        assert "- [x] [A-1]" in _backlog(repo)
        assert (repo / "a.txt").read_text() == "A\n"
        assert "eski koşudan not" in (repo / "EXECUTORS_COMMENTS.md").read_text()   # kuyruk uygulandı
        assert not (repo / ".executor/queue/A-1").exists()
        assert _exec_branches(repo) == []
        assert result["orphans"]["orphan_branches"] == 1
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)

    async def test_unmergeable_orphan_is_handed_back_with_note(self, env):
        """Ajan da birleştiremezse: `[ ]` + "önceki deneme" notu, dal SİLİNMEZ, ⚠️ kalmaz."""
        from backend.features.backlog_executor._git import GitClient
        from backend.features.backlog_executor._orphans import OrphanMode, scan_orphans
        from backend.features.backlog_executor.parser import BacklogParser

        env.settings.backlog_orphan_recovery = "recover"
        repo = _make_repo(env.projects, "- [~] [A-1] iş ⚠️ birleştirilemedi: exec/deadbeef/A-1\n")
        branch, sha = _orphan_branch(repo, "A-1", {"app.txt": "satır-1\neski dal\nsatır-3\n"})
        _write(repo / "app.txt", "satır-1\ndevelop\nsatır-3\n")
        _commit_all(repo, "develop ilerledi")

        async def handle(body):
            assert body["session_id"].startswith("executor_merge_")
            return "Güvenle çözülemedi.\nSTATUS: failed"

        result = await _run(env, repo, FakeBridge(handle), parallel=2)

        text = _backlog(repo)
        assert f"- [ ] [A-1] iş (önceki deneme {branch} dalında, commit {sha[:12]})" in text
        assert "birleştirilemedi" not in text and "birleştirme bekliyor" not in text
        assert _branch_sha(repo, branch) == sha
        assert json.loads(env.progress_file.read_text())["handed_back"] == [branch]
        assert result["unmerged_branches"] == []
        _assert_clean(repo)
        # Madde yeniden dağıtılabilir; dal "park edilmiş" sayılır, tekrar sahiplenilmez.
        backlog = repo / "BACKLOG.md"
        assert [i["item_id"] for i in BacklogParser().get_pending_items(backlog)] == ["A-1"]
        report = await scan_orphans(GitClient(), repo, [backlog], mode=OrphanMode.RECOVER)
        assert report.orphans == [] and [b.branch for b in report.parked] == [branch]
        assert report.stuck == []

    async def test_recover_only_adopts_in_progress_lines(self, env):
        """`[ ]` / `[x]` satırlı ya da satırı olmayan dal yalnız raporlanır, dokunulmaz."""
        env.settings.backlog_orphan_recovery = "recover"
        repo = _make_repo(env.projects, "- [ ] [A-1] yeniden başlatılmış\n- [x] [B-2] kapatılmış\n")
        branches = {
            item: _orphan_branch(repo, item, {f"{item}.txt": "x\n"}) for item in ("A-1", "B-2", "Z-9")
        }
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}}))

        result = await _run(env, repo, bridge, parallel=2)

        assert bridge.item_calls() == ["A-1"] and bridge.merge_calls() == []
        for item in ("B-2", "Z-9"):
            branch, sha = branches[item]
            assert _branch_sha(repo, branch) == sha
        # EXEC-STALE-CLEANUP-1: A-1 bu koşuda yeni dalla birleşip `[x]` oldu → eski deneme zincir sonunda emekli.
        assert _branch_sha(repo, branches["A-1"][0]) == ""
        assert [b["branch"] for b in result["hygiene"]["branches"]["retired"]] == [branches["A-1"][0]]
        lines = {b["item_id"]: b["line"] for b in result["orphans"]["branches"]}
        assert lines == {"A-1": "pending", "B-2": "done", "Z-9": "missing"}
        assert result["orphans"]["stuck_items"] == 0

    async def test_merged_branches_are_not_orphans(self, env):
        from backend.features.backlog_executor._git import GitClient
        from backend.features.backlog_executor._orphans import OrphanMode, scan_orphans

        repo = _make_repo(env.projects, "- [x] [A-1] bitti\n")
        branch, _ = _orphan_branch(repo, "A-1", {"a.txt": "A\n"})
        _git(repo, "merge", "-q", "--no-ff", "--no-edit", branch)

        report = await scan_orphans(GitClient(), repo, [repo / "BACKLOG.md"], mode=OrphanMode.REPORT)

        assert report.clean and report.branches == []

    async def test_marker_branch_already_merged_by_hand_becomes_done(self, env):
        """Dal elle birleştirilmiş ama satır `⚠️` kalmış → `recover` satırı `[x]`'e çeker."""
        env.settings.backlog_orphan_recovery = "recover"
        repo = _make_repo(env.projects, "- [~] [A-1] iş ⚠️ birleştirilemedi: exec/deadbeef/A-1\n")
        branch, _ = _orphan_branch(repo, "A-1", {"a.txt": "A\n"})
        _git(repo, "merge", "-q", "--no-ff", "--no-edit", branch)

        bridge = FakeBridge(edit_agent({}))
        await _run(env, repo, bridge, parallel=2)

        assert bridge.calls == []
        assert "- [x] [A-1] iş\n" in _backlog(repo)
        assert _exec_branches(repo) == []
        _assert_clean(repo)

    async def test_off_mode_skips_scan(self, env):
        env.settings.backlog_orphan_recovery = "off"
        repo = _make_repo(env.projects, "- [~] [A-1] iş ⚠️ birleştirilemedi: exec/deadbeef/A-1\n- [ ] [B-2] x\n")
        _orphan_branch(repo, "A-1", {"a.txt": "A\n"})

        result = await _run(env, repo, FakeBridge(edit_agent({})), parallel=2)

        assert "orphans" not in result

    async def test_project_orphan_status_for_backlog_status(self, env):
        from backend.features.backlog_executor._orphans import OrphanMode, project_orphan_status

        repo = _make_repo(env.projects, "- [~] [A-1] iş ⏸ birleştirme bekliyor: exec/deadbeef/A-1\n")
        branch, _ = _orphan_branch(repo, "A-1", {"a.txt": "A\n"})

        status = await project_orphan_status(str(repo), "BACKLOG.md", OrphanMode.REPORT)

        assert (status["orphan_branches"], status["stuck_items"]) == (1, 1)
        assert status["stuck"] == [{"item_id": "A-1", "marker": "pending_merge", "branch": branch}]
        assert await project_orphan_status(str(repo), None, OrphanMode.OFF) is None
        # Git deposu olmayan proje: dal yok, hata yok.
        plain = env.projects / "plain"
        plain.mkdir()
        _write(plain / "BACKLOG.md", "- [ ] [A-1] x\n")
        assert (await project_orphan_status(str(plain), None, OrphanMode.REPORT))["orphan_branches"] == 0

    async def test_internal_status_endpoint_includes_orphans(self, env):
        from backend.routers.internal_router import _read_backlog_project_status

        repo = _make_repo(env.projects, "- [~] [A-1] iş ⚠️ birleştirilemedi: exec/deadbeef/A-1\n")
        _orphan_branch(repo, "A-1", {"a.txt": "A\n"})
        project = {"id": "exec-orphan-test-nonexistent", "path": str(repo)}

        with patch("backend.store.repositories.project_repo.project_get", new=AsyncMock(return_value=project)):
            status = await _read_backlog_project_status("exec-orphan-test-nonexistent")

        assert status["status"] == "idle"
        assert (status["orphans"]["orphan_branches"], status["orphans"]["stuck_items"]) == (1, 1)

    def test_status_command_renders_orphan_line(self):
        from backend.guards.commands.backlog_cmd import BacklogCommand

        line = BacklogCommand._orphan_line("tr", {
            "project_id": "my-project", "orphans": {"orphan_branches": 7, "stuck_items": 7, "mode": "report"},
        })
        assert "my-project" in line and "sahipsiz dal 7" in line and "takılı [~] 7" in line
        assert BacklogCommand._orphan_line("tr", {"orphans": {"orphan_branches": 0, "stuck_items": 0}}) == ""
        assert BacklogCommand._orphan_line("tr", None) == ""

    def test_mode_from_settings(self):
        from backend.features.backlog_executor._orphans import OrphanMode, orphan_mode_from_settings

        assert orphan_mode_from_settings(SimpleNamespace()) is OrphanMode.REPORT
        assert orphan_mode_from_settings(SimpleNamespace(backlog_orphan_recovery=" Recover ")) is OrphanMode.RECOVER
        assert orphan_mode_from_settings(SimpleNamespace(backlog_orphan_recovery="evet")) is OrphanMode.REPORT


class TestHandBack:

    def test_checkbox_hand_back_strips_marker_keeps_counter(self, tmp_path):
        from backend.features.backlog_executor._formats import previous_attempt_note
        from backend.features.backlog_executor.parser import BacklogParser

        f = tmp_path / "BACKLOG.md"
        f.write_text("- [~] [A-1] iş (1/3 başarısız) ⚠️ birleştirilemedi: exec/deadbeef/A-1\n", encoding="utf-8")
        note = previous_attempt_note("exec/deadbeef/A-1", "0123456789abcdef")
        assert BacklogParser().hand_back(f, "A-1", note)
        assert f.read_text() == (
            "- [ ] [A-1] iş (1/3 başarısız) (önceki deneme exec/deadbeef/A-1 dalında, commit 0123456789ab)\n"
        )
        # İkinci geri verme eski notu yeniler, çoğaltmaz.
        BacklogParser().mark_in_progress(f, "A-1")
        assert BacklogParser().hand_back(f, "A-1", previous_attempt_note("exec/cafebabe/A-1", "fedcba98"))
        assert f.read_text().count("önceki deneme") == 1 and "exec/cafebabe/A-1" in f.read_text()

    def test_table_hand_back(self, tmp_path):
        from backend.features.backlog_executor.parser import BacklogParser

        f = tmp_path / "BACKLOG.md"
        f.write_text("| 🔄A-1 | Başlık | dosya | not ⏸ birleştirme bekliyor: exec/deadbeef/A-1\n", encoding="utf-8")
        p = BacklogParser()
        assert p.hand_back(f, "A-1", "(önceki deneme exec/deadbeef/A-1 dalında, commit abc)")
        assert [i["item_id"] for i in p.get_pending_items(f)] == ["A-1"]
        assert "🔄" not in f.read_text()
