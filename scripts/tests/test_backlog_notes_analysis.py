"""EXEC-POSTRUN-NOTES-1 — koşu sonu executor notu analizi: sayım, oturum, kardeş gönderimi, kancanın koşulu, sihirbaz sorusu."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.backlog_executor._git import GitClient
from backend.features.backlog_executor._notes_analysis import (
    NotesAnalyst,
    NotesState,
    SiblingPublisher,
    build_notes_prompt,
    count_pending_notes,
    summary_lines,
)

NOTES = "# Executor notları\n\n> Önceki notlar işlendi.\n\n- [A-001] bir\n- [A-001] iki\n- [ABC-DEF] rakamsız\n  devam\n- [B-2] üç\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo_pair(tmp_path):
    """Çıplak uzak + klon (main izleniyor), bir commit'le eşit."""
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    clone = tmp_path / "docs"
    _git(tmp_path, "clone", "-q", str(remote), str(clone))
    for key, value in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        _git(clone, "config", key, value)
    (clone / "a.md").write_text("a\n")
    _git(clone, "add", "a.md")
    _git(clone, "commit", "-q", "-m", "ilk")
    _git(clone, "push", "-q", "-u", "origin", "main")
    return clone, remote


def _commit(clone: Path, name: str) -> None:
    (clone / name).write_text(name)
    _git(clone, "add", name)
    _git(clone, "commit", "-q", "-m", name)


def test_count_pending_notes(tmp_path):
    (tmp_path / "EXECUTORS_COMMENTS.md").write_text(NOTES, encoding="utf-8")
    assert count_pending_notes(tmp_path) == 3
    assert count_pending_notes(tmp_path / "yok") == 0


def test_prompt_and_summary():
    prompt = build_notes_prompt("abcd1234", 3)
    assert "executor-notes" in prompt and "Oturumsuz kip" in prompt and "STATUS: ok" in prompt
    answer = "uzun rapor…\nNOTLAR: 3\nKARAR: 1\nYENİ MADDE: 2\nGÜNCELLENEN: 0\nSTATUS: ok"
    assert summary_lines(answer) == ["NOTLAR: 3", "KARAR: 1", "YENİ MADDE: 2", "GÜNCELLENEN: 0"]


@pytest.mark.asyncio
async def test_no_notes_skips_session(tmp_path):
    call = AsyncMock()
    report = await NotesAnalyst(call, SiblingPublisher(GitClient())).run(tmp_path, [], "r1")
    assert report.state is NotesState.NO_NOTES
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_session_is_reported(tmp_path):
    (tmp_path / "EXECUTORS_COMMENTS.md").write_text(NOTES, encoding="utf-8")
    call = AsyncMock(return_value=(False, "bridge 500"))
    report = await NotesAnalyst(call, SiblingPublisher(GitClient())).run(tmp_path, [], "r1")
    assert report.state is NotesState.FAILED and report.notes == 3 and "bridge 500" in report.detail


