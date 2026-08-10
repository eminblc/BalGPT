"""RCC-3 — remote_cc_jobs repo + RemoteCcJobService + `/remote-cc/jobs*` testleri.

Kapsam: remote_cc_job_repo (create/update_status/get/list, tmp SQLite DB —
`test_agent_run_repo.py` ile aynı fixture deseni), RemoteCcJobService
(get/list_recent/wait_for_terminal — mock repo injected, `AgentLifecycleManager`
test deseniyle aynı, bkz. `test_orchestrator_core.py`), `_require_jobs_read`
scope guard'ı ve `/remote-cc/jobs*` route handler'ları.
"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException


# ══════════════════════════════════════════════════════════════════
# remote_cc_job_repo — tmp SQLite DB
# ══════════════════════════════════════════════════════════════════

@pytest.fixture
def tmp_db(tmp_path):
    """Her test için temiz geçici SQLite DB; init_db çalıştırılmış."""
    db_file = tmp_path / "test_remote_cc_jobs.db"
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store import sqlite_store
        sqlite_store.init_db()
        yield db_file


def _create_job(tmp_db, job_type="chat", **kwargs):
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import remote_cc_job_create
        return asyncio.run(remote_cc_job_create(job_type, **kwargs))


def test_job_create_returns_id(tmp_db):
    job_id = _create_job(tmp_db)
    assert isinstance(job_id, str)
    assert len(job_id) > 0


def test_job_create_initial_status_queued(tmp_db):
    job_id = _create_job(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import remote_cc_job_get
        job = asyncio.run(remote_cc_job_get(job_id))
    assert job["status"] == "queued"
    assert job["job_type"] == "chat"
    assert job["finished_at"] is None
    assert job["run_id"] is None


def test_job_update_status_running_no_finished_at(tmp_db):
    job_id = _create_job(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import (
            remote_cc_job_update_status, remote_cc_job_get,
        )
        asyncio.run(remote_cc_job_update_status(job_id, "running", run_id="run-1"))
        job = asyncio.run(remote_cc_job_get(job_id))
    assert job["status"] == "running"
    assert job["run_id"] == "run-1"
    assert job["finished_at"] is None


def test_job_update_status_done_sets_finished_at_and_result(tmp_db):
    job_id = _create_job(tmp_db)
    before = time.time()
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import (
            remote_cc_job_update_status, remote_cc_job_get,
        )
        asyncio.run(remote_cc_job_update_status(job_id, "done", result="ok"))
        job = asyncio.run(remote_cc_job_get(job_id))
    assert job["status"] == "done"
    assert job["result"] == "ok"
    assert job["finished_at"] is not None
    assert job["finished_at"] >= before


def test_job_update_status_failed_sets_finished_at(tmp_db):
    job_id = _create_job(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import (
            remote_cc_job_update_status, remote_cc_job_get,
        )
        asyncio.run(remote_cc_job_update_status(job_id, "failed", result="boom"))
        job = asyncio.run(remote_cc_job_get(job_id))
    assert job["status"] == "failed"
    assert job["result"] == "boom"
    assert job["finished_at"] is not None


def test_job_update_status_preserves_result_when_none(tmp_db):
    """result=None geçilirse mevcut değer değişmez (COALESCE)."""
    job_id = _create_job(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import (
            remote_cc_job_update_status, remote_cc_job_get,
        )
        asyncio.run(remote_cc_job_update_status(job_id, "running", result="partial"))
        asyncio.run(remote_cc_job_update_status(job_id, "running"))  # result=None
        job = asyncio.run(remote_cc_job_get(job_id))
    assert job["result"] == "partial"


def test_job_update_status_finished_at_refreshed_on_repeat_terminal_call(tmp_db):
    """Tekrar 'done' çağrısı finished_at'ı yeniler — agent_run_repo.completed_at ile aynı kural."""
    job_id = _create_job(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import (
            remote_cc_job_update_status, remote_cc_job_get,
        )
        asyncio.run(remote_cc_job_update_status(job_id, "done", result="first"))
        job1 = asyncio.run(remote_cc_job_get(job_id))
        time.sleep(0.01)
        asyncio.run(remote_cc_job_update_status(job_id, "done", result="second"))
        job2 = asyncio.run(remote_cc_job_get(job_id))
    assert job2["result"] == "second"
    assert job2["finished_at"] > job1["finished_at"]


def test_job_get_not_found(tmp_db):
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import remote_cc_job_get
        result = asyncio.run(remote_cc_job_get("nonexistent-job-id"))
    assert result is None


def test_job_list_newest_first_and_limit(tmp_db):
    _job1 = _create_job(tmp_db, job_type="chat")
    time.sleep(0.01)
    job2 = _create_job(tmp_db, job_type="tool")
    time.sleep(0.01)
    job3 = _create_job(tmp_db, job_type="chat")

    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import remote_cc_job_list
        jobs = asyncio.run(remote_cc_job_list(limit=2))

    assert len(jobs) == 2
    assert jobs[0]["id"] == job3
    assert jobs[1]["id"] == job2


def test_job_create_params_summary_and_run_id_stored(tmp_db):
    job_id = _create_job(
        tmp_db, job_type="tool", params_summary="project=demo prefix=SEC", run_id="run-42",
    )
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import remote_cc_job_get
        job = asyncio.run(remote_cc_job_get(job_id))
    assert job["params_summary"] == "project=demo prefix=SEC"
    assert job["run_id"] == "run-42"


# ══════════════════════════════════════════════════════════════════
# RemoteCcJobService — mock repo injected (AgentLifecycleManager deseni)
# ══════════════════════════════════════════════════════════════════

class TestRemoteCcJobService:

    def _make_service(self, mock_repo=None):
        from backend.features.remote_cc.job_service import RemoteCcJobService
        service = RemoteCcJobService()
        if mock_repo is not None:
            service._repo = mock_repo
        return service

    def _make_repo(self, get_side_effect=None, get_return=None, list_return=None):
        repo = MagicMock()
        if get_side_effect is not None:
            repo.remote_cc_job_get = AsyncMock(side_effect=get_side_effect)
        else:
            repo.remote_cc_job_get = AsyncMock(return_value=get_return)
        repo.remote_cc_job_list = AsyncMock(return_value=list_return or [])
        return repo

    def test_get_delegates_to_repo(self):
        repo = self._make_repo(get_return={"id": "j1", "status": "done"})
        service = self._make_service(mock_repo=repo)

        result = asyncio.run(service.get("j1"))

        assert result == {"id": "j1", "status": "done"}
        repo.remote_cc_job_get.assert_awaited_once_with("j1")

    def test_list_recent_delegates_to_repo(self):
        repo = self._make_repo(list_return=[{"id": "j1"}, {"id": "j2"}])
        service = self._make_service(mock_repo=repo)

        result = asyncio.run(service.list_recent(limit=5))

        assert result == [{"id": "j1"}, {"id": "j2"}]
        repo.remote_cc_job_list.assert_awaited_once_with(limit=5)

    def test_wait_for_terminal_returns_none_when_job_missing(self):
        repo = self._make_repo(get_return=None)
        service = self._make_service(mock_repo=repo)

        result = asyncio.run(service.wait_for_terminal("missing", 5.0))

        assert result is None

    def test_wait_for_terminal_returns_immediately_when_already_done(self):
        repo = self._make_repo(get_return={"id": "j1", "status": "done"})
        service = self._make_service(mock_repo=repo)

        result = asyncio.run(service.wait_for_terminal("j1", 10.0))

        assert result["status"] == "done"
        repo.remote_cc_job_get.assert_awaited_once()

    def test_wait_for_terminal_polls_until_done(self):
        """queued → running → done geçişini simüle eder; her adımda ayrı get() çağrısı."""
        from backend.features.remote_cc import job_service as job_service_mod

        repo = self._make_repo(get_side_effect=[
            {"id": "j1", "status": "queued"},
            {"id": "j1", "status": "running"},
            {"id": "j1", "status": "done"},
        ])
        service = self._make_service(mock_repo=repo)

        with patch.object(job_service_mod, "_POLL_INTERVAL_SECONDS", 0.01):
            result = asyncio.run(service.wait_for_terminal("j1", 5.0))

        assert result["status"] == "done"
        assert repo.remote_cc_job_get.await_count == 3

    def test_wait_for_terminal_returns_last_known_status_on_timeout(self):
        """wait_seconds dolunca terminal olmayan job dahi son bilinen haliyle döner."""
        from backend.features.remote_cc import job_service as job_service_mod

        repo = self._make_repo(get_return={"id": "j1", "status": "running"})
        service = self._make_service(mock_repo=repo)

        with patch.object(job_service_mod, "_POLL_INTERVAL_SECONDS", 0.01):
            result = asyncio.run(service.wait_for_terminal("j1", 0.03))

        assert result["status"] == "running"
        assert repo.remote_cc_job_get.await_count >= 1

    def test_wait_for_terminal_zero_wait_is_single_read(self):
        repo = self._make_repo(get_return={"id": "j1", "status": "queued"})
        service = self._make_service(mock_repo=repo)

        result = asyncio.run(service.wait_for_terminal("j1", 0.0))

        assert result["status"] == "queued"
        repo.remote_cc_job_get.assert_awaited_once()


# ══════════════════════════════════════════════════════════════════
# _require_jobs_read — jobs:read scope guard'ı
# ══════════════════════════════════════════════════════════════════

def _claims(scope=()):
    from backend.guards.remote_cc_auth import RemoteCcTokenClaims
    return RemoteCcTokenClaims(sub="dev-machine", scope=tuple(scope), jti="jti-1", iat=0, exp=0)


@pytest.mark.asyncio
async def test_require_jobs_read_rejects_missing_scope():
    from backend.routers.remote_cc._jobs import _require_jobs_read

    with pytest.raises(HTTPException) as exc_info:
        await _require_jobs_read(_claims(scope=["chat"]))
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_require_jobs_read_accepts_granted_scope():
    from backend.routers.remote_cc._jobs import _require_jobs_read

    claims = _claims(scope=["chat", "jobs:read"])
    result = await _require_jobs_read(claims)
    assert result is claims


def test_jobs_router_requires_jobs_read_dependency():
    from backend.routers.remote_cc import _jobs

    deps = [d.dependency for d in _jobs.router.dependencies]
    assert deps == [_jobs._require_jobs_read]


# ══════════════════════════════════════════════════════════════════
# GET /remote-cc/jobs/{id} + GET /remote-cc/jobs — route handler'ları
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_get_job_endpoint_404_when_not_found():
    from backend.routers.remote_cc import _jobs

    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(return_value=None)
    with patch.object(_jobs, "get_remote_cc_job_service", return_value=fake_service):
        with pytest.raises(HTTPException) as exc_info:
            await _jobs.get_job("missing-id", wait=0.0)
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_get_job_endpoint_returns_job_dict():
    from backend.routers.remote_cc import _jobs

    fake_job = {
        "id": "j1", "job_type": "chat", "status": "done", "params_summary": "",
        "result": "ok", "run_id": None, "created_at": 1.0, "finished_at": 2.0,
    }
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(return_value=fake_job)
    with patch.object(_jobs, "get_remote_cc_job_service", return_value=fake_service):
        result = await _jobs.get_job("j1", wait=0.0)
    assert result == fake_job
    fake_service.wait_for_terminal.assert_awaited_once_with("j1", 0.0)


@pytest.mark.asyncio
async def test_list_jobs_endpoint_wraps_in_jobs_key():
    from backend.routers.remote_cc import _jobs

    fake_service = MagicMock()
    fake_service.list_recent = AsyncMock(return_value=[{"id": "j1"}])
    with patch.object(_jobs, "get_remote_cc_job_service", return_value=fake_service):
        result = await _jobs.list_jobs(limit=20)
    assert result == {"jobs": [{"id": "j1"}]}
