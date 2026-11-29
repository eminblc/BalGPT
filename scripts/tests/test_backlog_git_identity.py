"""EXEC-PREFLIGHT-GIT-IDENTITY-1 — ana klonda git commit kimliği yoksa koşu hiç başlamaz.

2026-11-29 olayı: kimliksiz ana klonda maddeler birleşti ama kuyruk commit'leri "Author identity
unknown" ile düştü, otomatik devamın ikinci turu kirli klon yüzünden arızayla durdu. Artık ön denetim
koşu başında kırmızıdır: sayaçlar 0, BACKLOG'a dokunulmaz, Bridge'e istek gitmez, sahibine bildirim gider.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.backlog_executor._git import GitClient
from backend.features.backlog_executor._git_identity import GitIdentityGate, GitIdentityMissingError

_RUNNER = "backend.features.backlog_executor.runner"
_BACKLOG = "# BACKLOG\n\n## 🟠 Yüksek\n- [ ] [A-1] birinci iş\n\n## ✅ Tamamlandı\n"


@pytest.fixture
def no_identity(monkeypatch, tmp_path):
    """Global/sistem config'i ve kimlik ortamı boş; `useConfigOnly` ile otomatik tahmin de kapalı."""
    home = tmp_path / "home"
    home.mkdir()
    empty = home / "gitconfig"
    empty.write_text("[user]\n\tuseConfigOnly = true\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    for var in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(var, raising=False)
    return empty


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    return path


def _set_identity(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)


class TestGitIdentityGate:

    async def test_missing_identity_is_refused(self, no_identity, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        reason = await GitIdentityGate(GitClient()).refusal(repo)
        assert "GIT_AUTHOR_IDENT" in reason
        assert "GIT_COMMITTER_IDENT" in reason
        assert str(repo) in reason
        assert "user.name" in reason

    async def test_repo_identity_passes(self, no_identity, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        _set_identity(repo)
        assert await GitIdentityGate(GitClient()).refusal(repo) == ""

    async def test_name_without_email_is_refused(self, no_identity, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        reason = await GitIdentityGate(GitClient()).refusal(repo)
        assert "GIT_AUTHOR_IDENT" in reason
        assert "\n" not in reason

    async def test_not_a_git_repo_is_not_checked(self, no_identity, tmp_path):
        plain = tmp_path / "plain"
        plain.mkdir()
        assert await GitIdentityGate(GitClient()).refusal(plain) == ""


@pytest.fixture
def env(tmp_path):
    base = Path(os.path.realpath(tmp_path))
    projects = base / "projects"
    repo = _init_repo(projects / "proj")
    (repo / "BACKLOG.md").write_text(_BACKLOG, encoding="utf-8")
    settings = SimpleNamespace(
        claude_bridge_url="http://bridge.test",
        api_key=MagicMock(get_secret_value=MagicMock(return_value="k")),
        projects_dir=str(projects),
        projects_dirs="",
        backlog_worktree_enabled=True,
    )
    lifecycle = MagicMock()
    for name in ("mark_running", "mark_completed", "mark_failed", "mark_cancelled"):
        setattr(lifecycle, name, AsyncMock())
    lifecycle.start_run = AsyncMock(return_value="agent-run-1")
    return SimpleNamespace(repo=repo, settings=settings, lifecycle=lifecycle, progress=tmp_path / "progress.json")


class TestRunnerPreflight:

    async def _run(self, env, **kwargs):
        from backend.features.backlog_executor.runner import BacklogExecutorAgent

        project = {"id": "proj", "name": "Proje", "path": str(env.repo), "metadata": {}}
        with patch(f"{_RUNNER}.project_get", AsyncMock(return_value=project)), \
             patch(f"{_RUNNER}.AgentLifecycleManager", return_value=env.lifecycle), \
             patch(f"{_RUNNER}.get_settings", return_value=env.settings), \
             patch(f"{_RUNNER}._progress_file_path", return_value=env.progress), \
             patch(f"{_RUNNER}.httpx.AsyncClient", side_effect=AssertionError("Bridge'e gidilmemeli")):
            return await BacklogExecutorAgent().run("proj", **kwargs)

    @pytest.mark.parametrize("parallel", [1, 2])
    async def test_run_refused_before_any_item(self, env, no_identity, _no_real_messenger_sends, parallel):
        with pytest.raises(GitIdentityMissingError) as caught:
            await self._run(env, parallel=parallel)

        assert str(env.repo) in str(caught.value)
        assert (env.repo / "BACKLOG.md").read_text(encoding="utf-8") == _BACKLOG
        env.lifecycle.mark_failed.assert_awaited_once()
        progress = json.loads(env.progress.read_text(encoding="utf-8"))
        assert progress["status"] == "failed"
        assert (progress["completed"], progress["failed"], progress["skipped"]) == (0, 0, 0)
        assert "commit kimliği yok" in progress["error"]

    async def test_owner_notified(self, env, no_identity, _no_real_messenger_sends):
        with pytest.raises(GitIdentityMissingError):
            await self._run(env, parallel=1)
        _no_real_messenger_sends.send_text.assert_awaited_once()
        text = _no_real_messenger_sends.send_text.await_args.args[1]
        assert "git kimliği yok" in text
        assert "Proje" in text
