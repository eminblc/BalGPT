"""RCC-JOBCANCEL-1 — `POST /remote-cc/jobs/{id}/cancel` testleri.

Kapsam: `_cancel_bridge_session` (mock httpx.AsyncClient, `test_remote_cc_chat.py`
ile aynı `_FakeAsyncClient` deseni), `RemoteCcJobCancelService.cancel()` (queued
→ atomik cancelled, terminal → idempotent already_terminal, running/chat →
Bridge dallanması, running/backlog_run → cooperative dallanması, legacy NULL
conversation_id/project_id, bilinmeyen job_type), `_require_jobs_cancel` scope
guard'ı ve `cancel_job` route handler'ı (404 sahiplik, yanıt şeması).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException


# ══════════════════════════════════════════════════════════════════
# _cancel_bridge_session — mock httpx.AsyncClient
# ══════════════════════════════════════════════════════════════════

class _FakeResponse:
    def __init__(self, json_data):
        self._json = json_data

    def raise_for_status(self):
        return None

    def json(self):
        return self._json


class _FakeAsyncClient:
    def __init__(self, calls, response):
        self._calls = calls
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, headers=None, json=None):
        self._calls.append({"url": url, "headers": headers, "json": json})
        return self._response


def _fake_settings():
    from types import SimpleNamespace
    return SimpleNamespace(
        bridge_client_timeout=7200,
        bridge_cancel_timeout=10,
        claude_bridge_url="http://localhost:8013",
        api_key=SimpleNamespace(get_secret_value=lambda: "k"),
    )


@pytest.mark.asyncio
async def test_cancel_bridge_session_posts_session_id_and_returns_reason():
    from backend.features.remote_cc import job_cancel

    calls = []
    fake_client = _FakeAsyncClient(calls, _FakeResponse({"ok": True, "reason": "process_killed"}))

    with patch.object(job_cancel, "settings", _fake_settings()), \
         patch("backend.features.remote_cc.job_cancel.httpx.AsyncClient", return_value=fake_client):
        reason = await job_cancel._cancel_bridge_session("remote_cc_dev_c1")

    assert reason == "process_killed"
    assert calls[0]["url"] == "http://localhost:8013/cancel"
    assert calls[0]["json"] == {"session_id": "remote_cc_dev_c1"}
    assert calls[0]["headers"]["X-Api-Key"] == "k"


@pytest.mark.asyncio
async def test_cancel_bridge_session_returns_no_active_session_reason():
    from backend.features.remote_cc import job_cancel

    fake_client = _FakeAsyncClient([], _FakeResponse({"ok": False, "reason": "no_active_session"}))

    with patch.object(job_cancel, "settings", _fake_settings()), \
         patch("backend.features.remote_cc.job_cancel.httpx.AsyncClient", return_value=fake_client):
        reason = await job_cancel._cancel_bridge_session("remote_cc_dev_c1")

    assert reason == "no_active_session"


@pytest.mark.asyncio
async def test_cancel_bridge_session_swallows_transport_errors():
    """AUDIT-002: Bridge'e ulaşılamazsa istisna sızmaz, bridge_unreachable sentinel'i döner."""
    from backend.features.remote_cc import job_cancel

    class _BoomClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def post(self, *a, **kw):
            raise ConnectionError("boom")

    with patch.object(job_cancel, "settings", _fake_settings()), \
         patch("backend.features.remote_cc.job_cancel.httpx.AsyncClient", return_value=_BoomClient()):
        reason = await job_cancel._cancel_bridge_session("remote_cc_dev_c1")

    assert reason == "bridge_unreachable"


@pytest.mark.asyncio
async def test_cancel_bridge_session_uses_short_cancel_timeout():
    """AUDIT-002: uzun bridge_client_timeout değil, kısa bridge_cancel_timeout kullanılır."""
    from backend.features.remote_cc import job_cancel

    seen = {}

    def _client_factory(*a, timeout=None, **kw):
        seen["timeout"] = timeout
        return _FakeAsyncClient([], _FakeResponse({"ok": True, "reason": "process_killed"}))

    with patch.object(job_cancel, "settings", _fake_settings()), \
         patch("backend.features.remote_cc.job_cancel.httpx.AsyncClient", _client_factory):
        await job_cancel._cancel_bridge_session("remote_cc_dev_c1")

    assert seen["timeout"] == 10.0


# ══════════════════════════════════════════════════════════════════
# RemoteCcJobCancelService.cancel — job_type dallanması
# ══════════════════════════════════════════════════════════════════

def _repo_mock(get_side_effect=None, get_return=None, cancel_if_queued_return=True):
    repo = MagicMock()
    if get_side_effect is not None:
        repo.remote_cc_job_get = AsyncMock(side_effect=get_side_effect)
    else:
        repo.remote_cc_job_get = AsyncMock(return_value=get_return)
    repo.remote_cc_job_cancel_if_queued = AsyncMock(return_value=cancel_if_queued_return)
    return repo


@pytest.mark.asyncio
async def test_cancel_returns_none_when_job_not_found_or_not_owned():
    from backend.features.remote_cc.job_cancel import RemoteCcJobCancelService

    repo = _repo_mock(get_return=None)
    with patch("backend.store.repositories.remote_cc_job_repo", repo):
        outcome = await RemoteCcJobCancelService().cancel("missing", client_id="dev-machine")

    assert outcome is None


@pytest.mark.asyncio
async def test_cancel_queued_job_atomically_cancelled_and_marks_runtime_state():
    from backend.features.remote_cc.job_cancel import RemoteCcJobCancelService

    repo = _repo_mock(get_return={"id": "j1", "job_type": "chat", "status": "queued"})
    mark_mock = MagicMock()
    with patch("backend.store.repositories.remote_cc_job_repo", repo), \
         patch("backend.guards.runtime_state.mark_remote_cc_job_cancelled", mark_mock):
        outcome = await RemoteCcJobCancelService().cancel("j1", client_id="dev-machine")

    assert outcome.job_type == "chat"
    assert outcome.status == "cancelled"
    assert outcome.cancel == "cancelled"
    assert outcome.detail is None
    mark_mock.assert_called_once_with("j1")
    repo.remote_cc_job_cancel_if_queued.assert_awaited_once()


@pytest.mark.parametrize("terminal_status", ["done", "failed", "cancelled"])
@pytest.mark.asyncio
async def test_cancel_terminal_job_is_idempotent(terminal_status):
    from backend.features.remote_cc.job_cancel import RemoteCcJobCancelService

    repo = _repo_mock(get_return={"id": "j1", "job_type": "chat", "status": terminal_status})
    with patch("backend.store.repositories.remote_cc_job_repo", repo):
        outcome = await RemoteCcJobCancelService().cancel("j1", client_id="dev-machine")

    assert outcome.status == terminal_status
    assert outcome.cancel == "already_terminal"
    repo.remote_cc_job_cancel_if_queued.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_queued_race_lost_falls_through_to_running_branch():
    """cancel_if_queued False dönerse (yarış kaybedildi) taze durum okunup devam edilir."""
    from backend.features.remote_cc.job_cancel import RemoteCcJobCancelService

    repo = _repo_mock(
        get_side_effect=[
            {"id": "j1", "job_type": "backlog_run", "status": "queued", "project_id": "proj-1"},
            {"id": "j1", "job_type": "backlog_run", "status": "running", "project_id": "proj-1"},
        ],
        cancel_if_queued_return=False,
    )
    with patch("backend.store.repositories.remote_cc_job_repo", repo), \
         patch("backend.guards.runtime_state.request_backlog_cancel") as req_mock:
        outcome = await RemoteCcJobCancelService().cancel("j1", client_id="dev-machine")

    assert outcome.status == "running"
    assert outcome.cancel == "cancel_requested"
    req_mock.assert_called_once_with("proj-1")


@pytest.mark.asyncio
async def test_cancel_running_chat_job_signals_bridge_and_returns_cancel_requested():
    from backend.features.remote_cc.job_cancel import RemoteCcJobCancelService

    repo = _repo_mock(
        get_return={"id": "j1", "job_type": "chat", "status": "running", "conversation_id": "conv-1"},
    )
    with patch("backend.store.repositories.remote_cc_job_repo", repo), \
         patch(
             "backend.features.remote_cc.job_cancel._cancel_bridge_session",
             AsyncMock(return_value="process_killed"),
         ) as bridge_mock, \
         patch("backend.features.remote_cc.job_cancel.build_chat_session_id", return_value="remote_cc_dev_conv-1"):
        outcome = await RemoteCcJobCancelService().cancel("j1", client_id="dev-machine")

    assert outcome.job_type == "chat"
    assert outcome.status == "running"
    assert outcome.cancel == "cancel_requested"
    assert "process_killed" in outcome.detail
    bridge_mock.assert_awaited_once_with("remote_cc_dev_conv-1")


@pytest.mark.asyncio
async def test_cancel_running_chat_job_bridge_no_active_session_reports_already_terminal():
    from backend.features.remote_cc.job_cancel import RemoteCcJobCancelService

    repo = _repo_mock(
        get_side_effect=[
            {"id": "j1", "job_type": "chat", "status": "running", "conversation_id": "conv-1"},
            {"id": "j1", "job_type": "chat", "status": "done", "conversation_id": "conv-1"},
        ],
    )
    with patch("backend.store.repositories.remote_cc_job_repo", repo), \
         patch(
             "backend.features.remote_cc.job_cancel._cancel_bridge_session",
             AsyncMock(return_value="no_active_session"),
         ):
        outcome = await RemoteCcJobCancelService().cancel("j1", client_id="dev-machine")

    # Bridge'de aktif süreç yoktu — muhtemelen job tam bu sırada bitti; taze status okunur.
    assert outcome.status == "done"
    assert outcome.cancel == "already_terminal"


@pytest.mark.asyncio
async def test_cancel_running_chat_job_bridge_unreachable_reports_cancel_requested():
    """AUDIT-002: Bridge yanıt vermezse already_terminal DEĞİL, cancel_requested + detail dönülür."""
    from backend.features.remote_cc.job_cancel import RemoteCcJobCancelService

    repo = _repo_mock(
        get_return={"id": "j1", "job_type": "chat", "status": "running", "conversation_id": "conv-1"},
    )
    with patch("backend.store.repositories.remote_cc_job_repo", repo), \
         patch(
             "backend.features.remote_cc.job_cancel._cancel_bridge_session",
             AsyncMock(return_value="bridge_unreachable"),
         ):
        outcome = await RemoteCcJobCancelService().cancel("j1", client_id="dev-machine")

    assert outcome.job_type == "chat"
    assert outcome.status == "running"
    assert outcome.cancel == "cancel_requested"
    assert outcome.detail == "bridge_unreachable"
    # Taze status okuması yapılmaz — job hâlâ koşuyor kabul edilir.
    assert repo.remote_cc_job_get.await_count == 1


@pytest.mark.asyncio
async def test_cancel_running_chat_job_without_conversation_id_is_best_effort():
    """Bu özellikten önce oluşmuş chat job — conversation_id NULL, Bridge'e hiç gidilmez."""
    from backend.features.remote_cc.job_cancel import RemoteCcJobCancelService

    repo = _repo_mock(get_return={"id": "j1", "job_type": "chat", "status": "running", "conversation_id": None})
    with patch("backend.store.repositories.remote_cc_job_repo", repo), \
         patch("backend.features.remote_cc.job_cancel._cancel_bridge_session") as bridge_mock:
        outcome = await RemoteCcJobCancelService().cancel("j1", client_id="dev-machine")

    assert outcome.cancel == "cancel_requested"
    assert "conversation_id" in outcome.detail
    bridge_mock.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_running_backlog_run_job_requests_cooperative_cancel():
    from backend.features.remote_cc.job_cancel import RemoteCcJobCancelService

    repo = _repo_mock(
        get_return={"id": "j1", "job_type": "backlog_run", "status": "running", "project_id": "proj-1"},
    )
    with patch("backend.store.repositories.remote_cc_job_repo", repo), \
         patch("backend.guards.runtime_state.request_backlog_cancel") as req_mock:
        outcome = await RemoteCcJobCancelService().cancel("j1", client_id="dev-machine")

    assert outcome.job_type == "backlog_run"
    assert outcome.status == "running"
    assert outcome.cancel == "cancel_requested"
    req_mock.assert_called_once_with("proj-1")


