"""SEC-SKILL-P16A-017 — kill-switch kabul edilmiş ama başlamamış job'ları da durdurur.

`/cc-off` / idle auto-close yalnız kapı bayrağını indirir; kuyruktaki job yuva
boşalınca kapıyı yeniden denetlemeden Bridge'e gidiyordu. Artık `JobRunner.claim()`
(ortak chat + backlog_run giriş kapısı) ve chat'in kilit-sonrası denetimi kapıya bakar.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def _reset_gate_and_limiter():
    from backend.features.remote_cc.concurrency import reset_remote_cc_chat_limiter
    from backend.guards.runtime_state import set_remote_cc_gate_open

    set_remote_cc_gate_open(False)
    reset_remote_cc_chat_limiter()
    yield
    set_remote_cc_gate_open(False)
    reset_remote_cc_chat_limiter()


@pytest.fixture(autouse=True)
def _no_real_side_effects():
    with patch("backend.store.message_logger.log_inbound"), \
         patch("backend.store.message_logger.log_outbound"), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger",
             MagicMock(return_value=MagicMock(send_text=AsyncMock())),
         ):
        yield


@pytest.mark.asyncio
async def test_claim_closed_gate_cancels_queued_job_and_does_not_mark_running():
    from backend.routers.remote_cc._job_runner import GATE_CLOSED_ERROR, JobRunner

    cancel_mock = AsyncMock(return_value=True)
    running_mock = AsyncMock(return_value=True)
    with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_cancel_if_queued", cancel_mock), \
         patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_mark_running", running_mock):
        assert await JobRunner("t").claim("job-1") is False

    running_mock.assert_not_awaited()
    cancel_mock.assert_awaited_once()
    assert cancel_mock.await_args.args == ("job-1",)
    assert json.loads(cancel_mock.await_args.kwargs["result"]) == {"error": GATE_CLOSED_ERROR}


@pytest.mark.asyncio
async def test_claim_open_gate_still_claims():
    from backend.guards.runtime_state import set_remote_cc_gate_open
    from backend.routers.remote_cc._job_runner import JobRunner

    set_remote_cc_gate_open(True)
    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_mark_running",
        AsyncMock(return_value=True),
    ):
        assert await JobRunner("t").claim("job-1") is True


@pytest.mark.asyncio
async def test_queued_second_job_does_not_reach_bridge_after_close():
    """Regresyon: concurrent=1, iki iş, ilk iş koşarken close() → ikinci iş Bridge'e gitmemeli."""
    from backend.features.remote_cc.concurrency import RemoteCcChatLimiter
    from backend.features.remote_cc.service import RemoteCcGateService
    from backend.guards.runtime_state import set_remote_cc_gate_open
    from backend.routers.remote_cc import _chat_job

    set_remote_cc_gate_open(True)
    service = RemoteCcGateService()
    limiter = RemoteCcChatLimiter(max_concurrent=1, max_queued=4)
    limiter.admit()
    limiter.admit()

    release_first = asyncio.Event()
    bridge_calls: list[str] = []

    async def fake_query_bridge(session_id, *args, **kwargs):
        bridge_calls.append(session_id)
        await release_first.wait()
        return {"answer": "ok"}

    cancel_mock = AsyncMock(return_value=True)
    with patch.object(_chat_job, "get_remote_cc_chat_limiter", return_value=limiter), \
         patch.object(_chat_job, "_query_bridge", fake_query_bridge), \
         patch.object(_chat_job, "fire_job_callback", AsyncMock()), \
         patch.object(_chat_job, "_notify_owner_job_finished", AsyncMock()), \
         patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_mark_running", AsyncMock(return_value=True)), \
         patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock()), \
         patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_cancel_if_queued", cancel_mock):
        first = asyncio.create_task(_chat_job._run_chat_job("job-a", "sess-a", "c", "a", "m", "/root"))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(_chat_job._run_chat_job("job-b", "sess-b", "c", "b", "m", "/root"))
        await asyncio.sleep(0.05)

        service.close()
        release_first.set()
        await asyncio.gather(first, second)

    assert bridge_calls == ["sess-a"]
    cancel_mock.assert_awaited_once()
    assert cancel_mock.await_args.args == ("job-b",)


@pytest.mark.asyncio
async def test_chat_job_gate_closed_while_waiting_for_lock_skips_bridge():
    from backend.guards.runtime_state import set_remote_cc_gate_open
    from backend.routers.remote_cc import _chat_job
    from backend.routers.remote_cc._job_runner import GATE_CLOSED_ERROR

    set_remote_cc_gate_open(True)

    async def acquire_then_close():
        set_remote_cc_gate_open(False)  # kilit beklenirken /cc-off

    fake_lock = MagicMock()
    fake_lock.acquire = AsyncMock(side_effect=acquire_then_close)
    fake_lock.release = MagicMock()
    query_mock = AsyncMock(return_value={"answer": "x"})
    update_mock = AsyncMock()

    with patch.object(_chat_job, "_query_bridge", query_mock), \
         patch.object(_chat_job, "fire_job_callback", AsyncMock()), \
         patch.object(_chat_job, "_notify_owner_job_finished", AsyncMock()), \
         patch("backend.guards.session_mgr.lock", return_value=fake_lock), \
         patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_mark_running", AsyncMock(return_value=True)), \
         patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock):
        await _chat_job._execute_chat_job("job-l", "sess-l", "c", "l", "m", "/root")

    query_mock.assert_not_awaited()
    fake_lock.release.assert_called_once()
    assert update_mock.await_args.args == ("job-l", "cancelled")
    assert json.loads(update_mock.await_args.kwargs["result"]) == {"error": GATE_CLOSED_ERROR}
