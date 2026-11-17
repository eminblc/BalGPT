"""OPS-EXEC-LIVE-LOCK-002 — koşu başında hedef projenin canlı işlem kilidi okunur.

Hedef projenin canlıya dokunan betikleri (deploy, canlı DB yeniden kurulumu) koşu boyunca bir kilit
dosyası yazar (`anahtar=değer` satırları). Kilit geçerliyken backlog executor koşusu başlamaz:
aynı çalışma ağacından ikinci bir göç canlıya girmesin, kurulumla RAM paylaşılmasın.

Bayatlık sözleşmesi (yazan betiklerle aynı):
  * `started_epoch`'tan bu yana > `stale_after_hours` (vars. 6) saat → bayat, yok sayılır;
  * `started_epoch` okunamıyor → bayat (bozuk dosya kimseyi süresiz durdurmaz);
  * `state=running` + aynı makine + ölü pid → bayat;
  * `state=interrupted` pid ölü olsa da yaş sınırına dek koşuyu durdurur.
Kilit yolu proje metadata'sından gelir (`executor_live_op_lock`); ayar yoksa denetim yok.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_RUNNER = "backend.features.backlog_executor.runner"
_NOW = 1_800_000_000.0
_HOST = "build-host"


def _lock_text(**overrides) -> str:
    fields = {
        "op": "deploy-prod",
        "state": "running",
        "pid": "4242",
        "host": _HOST,
        "user": "owner",
        "started_at": "2027-01-15T08:00:00Z",
        "started_epoch": str(int(_NOW - 600)),
        "stale_after_hours": "6",
        "commit": "abc1234",
        "detail": "api",
    }
    fields.update(overrides)
    lines = ["# canlı işlem kilidi", *(f"{k}={v}" for k, v in fields.items() if v is not None)]
    return "\n".join(lines) + "\n"


def _write_lock(path: Path, **overrides) -> Path:
    path.write_text(_lock_text(**overrides), encoding="utf-8")
    return path


def _inspector(alive: bool = True, host: str = _HOST):
    from backend.features.backlog_executor._live_op_lock import LiveOpLockInspector

    return LiveOpLockInspector(now=lambda: _NOW, hostname=lambda: host, pid_alive=lambda _pid: alive)


def _config(path: Path, hours: float = 6):
    from backend.features.backlog_executor._live_op_lock import LiveOpLockConfig

    return LiveOpLockConfig(path=path, stale_after_hours=hours)


class TestLiveOpLockConfig:

    def _from(self, metadata):
        from backend.features.backlog_executor._live_op_lock import LiveOpLockConfig

        return LiveOpLockConfig.from_project({"path": "/p", "metadata": json.dumps(metadata)})

    def test_no_setting_means_no_check(self):
        from backend.features.backlog_executor._live_op_lock import LiveOpLockConfig

        assert LiveOpLockConfig.from_project({"path": "/p"}) is None
        assert self._from({"other": 1}) is None

    def test_path_string_with_home_expansion(self):
        cfg = self._from({"executor_live_op_lock": "~/.live-op.lock"})
        assert cfg.path == Path.home() / ".live-op.lock"
        assert cfg.stale_after_hours == 6

    def test_object_form_overrides_stale_hours(self):
        cfg = self._from({"executor_live_op_lock": {"path": "/tmp/x.lock", "stale_after_hours": 2}})
        assert cfg.path == Path("/tmp/x.lock")
        assert cfg.stale_after_hours == 2

    def test_broken_metadata_is_ignored(self):
        from backend.features.backlog_executor._live_op_lock import LiveOpLockConfig

        assert LiveOpLockConfig.from_project({"path": "/p", "metadata": "{bozuk"}) is None
        assert self._from({"executor_live_op_lock": {"stale_after_hours": 2}}) is None


class TestLiveOpLockInspector:

    def test_missing_file_does_not_block(self, tmp_path):
        assert not _inspector().inspect(_config(tmp_path / "yok.lock")).blocks

    def test_fresh_running_lock_with_live_owner_blocks(self, tmp_path):
        status = _inspector(alive=True).inspect(_config(_write_lock(tmp_path / "l.lock")))
        assert status.blocks
        assert "deploy-prod" in status.reason and "running" in status.reason
        assert "2027-01-15T08:00:00Z" in status.reason

    def test_running_lock_with_dead_owner_on_same_host_is_stale(self, tmp_path):
        status = _inspector(alive=False).inspect(_config(_write_lock(tmp_path / "l.lock")))
        assert not status.blocks
        assert "4242" in status.reason

    def test_interrupted_lock_blocks_even_if_owner_is_dead(self, tmp_path):
        lock = _write_lock(tmp_path / "l.lock", op="rebuild-live-db", state="interrupted")
        status = _inspector(alive=False).inspect(_config(lock))
        assert status.blocks
        assert "interrupted" in status.reason

    def test_owner_on_other_host_cannot_be_checked_so_it_blocks(self, tmp_path):
        status = _inspector(alive=False, host="baska-makine").inspect(_config(_write_lock(tmp_path / "l.lock")))
        assert status.blocks

    def test_lock_older_than_stale_hours_is_ignored(self, tmp_path):
        lock = _write_lock(tmp_path / "l.lock", started_epoch=str(int(_NOW - 7 * 3600)))
        assert not _inspector().inspect(_config(lock)).blocks

    def test_stale_hours_in_file_wins_over_config(self, tmp_path):
        lock = _write_lock(tmp_path / "l.lock", started_epoch=str(int(_NOW - 3 * 3600)), stale_after_hours="2")
        assert not _inspector().inspect(_config(lock, hours=6)).blocks
        lock = _write_lock(tmp_path / "m.lock", started_epoch=str(int(_NOW - 3 * 3600)), stale_after_hours=None)
        assert not _inspector().inspect(_config(lock, hours=2)).blocks
        assert _inspector().inspect(_config(lock, hours=6)).blocks

    def test_lock_without_start_epoch_is_ignored(self, tmp_path):
        lock = _write_lock(tmp_path / "l.lock", started_epoch=None)
        status = _inspector().inspect(_config(lock))
        assert not status.blocks
        assert "bozuk" in status.reason


# ─────────────────────────────────────────────────────────────────────────────
# Runner — koşu başında kilit
# ─────────────────────────────────────────────────────────────────────────────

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
    projects = Path(os.path.realpath(tmp_path)) / "projects"
    repo = projects / "proj"
    repo.mkdir(parents=True)
    (repo / "BACKLOG.md").write_text(
        "# BACKLOG\n\n## 🟠 Yüksek\n- [ ] [A-1] birinci iş\n\n## ✅ Tamamlandı\n", encoding="utf-8",
    )
    settings = SimpleNamespace(
        claude_bridge_url="http://bridge.test",
        api_key=MagicMock(get_secret_value=MagicMock(return_value="k")),
        projects_dir=str(projects),
        backlog_worktree_enabled=True,
    )
    lifecycle = MagicMock()
    for name in ("mark_running", "mark_completed", "mark_failed", "mark_cancelled"):
        setattr(lifecycle, name, AsyncMock())
    lifecycle.start_run = AsyncMock(return_value="agent-run-1")
    return SimpleNamespace(
        repo=repo, settings=settings, lifecycle=lifecycle, progress=tmp_path / "progress.json",
        lock=tmp_path / "live-op.lock",
    )


async def _run(env, *, inspector):
    from backend.features.backlog_executor.runner import BacklogExecutorAgent

    project = {
        "path": str(env.repo), "id": "proj", "name": "proj",
        "metadata": json.dumps({"executor_live_op_lock": str(env.lock)}),
    }
    bridge = AsyncMock()
    with patch(f"{_RUNNER}.project_get", new=AsyncMock(return_value=project)), \
         patch(f"{_RUNNER}.AgentLifecycleManager", return_value=env.lifecycle), \
         patch(f"{_RUNNER}.get_settings", return_value=env.settings), \
         patch(f"{_RUNNER}._progress_file_path", return_value=env.progress), \
         patch(f"{_RUNNER}.default_live_op_lock_inspector", return_value=inspector), \
         patch(f"{_RUNNER}.httpx.AsyncClient", side_effect=bridge):
        result = await BacklogExecutorAgent().run("proj", parallel=1, dry_run=True)
    return result, bridge


class TestRunnerLiveOpLock:

    async def test_held_lock_refuses_run_without_touching_items(self, env):
        from backend.features.backlog_executor._live_op_lock import LiveOpLockBusyError

        _write_lock(env.lock)
        before = (env.repo / "BACKLOG.md").read_text(encoding="utf-8")
        with pytest.raises(LiveOpLockBusyError) as caught:
            await _run(env, inspector=_inspector(alive=True))

        assert "deploy-prod" in str(caught.value)
        assert (env.repo / "BACKLOG.md").read_text(encoding="utf-8") == before
        env.lifecycle.mark_failed.assert_awaited_once()
        progress = json.loads(env.progress.read_text(encoding="utf-8"))
        assert progress["status"] == "failed"
        assert "deploy-prod" in progress["error"]

    async def test_owner_is_notified(self, env, _no_real_messenger_sends):
        from backend.features.backlog_executor._live_op_lock import LiveOpLockBusyError

        _write_lock(env.lock)
        with pytest.raises(LiveOpLockBusyError):
            await _run(env, inspector=_inspector(alive=True))
        _no_real_messenger_sends.send_text.assert_awaited_once()
        assert "deploy-prod" in _no_real_messenger_sends.send_text.await_args.args[1]

    async def test_stale_lock_lets_run_start(self, env):
        _write_lock(env.lock)
        result, _bridge = await _run(env, inspector=_inspector(alive=False))
        assert result["completed"] == 1

    async def test_no_lock_file_lets_run_start(self, env):
        result, _bridge = await _run(env, inspector=_inspector(alive=True))
        assert result["completed"] == 1