@pytest.mark.asyncio
async def test_session_commits_in_sibling_are_pushed(tmp_path, repo_pair):
    clone, remote = repo_pair
    (tmp_path / "EXECUTORS_COMMENTS.md").write_text(NOTES, encoding="utf-8")

    async def call(subject, prompt, session_id, path):
        assert subject == "NOTES-r1" and session_id == "executor_notes_r1" and path == str(tmp_path)
        _commit(clone, "arsiv.md")  # oturum arşivi kardeşe commit'ledi
        return True, "NOTLAR: 3\nKARAR: 1\nYENİ MADDE: 0\nGÜNCELLENEN: 2\nSTATUS: ok"

    report = await NotesAnalyst(call, SiblingPublisher(GitClient())).run(tmp_path, [clone], "r1")
    assert report.state is NotesState.DONE and report.summary[0] == "NOTLAR: 3"
    assert report.siblings[0].pushed == 1
    assert _git(remote, "rev-parse", "main") == _git(clone, "rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_sibling_ahead_before_analysis_is_not_touched(tmp_path, repo_pair):
    clone, remote = repo_pair
    _commit(clone, "baskasinin.md")  # analizden önce gönderilmemiş commit (EXEC-CLOSING-1: dokunma)
    before_remote = _git(remote, "rev-parse", "main")
    (tmp_path / "EXECUTORS_COMMENTS.md").write_text(NOTES, encoding="utf-8")

    async def call(*_a):
        _commit(clone, "arsiv.md")
        return True, "STATUS: ok"

    report = await NotesAnalyst(call, SiblingPublisher(GitClient())).run(tmp_path, [clone], "r1")
    assert report.siblings[0].pushed == 0 and "eşit değil" in report.siblings[0].detail
    assert _git(remote, "rev-parse", "main") == before_remote


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_runner_hook_runs_only_on_clean_finish(cancel, tmp_path):
    from backend.features.backlog_executor.runner import BacklogExecutorAgent

    analyst = MagicMock()
    analyst.return_value.run = AsyncMock(return_value=SimpleNamespace(to_dict=lambda: {}, state=NotesState.NO_NOTES))
    settings = SimpleNamespace(resolved_projects_dir=tmp_path, backlog_notes_model="opus", backlog_notes_effort="high")
    result = {"run_id": "abcd1234ef", "total": 1, "completed": 1, "failed": 0, "skipped": 0}
    with patch("backend.features.backlog_executor._notes_analysis.NotesAnalyst", analyst), \
         patch("backend.features.backlog_executor._notes_analysis.NotesMessenger") as messenger, \
         patch("backend.features.backlog_executor.runner.get_settings", return_value=settings), \
         patch("backend.features.backlog_executor.runner.project_get", new=AsyncMock(return_value={"path": str(tmp_path), "name": "p"})), \
         patch.object(BacklogExecutorAgent, "_create_dispatcher", return_value=MagicMock()):
        messenger.return_value.report = AsyncMock()
        await BacklogExecutorAgent()._analyze_notes("p", result, dry_run=False, cancel_requested=cancel)
    assert analyst.return_value.run.await_count == (0 if cancel else 1)


# ── Sihirbaz ──────────────────────────────────────────────────────────

def _messenger():
    m = MagicMock()
    m.send_text = AsyncMock()
    m.send_buttons = AsyncMock()
    m.send_list = AsyncMock()
    return m


@pytest.mark.asyncio
async def test_wizard_asks_after_auto_continue_and_carries_choice():
    from backend.features import menu, menu_backlog_notes

    m = _messenger()
    session = {"lang": "tr", "_pending_parallel": {"cmd": "backlog", "params": {"project_id": "demo", "dry_run": False, "parallel": 2}}}
    trigger = AsyncMock()
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch.object(menu_backlog_notes, "_get_messenger", return_value=m), \
         patch.object(menu, "_trigger_backlog_executor", trigger), \
         patch("backend.config.get_settings", return_value=SimpleNamespace(backlog_auto_continue_max=3)):
        await menu.handle_menu_reply("u1", "backlogcont_0", session)
        trigger.assert_not_awaited()
        assert [b["id"] for b in m.send_buttons.await_args.args[2]] == ["backlognotes_yes", "backlognotes_no"]
        await menu.handle_menu_reply("u1", "backlognotes_yes", session)
    trigger.assert_awaited_once()
    assert session["_pending_parallel"]["params"]["analyze_comments"] is True


@pytest.mark.asyncio
async def test_wizard_dry_run_does_not_ask():
    from backend.features import menu, menu_backlog_notes

    m = _messenger()
    session = {"lang": "tr", "_pending_parallel": {"cmd": "backlog", "params": {"project_id": "demo", "dry_run": True}}}
    trigger = AsyncMock()
    with patch.object(menu_backlog_notes, "_get_messenger", return_value=m), patch.object(menu, "_trigger_backlog_executor", trigger):
        await menu_backlog_notes.ask_notes_analysis("u1", session)
    m.send_buttons.assert_not_awaited()
    trigger.assert_awaited_once()
    assert session["_pending_parallel"]["params"]["analyze_comments"] is False


def test_launched_line():
    from backend.features.menu_backlog_notes import launched_line

    assert "analiz edilecek" in launched_line({"analyze_comments": True}, "tr")
    assert launched_line({"dry_run": True}, "tr") is None
    assert launched_line({"analyze_comments": False}, "tr") is None


# ── EXEC-NOTES-MODEL-FAMILY-1: not analizi modeli ailenin güncel sürümü ──

@pytest.mark.parametrize("setting, expected", [
    ("opus", "claude-opus-5-5"),       # aile adı → güncel sürüm (eskiden claude-opus-4-8)
    ("sonnet", "claude-sonnet-5-5"),
    ("opus55", "claude-opus-5-5"),     # sabit sürüm aynen
    ("claude-opus-4-8", "claude-opus-4-8"),  # tam kimlik aynen (bilinçli eski model)
])
def test_notes_model_resolves_family_to_current(setting, expected):
    from backend.features.backlog_executor.runner import BacklogExecutorAgent

    settings = SimpleNamespace(backlog_notes_model=setting)
    project = {"path": "/x"}
    alias = BacklogExecutorAgent._notes_model(settings, project)
    plan = BacklogExecutorAgent._resolve_engine(project, None, alias, "high", True)
    assert plan.primary.model == expected
    assert plan.primary.effort == "high"


def test_notes_model_static_chat_alias_untouched():
    """`/model opus` (sohbet) bilinçli olarak eski sürümde kalır — genel takma ad değişmedi."""
    from backend.adapters.llm.model_catalog import _STATIC_ALIASES

    assert _STATIC_ALIASES["opus"] == "claude-opus-4-8"
