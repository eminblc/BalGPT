"""EXEC-BRIDGE-ROOTS-1 — proje kökü Bridge'in izinli köklerinin dışındaysa koşu hiç başlamaz.

2026-11-28 olayı: iki proje izinli köklerin (`ROOT_DIR`, tek `PROJECTS_DIR`) dışındaki bir
kardeş klasördeydi. Birinin bütün maddeleri sessizce "skipped" bitti; ötekinin maddesi
`project_path` gönderilmediği için Bridge'in aktif proje yedeğine düşüp BAŞKA bir projenin
klonunda koştu. Artık:

  * koşu başında kök denetlenir: kök dışıysa koşu `failed`, sayaçlar 0, BACKLOG'a dokunulmaz,
    Bridge'e istek gitmez, sahibine kökleri adıyla bildirim gider;
  * kök `PROJECTS_DIRS` listesine eklenince aynı proje koşar ve `project_path` açıkça gider.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

_RUNNER = "backend.features.backlog_executor.runner"
_BACKLOG = "# BACKLOG\n\n## 🟠 Yüksek\n- [ ] [A-1] birinci iş\n\n## ✅ Tamamlandı\n"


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
    base = Path(os.path.realpath(tmp_path))
    allowed = base / "projects"
    sibling = base / "example-team"
    repo = sibling / "proj"
    repo.mkdir(parents=True)
    allowed.mkdir()
    (repo / "BACKLOG.md").write_text(_BACKLOG, encoding="utf-8")
    settings = SimpleNamespace(
        claude_bridge_url="http://bridge.test",
        api_key=MagicMock(get_secret_value=MagicMock(return_value="k")),
        projects_dir=str(allowed),
        projects_dirs="",
        backlog_worktree_enabled=True,
    )
    lifecycle = MagicMock()
    for name in ("mark_running", "mark_completed", "mark_failed", "mark_cancelled"):
        setattr(lifecycle, name, AsyncMock())
    lifecycle.start_run = AsyncMock(return_value="agent-run-1")
    return SimpleNamespace(
        repo=repo, sibling=sibling, allowed=allowed, settings=settings, lifecycle=lifecycle,
        progress=tmp_path / "progress.json",
    )


class _Bridge:
    """Bridge `/query` sahtesi: gövdeleri kaydeder, maddeyi `STATUS: ok` ile bitirir."""

    def __init__(self) -> None:
        self.bodies: list[dict] = []

    def client(self, *args, **kwargs):
        bridge = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None, headers=None):  # noqa: A002
                bridge.bodies.append(json or {})
                return httpx.Response(200, json={"answer": "Tamam.\nSTATUS: ok"}, request=httpx.Request("POST", url))

        return _Client()


async def _run(env, bridge: _Bridge):
    from backend.features.backlog_executor.runner import BacklogExecutorAgent

    project = {"path": str(env.repo), "id": "proj", "name": "Sınav"}
    with patch(f"{_RUNNER}.project_get", new=AsyncMock(return_value=project)), \
         patch(f"{_RUNNER}.AgentLifecycleManager", return_value=env.lifecycle), \
         patch(f"{_RUNNER}.get_settings", return_value=env.settings), \
         patch(f"{_RUNNER}._progress_file_path", return_value=env.progress), \
         patch(f"{_RUNNER}.httpx.AsyncClient", side_effect=bridge.client):
        return await BacklogExecutorAgent().run("proj", parallel=1)


class TestProjectOutsideRoots:

    async def test_run_refused_before_any_item(self, env, _no_real_messenger_sends):
        from backend.features.backlog_executor._bridge_paths import ProjectOutsideRootsError

        bridge = _Bridge()
        with pytest.raises(ProjectOutsideRootsError) as caught:
            await _run(env, bridge)

        message = str(caught.value)
        assert str(env.repo) in message
        assert str(env.allowed) in message          # kökler adıyla
        assert bridge.bodies == []                  # Bridge'e hiç gidilmedi
        assert (env.repo / "BACKLOG.md").read_text(encoding="utf-8") == _BACKLOG
        env.lifecycle.mark_failed.assert_awaited_once()
        progress = json.loads(env.progress.read_text(encoding="utf-8"))
        assert progress["status"] == "failed"
        assert (progress["completed"], progress["failed"], progress["skipped"]) == (0, 0, 0)
        assert "izinli köklerinin dışında" in progress["error"]

    async def test_owner_notified_with_roots(self, env, _no_real_messenger_sends):
        from backend.features.backlog_executor._bridge_paths import ProjectOutsideRootsError

        with pytest.raises(ProjectOutsideRootsError):
            await _run(env, _Bridge())
        _no_real_messenger_sends.send_text.assert_awaited_once()
        text = _no_real_messenger_sends.send_text.await_args.args[1]
        assert "Sınav" in text
        assert str(env.allowed) in text

    async def test_similar_named_sibling_is_still_outside(self, env, _no_real_messenger_sends):
        """`projects-evil` gibi benzer adlı kardeş, `projects` kökünün altı sayılmaz."""
        from backend.features.backlog_executor._bridge_paths import ProjectOutsideRootsError

        evil = Path(f"{env.allowed}-evil") / "proj"
        evil.mkdir(parents=True)
        (evil / "BACKLOG.md").write_text(_BACKLOG, encoding="utf-8")
        env.repo = evil
        with pytest.raises(ProjectOutsideRootsError):
            await _run(env, _Bridge())

    async def test_projects_dirs_lets_the_same_project_run_with_explicit_path(self, env):
        env.settings.projects_dirs = f"{env.sibling}"
        bridge = _Bridge()
        result = await _run(env, bridge)

        assert result["completed"] == 1
        assert bridge.bodies, "Bridge'e madde gitmedi"
        for body in bridge.bodies:
            assert body["project_path"] == str(env.repo)
            assert body["require_project_path"] is True