@pytest.mark.asyncio
async def test_cancel_running_backlog_run_job_without_project_id_is_best_effort():
    from backend.features.remote_cc.job_cancel import RemoteCcJobCancelService

    repo = _repo_mock(
        get_return={"id": "j1", "job_type": "backlog_run", "status": "running", "project_id": None},
    )
    with patch("backend.store.repositories.remote_cc_job_repo", repo), \
         patch("backend.guards.runtime_state.request_backlog_cancel") as req_mock:
        outcome = await RemoteCcJobCancelService().cancel("j1", client_id="dev-machine")

    assert outcome.cancel == "cancel_requested"
    assert "project_id" in outcome.detail
    req_mock.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_unknown_job_type_reports_already_terminal_with_detail():
    from backend.features.remote_cc.job_cancel import RemoteCcJobCancelService

    repo = _repo_mock(get_return={"id": "j1", "job_type": "mystery_tool", "status": "running"})
    with patch("backend.store.repositories.remote_cc_job_repo", repo):
        outcome = await RemoteCcJobCancelService().cancel("j1", client_id="dev-machine")

    assert outcome.cancel == "already_terminal"
    assert "mystery_tool" in outcome.detail


# ══════════════════════════════════════════════════════════════════
# _require_jobs_cancel — jobs:cancel scope guard'ı
# ══════════════════════════════════════════════════════════════════

