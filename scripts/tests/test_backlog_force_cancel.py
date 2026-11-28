"""EXEC-FORCE-CANCEL-1 — zorla durdurma: durum kaydı, akış, sayaç koruması, ağaç koruması, iki onay."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.backlog_executor._force_cancel import ForceCanceller, executor_sessions
from backend.guards.state.backlog_runs import BacklogRunState


@pytest.fixture(autouse=True)
def _clean_flags():
    from backend.guards.runtime_state import clear_backlog_cancel
    yield
    for pid in ("p", "proj-001"):
        clear_backlog_cancel(pid)


def test_state_force_flag_and_task_registry():
    state = BacklogRunState()
    state.request_force_cancel("p")
    assert state.is_cancel_requested("p") and state.is_force_cancel_requested("p")
    state.clear_cancel("p")
    assert not state.is_cancel_requested("p") and not state.is_force_cancel_requested("p")
    task = object()
    state.register_task("p", task)
    assert state.tasks("p") == [task]
    state.unregister_task("p", task)
    assert state.tasks("p") == []


def test_executor_sessions_from_progress():
    progress = {"run_id": "abcd1234ef", "in_progress": ["A-001", "B-002"]}
    assert executor_sessions(progress) == ["executor_A-001", "executor_B-002", "executor_merge_abcd1234", "executor_notes_abcd1234"]
    assert executor_sessions({}) == []


class _Git:
    def __init__(self):
        self.calls = []

    async def run(self, root, *args, **_kw):
        self.calls.append(args)
        return MagicMock(ok=True, tail=lambda: "")


@pytest.mark.asyncio
async def test_force_cancel_kills_sessions_cancels_task_and_cleans_up(tmp_path):
    from backend.guards.runtime_state import is_backlog_force_cancel_requested, register_backlog_task, unregister_backlog_task

    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "MERGE_HEAD").write_text("x")
    (tmp_path / "BACKLOG.md").write_text("- [~] A-001 yarım\n", encoding="utf-8")
    written = {}
    killed_reasons = {"executor_A-001": "sigterm_sent", "executor_merge_abcd1234": "no_active_session", "executor_notes_abcd1234": "no_active_session"}

    async def long_run():
        await asyncio.sleep(3600)

    task = asyncio.create_task(long_run())
    register_backlog_task("p", task)
    git = _Git()
    canceller = ForceCanceller(
        bridge_cancel=AsyncMock(side_effect=lambda s: killed_reasons[s]),
        read_progress=lambda pid: {"run_id": "abcd1234ef", "in_progress": ["A-001"], "status": "running"},
        write_progress=lambda pid, data: written.update(data),
        project_root=AsyncMock(return_value=tmp_path),
        mark_runs_cancelled=AsyncMock(return_value=1),
        reset_stranded=lambda path: 1,
        git=git,
    )
    try:
        report = await canceller.cancel("p")
    finally:
        unregister_backlog_task("p", task)

    assert task.cancelled()
    assert is_backlog_force_cancel_requested("p")
    assert report.sessions_killed == ["executor_A-001"]
    assert report.tasks_cancelled == 1 and report.items_reset == 1 and report.runs_marked == 1
    assert report.merge_aborted and ("merge", "--abort") in git.calls
    assert written["status"] == "cancelled" and written["force_cancelled"] is True and written["in_progress"] == []
    assert report.running and report.problems == []


def _canceller(progress: dict, written: dict, tmp_path) -> ForceCanceller:
    return ForceCanceller(
        bridge_cancel=AsyncMock(return_value="no_active_session"),
        read_progress=lambda pid: progress,
        write_progress=lambda pid, data: written.update(json.loads(json.dumps(data))),
        project_root=AsyncMock(return_value=tmp_path),
        mark_runs_cancelled=AsyncMock(return_value=1),
        reset_stranded=lambda path: 0,
        git=_Git(),
    )


@pytest.mark.asyncio
async def test_force_cancel_closes_running_chain(tmp_path):
    """EXEC-FORCE-CANCEL-CHAIN-1: koşu 'cancelled' olurken zincir de 'stopped/cancelled' kapanır."""
    from backend.features.backlog_executor._auto_continue import AutoContinueChain, AutoContinueConfig, ChainRound

    rounds: list[ChainRound] = []
    chain_record: dict = {}

    async def run_round(chain_round: ChainRound) -> dict:
        rounds.append(chain_round)
        chain_record.update(chain_round.progress_fields()["chain"])
        await asyncio.sleep(3600)
        return {"completed": 1}

    reporter = MagicMock(continuing=AsyncMock(), stopped=AsyncMock())
    chain = AutoContinueChain(
        config=AutoContinueConfig(max_continues=3), run_round=run_round,
        open_item_ids=AsyncMock(return_value=["A-002"]), cancel_requested=lambda: False, reporter=reporter,
    )
    from backend.guards.runtime_state import register_backlog_task, unregister_backlog_task

    task = asyncio.create_task(chain.run())
    await asyncio.sleep(0)
    register_backlog_task("p", task)
    progress = {"run_id": "abcd1234ef", "in_progress": ["A-001"], "status": "running", "chain": chain_record}
    written: dict = {}
    try:
        await _canceller(progress, written, tmp_path).cancel("p")
    finally:
        unregister_backlog_task("p", task)

    assert task.cancelled()
    assert len(rounds) == 1  # otomatik devam yeni koşu başlatmadı
    reporter.continuing.assert_not_awaited()
    assert written["status"] == "cancelled"
    assert written["chain"]["status"] != "running"
    assert written["chain"]["status"] == "stopped" and written["chain"]["stop"] == "cancelled"
    assert written["chain"]["detail"]
    assert written["chain"]["id"] == chain_record["id"] and written["chain"]["run"] == 1


@pytest.mark.asyncio
async def test_force_cancel_without_chain_leaves_progress_shape_unchanged(tmp_path):
    progress = {"run_id": "abcd1234ef", "in_progress": ["A-001"], "status": "running"}
    written: dict = {}
    await _canceller(progress, written, tmp_path).cancel("p")
    assert "chain" not in written
    assert written == {"run_id": "abcd1234ef", "in_progress": [], "status": "cancelled",
                       "force_cancelled": True, "merging": None}


@pytest.mark.asyncio
async def test_force_cancel_keeps_an_already_stopped_chain_reason(tmp_path):
    chain = {"id": "c1", "status": "stopped", "stop": "no_items", "detail": ""}
    written: dict = {}
    await _canceller({"run_id": "abcd1234ef", "status": "running", "chain": dict(chain)}, written, tmp_path).cancel("p")
    assert written["chain"] == chain


@pytest.mark.asyncio
async def test_record_failure_is_skipped_under_force_cancel(tmp_path):
    from backend.features.backlog_executor.runner import BacklogExecutorAgent
    from backend.guards.runtime_state import request_backlog_force_cancel

    request_backlog_force_cancel("p")
    parser = MagicMock()
    progress = MagicMock()
    progress.snapshot.return_value = {"project_id": "p"}
    progress.bump = AsyncMock()
    await BacklogExecutorAgent()._record_failure({"item_id": "A-001"}, tmp_path / "BACKLOG.md", parser, asyncio.Lock(), progress)
    parser.mark_failed.assert_not_called()
    progress.bump.assert_not_awaited()


@pytest.mark.asyncio
async def test_preserved_run_dir_survives_stale_cleanup(tmp_path):
    from backend.features.backlog_executor._worktrees import PRESERVE_MARKER, WorktreeLayout, WorktreePool

    main = tmp_path / "main"
    main.mkdir()
    old = WorktreeLayout(main, "develop", "p", "aaaaaaaa11", 1)
    old.slot_path(1).mkdir(parents=True)
    git = MagicMock()
    git.run = AsyncMock(return_value=MagicMock(ok=True))
    hook = MagicMock()
    hook.run = AsyncMock(return_value=MagicMock(ok=True))
    await WorktreePool(git, old, hook).preserve("zorla iptal")
    marker = json.loads((old.run_dir / PRESERVE_MARKER).read_text(encoding="utf-8"))
    assert marker["reason"] == "zorla iptal" and marker["slots"] == [str(old.slot_path(1))]

    new = WorktreeLayout(main, "develop", "p", "bbbbbbbb22", 1)
    await WorktreePool(git, new, hook).cleanup_stale()
    assert old.slot_path(1).exists()  # korundu


# ── İki onay ──────────────────────────────────────────────────────────

def _messenger():
    m = MagicMock()
    m.send_text = AsyncMock()
    m.send_buttons = AsyncMock()
    return m


@pytest.fixture
def menu_env():
    from backend.features import menu, menu_backlog_force_cancel as fc

    m = _messenger()
    canceller = MagicMock()
    canceller.cancel = AsyncMock(return_value=MagicMock(sessions_killed=["x"], tasks_cancelled=1, items_reset=2, merge_aborted=False, running=True, problems=[]))
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch.object(fc, "_get_messenger", return_value=m), \
         patch("backend.features.backlog_executor._force_cancel.create_force_canceller", return_value=canceller), \
         patch("backend.guards.runtime_state.get_active_backlog_project_ids", return_value=["proj-a"]):
        yield menu, m, canceller


@pytest.mark.asyncio
async def test_two_confirmations_then_force_cancel(menu_env):
    from backend.guards.commands import registry

    menu, m, canceller = menu_env
    session = {"lang": "tr"}
    await registry.get("/force-cancel").execute("u1", "", session)
    assert [b["id"] for b in m.send_buttons.await_args.args[2]] == ["forcecancel_ok1_proj-a", "forcecancel_no"]
    await menu.handle_menu_reply("u1", "forcecancel_ok1_proj-a", session)
    canceller.cancel.assert_not_awaited()  # tek onay yetmez
    assert [b["id"] for b in m.send_buttons.await_args.args[2]] == ["forcecancel_ok2_proj-a", "forcecancel_no"]
    await menu.handle_menu_reply("u1", "forcecancel_ok2_proj-a", session)
    canceller.cancel.assert_awaited_once_with("proj-a")


@pytest.mark.asyncio
async def test_skipping_first_confirmation_does_nothing(menu_env):
    menu, m, canceller = menu_env
    await menu.handle_menu_reply("u1", "forcecancel_ok2_proj-a", {"lang": "tr"})
    canceller.cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_second_confirmation_does_nothing(menu_env):
    from backend.guards.commands import registry
    from backend.features.menu_backlog_force_cancel import PENDING_KEY, STEP_TTL_S

    menu, m, canceller = menu_env
    session = {"lang": "tr"}
    await registry.get("/force-cancel").execute("u1", "", session)
    await menu.handle_menu_reply("u1", "forcecancel_ok1_proj-a", session)
    session[PENDING_KEY]["at"] = time.time() - STEP_TTL_S - 1
    await menu.handle_menu_reply("u1", "forcecancel_ok2_proj-a", session)
    canceller.cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_keeps_running(menu_env):
    from backend.guards.commands import registry

    menu, m, canceller = menu_env
    session = {"lang": "tr"}
    await registry.get("/force-cancel").execute("u1", "", session)
    await menu.handle_menu_reply("u1", "forcecancel_no", session)
    canceller.cancel.assert_not_awaited()
    assert "devam ediyor" in m.send_text.await_args.args[1]


def test_telegram_name_is_force_cancel():
    from backend.services.telegram_command_sync import _to_tg_name

    assert _to_tg_name("/force-cancel") == "force_cancel"
