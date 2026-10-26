"""EXEC-ITEM-MODEL-1 — madde başı model/effort seçiminin runner entegrasyonu.

Gerçek motor çalışmaz: Bridge `httpx.AsyncClient` yerine sahte istemciyle taklit edilir.
Kapsam: Bridge gövdesindeki model/effort/thinking (kural, etiket, zorlama), ilerleme
dosyasındaki `item_models`, geçersiz zorlamada koşunun başlamaması, "engelli" sonucu
(sayaç artmaz, not düşer, zincirde yeniden seçilmez), bölüm içi sıralama ve worktree
modunda yalnız executor dosyalarıyla kirli ana checkout'un commit'lenmesi.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_RUNNER = "backend.features.backlog_executor.runner"
_OK = "Madde uygulandı: a.py güncellendi, testler geçti.\nSTATUS: ok"
_SONNET = "claude-sonnet-5-5"
_OPUS = "claude-opus-5-5"


class FakeBridge:
    def __init__(self, answers: dict[str, str] | None = None):
        self.answers = answers or {}
        self.calls: list[dict] = []

    def client(self, *_a, **_kw):
        bridge = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def post(self, url, json=None, headers=None):
                bridge.calls.append(json)
                item_id = json["session_id"].removeprefix("executor_")
                resp = MagicMock()
                resp.status_code = 200
                resp.json.return_value = {"answer": bridge.answers.get(item_id, _OK), "session_id": json["session_id"]}
                return resp

        return _Client()

    def body(self, item_id: str) -> dict:
        return next(c for c in self.calls if c["session_id"] == f"executor_{item_id}")

    def order(self) -> list[str]:
        return [c["session_id"].removeprefix("executor_") for c in self.calls]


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
    root = projects / "proj"
    root.mkdir(parents=True)
    lifecycle = MagicMock()
    lifecycle.start_run = AsyncMock(return_value="agent-run-1")
    lifecycle.mark_running = AsyncMock()
    lifecycle.mark_completed = AsyncMock()
    lifecycle.mark_failed = AsyncMock()
    settings = SimpleNamespace(
        claude_bridge_url="http://localhost:8013",
        api_key=MagicMock(get_secret_value=MagicMock(return_value="k")),
        projects_dir=str(projects),
        backlog_worktree_enabled=True,
        backlog_fault_wait_seconds=0,
        backlog_quota_wait_max_seconds=0,
        backlog_auto_continue_max=3,
    )
    return SimpleNamespace(root=root, projects=projects, settings=settings, lifecycle=lifecycle,
                           progress=tmp_path / "progress.json")


def _write_backlog(env, items: str) -> Path:
    path = env.root / "BACKLOG.md"
    path.write_text(f"## 🟠 Yüksek\n{items}\n## 🟡 Kullanıcı Eylemi Gereken\n", encoding="utf-8")
    return path


async def _run(env, bridge: FakeBridge, **kw):
    from backend.features.backlog_executor.runner import BacklogExecutorAgent

    kw.setdefault("auto_continue", 0)
    project = {"path": str(env.root), "id": "proj", "name": "proj", "metadata": "{}"}
    with patch(f"{_RUNNER}.project_get", new=AsyncMock(return_value=project)), \
         patch(f"{_RUNNER}.AgentLifecycleManager", return_value=env.lifecycle), \
         patch(f"{_RUNNER}.get_settings", return_value=env.settings), \
         patch(f"{_RUNNER}._progress_file_path", return_value=env.progress), \
         patch(f"{_RUNNER}.httpx.AsyncClient", side_effect=bridge.client):
        return await BacklogExecutorAgent().run("proj", **kw)


def _progress(env) -> dict:
    return json.loads(env.progress.read_text(encoding="utf-8"))


class TestRoutingInRun:

    async def test_rule_tag_and_run_reach_bridge_body_and_progress(self, env):
        _write_backlog(env,
            "- [ ] [STRUCT-1] dosyayı böl\n"
            "- [ ] [FEAT-2] [@opus/max] ağır iş\n"
            "- [ ] [FEAT-3] düz iş\n",
        )
        bridge = FakeBridge()
        result = await _run(env, bridge, parallel=1, model="opus5")

        assert result["completed"] == 3
        light = bridge.body("STRUCT-1")
        assert (light["model"], light["effort"], light["thinking"]) == (_SONNET, "high", True)
        tagged = bridge.body("FEAT-2")
        assert (tagged["model"], tagged["effort"], tagged["thinking"]) == (_OPUS, "max", True)
        assert "[@opus/max]" not in tagged["message"]          # etiket istemde yok
        plain = bridge.body("FEAT-3")
        assert plain["model"] == "claude-opus-5" and "effort" not in plain   # koşunun ayarı

        models = _progress(env)["item_models"]
        assert models["STRUCT-1"] == {
            "model": "sonnet55", "model_id": _SONNET, "model_source": "rule",
            "effort": "high", "effort_source": "rule", "rule": "mechanical-prefix",
            "model_requested": "sonnet",                     # kural aileyi anar → güncel sürüm
        }
        assert models["FEAT-2"]["model_requested"] == "opus" and models["FEAT-2"]["model"] == "opus55"
        assert models["FEAT-3"]["model_source"] == "run"

    async def test_heavy_item_starts_first_within_section(self, env):
        _write_backlog(env,
            "- [ ] [STRUCT-1] hafif\n"
            "- [ ] [FEAT-2] düz\n"
            "- [ ] [FEAT-3] şema değişikliği\n",
        )
        bridge = FakeBridge()
        await _run(env, bridge, parallel=1)
        assert bridge.order() == ["FEAT-3", "STRUCT-1", "FEAT-2"]

    async def test_force_overrides_everything(self, env):
        _write_backlog(env, "- [ ] [STRUCT-1] böl\n- [ ] [FEAT-2] [@sonnet/low] iş\n")
        bridge = FakeBridge()
        await _run(env, bridge, parallel=1, force_model="opus", force_effort="xhigh")
        for item_id in ("STRUCT-1", "FEAT-2"):
            body = bridge.body(item_id)
            assert (body["model"], body["effort"], body["thinking"]) == (_OPUS, "xhigh", True)
        progress = _progress(env)
        assert (progress["force_model"], progress["force_effort"]) == ("opus", "xhigh")
        assert progress["item_models"]["FEAT-2"]["model_source"] == "force"
        assert env.lifecycle.start_run.call_args.kwargs["metadata"]["force_model"] == "opus"

    async def test_invalid_force_model_does_not_start(self, env):
        _write_backlog(env, "- [ ] [FEAT-1] iş\n")
        bridge = FakeBridge()
        with pytest.raises(ValueError, match="force_model"):
            await _run(env, bridge, parallel=1, force_model="gpt5")
        assert bridge.calls == []

    async def test_escalation_logged_in_progress(self, env):
        _write_backlog(env, "- [ ] [STRUCT-1] böl (1/3 başarısız)\n")
        bridge = FakeBridge()
        await _run(env, bridge, parallel=1)
        assert bridge.body("STRUCT-1")["model"] == _OPUS
        record = _progress(env)["item_models"]["STRUCT-1"]
        assert (record["model_source"], record["escalated_from"]) == ("escalation", "sonnet55")

    async def test_trigger_hint_adds_prompt_line_but_item_runs(self, env):
        _write_backlog(env, "- [ ] [FEAT-1] **Tetikleyici:** anahtar gelince bağla\n")
        bridge = FakeBridge()
        result = await _run(env, bridge, parallel=1)
        assert result["completed"] == 1
        message = bridge.body("FEAT-1")["message"]
        assert "STATUS: blocked" in message and "Tetikleyici" in message.split("Kurallar:")[1]
        assert _progress(env)["trigger_hints"] == {"FEAT-1": "**Tetikleyici:**"}


class TestBlockedInRun:

    _BLOCKED = "Ön koşul yok: FEAT-9 bitmeden yapılamaz.\nSTATUS: blocked — FEAT-9 bitmedi"

    async def test_blocked_is_not_a_failure(self, env):
        backlog = _write_backlog(env, "- [ ] [FEAT-1] bağımlı iş\n- [ ] [FEAT-2] başka iş\n")
        bridge = FakeBridge({"FEAT-1": self._BLOCKED})
        result = await _run(env, bridge, parallel=1)

        assert (result["completed"], result["failed"], result["skipped"], result["blocked"]) == (1, 0, 1, 1)
        text = backlog.read_text(encoding="utf-8")
        assert "- [ ] [FEAT-1] bağımlı iş\n" in text and "başarısız" not in text   # sayaç artmadı
        assert "- [x] [FEAT-2]" in text
        comments = (env.root / "EXECUTORS_COMMENTS.md").read_text(encoding="utf-8")
        assert "- [FEAT-1] ENGELLİ: FEAT-9 bitmedi" in comments
        progress = _progress(env)
        assert progress["blocked"] == 1
        assert progress["blocked_items"] == [{"item": "FEAT-1", "reason": "FEAT-9 bitmedi"}]
        assert progress["status"] == "completed"

    async def test_blocked_not_reselected_in_same_chain(self, env):
        _write_backlog(env, "- [ ] [FEAT-1] bağımlı iş\n")
        bridge = FakeBridge({"FEAT-1": self._BLOCKED})
        result = await _run(env, bridge, parallel=1, auto_continue=2)
        assert bridge.order() == ["FEAT-1"]
        assert result["chain"]["auto_continues"] == 0


# ─────────────────────────────────────────────────────────────────────────────
# Worktree modu — yalnız executor dosyalarıyla kirli ana checkout
# ─────────────────────────────────────────────────────────────────────────────

def _git(path: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    return res.stdout


def _init_repo(root: Path) -> None:
    _git(root, "init", "-q", "-b", "develop")
    _git(root, "config", "user.email", "exec@test")
    _git(root, "config", "user.name", "exec-test")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "EXECUTORS_COMMENTS.md").write_text("# Notlar\n", encoding="utf-8")
    (root / "app.txt").write_text("a\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")


class TestDirtyOwnFiles:

    async def test_settler_commits_only_own_files(self, env):
        from backend.features.backlog_executor._dirty_checkout import OwnFilesSettler
        from backend.features.backlog_executor._git import GitClient

        backlog = _write_backlog(env, "- [ ] [A-1] iş\n")
        _init_repo(env.root)
        backlog.write_text(backlog.read_text(encoding="utf-8") + "- [ ] [A-2] yeni\n", encoding="utf-8")
        (env.root / "EXECUTORS_COMMENTS.md").write_text("# Notlar\n- [A-1] not\n", encoding="utf-8")
        settler = OwnFilesSettler(GitClient(), backlog)

        remaining = await settler.settle(env.root, "develop", {"BACKLOG.md", "EXECUTORS_COMMENTS.md"})
        assert remaining == set()
        assert _git(env.root, "log", "-1", "--format=%s").startswith("chore(executor): koşu öncesi")

    async def test_settler_leaves_foreign_dirt(self, env):
        from backend.features.backlog_executor._dirty_checkout import OwnFilesSettler
        from backend.features.backlog_executor._git import GitClient

        backlog = _write_backlog(env, "- [ ] [A-1] iş\n")
        _init_repo(env.root)
        backlog.write_text(backlog.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        (env.root / "app.txt").write_text("kirli\n", encoding="utf-8")
        head = _git(env.root, "rev-parse", "HEAD")

        remaining = await OwnFilesSettler(GitClient(), backlog).settle(env.root, "develop", {"BACKLOG.md", "app.txt"})
        assert remaining == {"BACKLOG.md", "app.txt"}
        assert _git(env.root, "rev-parse", "HEAD") == head      # hiçbir şey commit'lenmedi

    async def test_worktree_run_proceeds_when_only_own_files_dirty(self, env):
        backlog = _write_backlog(env, "- [ ] [A-1] iş\n")
        _init_repo(env.root)
        (env.root / "EXECUTORS_COMMENTS.md").write_text("# Notlar\n- [X-1] eski not\n", encoding="utf-8")
        backlog.write_text(backlog.read_text(encoding="utf-8").replace("iş\n", "iş (1/3 başarısız)\n"), encoding="utf-8")
        bridge = FakeBridge()

        result = await _run(env, bridge, parallel=2)

        assert result["completed"] == 1 and result.get("worktree_mode") is True
        subjects = _git(env.root, "log", "--format=%s").splitlines()
        assert any(s.startswith("chore(executor): koşu öncesi defter değişiklikleri") for s in subjects)
        assert _git(env.root, "status", "--porcelain", "--untracked-files=no") == ""

    async def test_worktree_run_still_refuses_foreign_dirt(self, env, _no_real_messenger_sends):
        from backend.features.backlog_executor._worktrees import WorktreeModeError

        _write_backlog(env, "- [ ] [A-1] iş\n")
        _init_repo(env.root)
        (env.root / "app.txt").write_text("kirli\n", encoding="utf-8")
        (env.root / "EXECUTORS_COMMENTS.md").write_text("# Notlar\n- not\n", encoding="utf-8")
        bridge = FakeBridge()

        with pytest.raises(WorktreeModeError, match="temiz değil"):
            await _run(env, bridge, parallel=2)
        assert bridge.calls == []