def _claims(scope=()):
    from backend.guards.remote_cc_auth import RemoteCcTokenClaims
    return RemoteCcTokenClaims(sub="dev-machine", scope=tuple(scope), jti="jti-1", iat=0, exp=0)


@pytest.mark.asyncio
async def test_require_jobs_cancel_rejects_missing_scope():
    from backend.routers.remote_cc._job_cancel import _require_jobs_cancel

    with pytest.raises(HTTPException) as exc_info:
        await _require_jobs_cancel(_claims(scope=["jobs:read"]))
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_require_jobs_cancel_accepts_granted_scope():
    from backend.routers.remote_cc._job_cancel import _require_jobs_cancel

    claims = _claims(scope=["jobs:read", "jobs:cancel"])
    result = await _require_jobs_cancel(claims)
    assert result is claims


def test_job_cancel_router_requires_jobs_cancel_dependency():
    from backend.routers.remote_cc import _job_cancel

    deps = [d.dependency for d in _job_cancel.router.dependencies]
    assert deps == [_job_cancel._require_jobs_cancel]


# ══════════════════════════════════════════════════════════════════
# POST /remote-cc/jobs/{id}/cancel — route handler
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_cancel_job_endpoint_404_when_outcome_none():
    from backend.routers.remote_cc import _job_cancel

    fake_service = MagicMock()
    fake_service.cancel = AsyncMock(return_value=None)
    with patch.object(_job_cancel, "get_remote_cc_job_cancel_service", return_value=fake_service):
        with pytest.raises(HTTPException) as exc_info:
            await _job_cancel.cancel_job("missing-id", claims=_claims(scope=["jobs:cancel"]))
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_cancel_job_endpoint_returns_fixed_schema():
    from backend.features.remote_cc.job_cancel import RemoteCcJobCancelOutcome
    from backend.routers.remote_cc import _job_cancel

    fake_service = MagicMock()
    fake_service.cancel = AsyncMock(
        return_value=RemoteCcJobCancelOutcome(
            job_type="chat", status="running", cancel="cancel_requested", detail="bridge_reason=process_killed",
        )
    )
    with patch.object(_job_cancel, "get_remote_cc_job_cancel_service", return_value=fake_service):
        result = await _job_cancel.cancel_job("j1", claims=_claims(scope=["jobs:cancel"]))

    assert result == {
        "job_id": "j1",
        "job_type": "chat",
        "status": "running",
        "cancel": "cancel_requested",
        "detail": "bridge_reason=process_killed",
    }
    fake_service.cancel.assert_awaited_once_with("j1", client_id="dev-machine")
