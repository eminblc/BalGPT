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


def _seed_agent_run(tmp_db, run_id: str) -> str:
    """`agent_runs` içine gerçek bir üst kayıt ekler ve id'sini döndürür.

    BUG-DATA-4: `remote_cc_jobs.run_id → agent_runs(id)` foreign key'i artık
    uygulanıyor (`PRAGMA foreign_keys=ON`), bu yüzden uydurma bir run_id
    INSERT'i reddedilir. Üretimde de sıra aynıdır: job önce `run_id=NULL`
    oluşur, run başladıktan sonra gerçek id ile güncellenir.
    """
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store._connection import _conn
        with _conn() as con:
            con.execute(
                "INSERT INTO agent_runs (id, agent_type, session_id, created_at) "
                "VALUES (?,?,?,?)",
                (run_id, "test", "sess-test", time.time()),
            )
    return run_id


def _create_job(tmp_db, job_type="chat", **kwargs):
    if kwargs.get("run_id"):
        _seed_agent_run(tmp_db, kwargs["run_id"])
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
    _seed_agent_run(tmp_db, "run-1")  # BUG-DATA-4: FK'nin işaret ettiği üst kayıt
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

        result = asyncio.run(service.get("j1", client_id="dev-machine"))

        assert result == {"id": "j1", "status": "done"}
        repo.remote_cc_job_get.assert_awaited_once_with("j1", client_id="dev-machine")

    def test_list_recent_delegates_to_repo(self):
        repo = self._make_repo(list_return=[{"id": "j1"}, {"id": "j2"}])
        service = self._make_service(mock_repo=repo)

        result = asyncio.run(service.list_recent(limit=5, client_id="dev-machine"))

        assert result == [{"id": "j1"}, {"id": "j2"}]
        repo.remote_cc_job_list.assert_awaited_once_with(limit=5, client_id="dev-machine")

    def test_wait_for_terminal_passes_client_id_to_repo(self):
        """RCC-JOBOWN-1 — sahiplik filtresi SQL'e kadar iner."""
        repo = self._make_repo(get_return={"id": "j1", "status": "done"})
        service = self._make_service(mock_repo=repo)

        asyncio.run(service.wait_for_terminal("j1", 0.0, client_id="mcp"))

        repo.remote_cc_job_get.assert_awaited_once_with("j1", client_id="mcp")

    def test_wait_for_terminal_returns_none_when_job_missing(self):
        repo = self._make_repo(get_return=None)
        service = self._make_service(mock_repo=repo)

        result = asyncio.run(service.wait_for_terminal("missing", 5.0, client_id="dev-machine"))

        assert result is None

    def test_wait_for_terminal_returns_immediately_when_already_done(self):
        repo = self._make_repo(get_return={"id": "j1", "status": "done"})
        service = self._make_service(mock_repo=repo)

        result = asyncio.run(service.wait_for_terminal("j1", 10.0, client_id="dev-machine"))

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
            result = asyncio.run(service.wait_for_terminal("j1", 5.0, client_id="dev-machine"))

        assert result["status"] == "done"
        assert repo.remote_cc_job_get.await_count == 3

    def test_wait_for_terminal_returns_last_known_status_on_timeout(self):
        """wait_seconds dolunca terminal olmayan job dahi son bilinen haliyle döner."""
        from backend.features.remote_cc import job_service as job_service_mod

        repo = self._make_repo(get_return={"id": "j1", "status": "running"})
        service = self._make_service(mock_repo=repo)

        with patch.object(job_service_mod, "_POLL_INTERVAL_SECONDS", 0.01):
            result = asyncio.run(service.wait_for_terminal("j1", 0.03, client_id="dev-machine"))

        assert result["status"] == "running"
        assert repo.remote_cc_job_get.await_count >= 1

    def test_wait_for_terminal_zero_wait_is_single_read(self):
        repo = self._make_repo(get_return={"id": "j1", "status": "queued"})
        service = self._make_service(mock_repo=repo)

        result = asyncio.run(service.wait_for_terminal("j1", 0.0, client_id="dev-machine"))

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
            await _jobs.get_job("missing-id", wait=0.0, claims=_claims(scope=["jobs:read"]))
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
        result = await _jobs.get_job("j1", wait=0.0, claims=_claims(scope=["jobs:read"]))
    assert result == fake_job
    fake_service.wait_for_terminal.assert_awaited_once_with("j1", 0.0, client_id="dev-machine")


@pytest.mark.asyncio
async def test_get_job_response_model_fills_server_started_at():
    """AUDIT-015 — servis katmanı damgayı üretmez; `response_model` doldurur.

    Handler ham dict döndürdüğü için alanın gerçekten yanıta girdiğini
    ancak modelden geçirerek doğrulayabiliriz (FastAPI'nin yaptığı adım).
    """
    from backend.features.remote_cc.process_stamp import SERVER_STARTED_AT
    from backend.routers.remote_cc import _jobs

    fake_job = {
        "id": "j1", "job_type": "chat", "status": "done", "params_summary": "",
        "result": "ok", "run_id": None, "created_at": 1.0, "finished_at": 2.0,
    }
    assert "server_started_at" not in fake_job
    dumped = _jobs._JobResponse.model_validate(fake_job).model_dump()
    assert dumped["server_started_at"] == SERVER_STARTED_AT


@pytest.mark.asyncio
async def test_list_jobs_endpoint_wraps_in_jobs_key():
    from backend.routers.remote_cc import _jobs

    fake_service = MagicMock()
    fake_service.list_recent = AsyncMock(return_value=[{"id": "j1"}])
    with patch.object(_jobs, "get_remote_cc_job_service", return_value=fake_service):
        result = await _jobs.list_jobs(limit=20, claims=_claims(scope=["jobs:read"]))
    assert result == {"jobs": [{"id": "j1"}]}
    fake_service.list_recent.assert_awaited_once_with(limit=20, client_id="dev-machine")


# ══════════════════════════════════════════════════════════════════
# RCC-JOBOWN-1 — job sahipliği (client_id filtresi)
# ══════════════════════════════════════════════════════════════════

def test_job_get_filters_by_client_id(tmp_db):
    """Başka istemcinin job'ı `None` döner — "yok"tan ayırt edilemez (404 gerekçesi)."""
    job_id = _create_job(tmp_db, client_id="dev-machine")
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import remote_cc_job_get
        mine = asyncio.run(remote_cc_job_get(job_id, client_id="dev-machine"))
        theirs = asyncio.run(remote_cc_job_get(job_id, client_id="mcp"))
    assert mine is not None
    assert mine["client_id"] == "dev-machine"
    assert theirs is None


def test_job_get_legacy_null_client_id_invisible_to_every_client(tmp_db):
    """Kolon eklenmeden önce oluşmuş kayıtlar (client_id NULL) fail-closed'dır."""
    job_id = _create_job(tmp_db)  # client_id verilmedi → NULL
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import remote_cc_job_get
        assert asyncio.run(remote_cc_job_get(job_id, client_id="dev-machine")) is None
        assert asyncio.run(remote_cc_job_get(job_id, client_id="mcp")) is None
        # İç çağrı yolu (job_callback) filtresiz okuyabilmeye devam eder
        assert asyncio.run(remote_cc_job_get(job_id)) is not None


def test_job_list_filters_by_client_id(tmp_db):
    """MCP token'ın listesi client_credentials token'ının chat job'larını içermez."""
    mine = _create_job(tmp_db, job_type="chat", client_id="dev-machine")
    time.sleep(0.01)
    theirs = _create_job(tmp_db, job_type="backlog_run", client_id="mcp")

    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import remote_cc_job_list
        mcp_jobs = asyncio.run(remote_cc_job_list(limit=20, client_id="mcp"))
        api_jobs = asyncio.run(remote_cc_job_list(limit=20, client_id="dev-machine"))
        all_jobs = asyncio.run(remote_cc_job_list(limit=20))

    assert [j["id"] for j in mcp_jobs] == [theirs]
    assert [j["id"] for j in api_jobs] == [mine]
    assert len(all_jobs) == 2  # filtresiz iç çağrı


def test_job_create_stores_client_id(tmp_db):
    job_id = _create_job(tmp_db, client_id="dev-machine")
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import remote_cc_job_get
        job = asyncio.run(remote_cc_job_get(job_id))
    assert job["client_id"] == "dev-machine"


def test_migration_adds_client_id_to_existing_table(tmp_path):
    """RCC-JOBOWN-1 öncesi şemayla açılmış DB'ye kolon idempotent eklenir."""
    import sqlite3

    db_file = tmp_path / "legacy.db"
    con = sqlite3.connect(db_file)
    con.executescript(
        """
        CREATE TABLE remote_cc_jobs (
            id TEXT PRIMARY KEY, job_type TEXT NOT NULL, status TEXT DEFAULT 'queued',
            params_summary TEXT DEFAULT '', result TEXT, run_id TEXT,
            created_at REAL NOT NULL, finished_at REAL
        );
        """
    )
    con.commit()

    from backend.store import sqlite_store
    sqlite_store._migrate_remote_cc_jobs(con)
    sqlite_store._migrate_remote_cc_jobs(con)  # idempotent — ikinci çağrı patlamamalı

    cols = [r[1] for r in con.execute("PRAGMA table_info(remote_cc_jobs)").fetchall()]
    con.close()
    assert "client_id" in cols


def test_init_db_migrations_runs_remote_cc_jobs_migration():
    """Migration'ın `init_db_migrations()` zincirine bağlı olduğunu sabitler."""
    from backend.store import sqlite_store

    con = MagicMock()
    with patch.object(sqlite_store, "_conn") as conn_ctx, \
         patch.object(sqlite_store, "_migrate_scheduled_tasks"), \
         patch.object(sqlite_store, "_migrate_remote_bans"), \
         patch.object(sqlite_store, "_migrate_orphan_fk_rows"), \
         patch.object(sqlite_store, "_migrate_remote_cc_jobs") as migrate_jobs:
        conn_ctx.return_value.__enter__.return_value = con
        sqlite_store.init_db_migrations()

    migrate_jobs.assert_called_once_with(con)


# ══════════════════════════════════════════════════════════════════
# RCC-JOBCANCEL-1 — conversation_id/project_id kolonları + cancel_if_queued
# ══════════════════════════════════════════════════════════════════

def test_migration_adds_conversation_id_and_project_id_to_existing_table(tmp_path):
    """conversation_id/project_id kolonları öncesi şemayla açılmış DB'ye idempotent eklenir."""
    import sqlite3

    db_file = tmp_path / "legacy.db"
    con = sqlite3.connect(db_file)
    con.executescript(
        """
        CREATE TABLE remote_cc_jobs (
            id TEXT PRIMARY KEY, job_type TEXT NOT NULL, status TEXT DEFAULT 'queued',
            params_summary TEXT DEFAULT '', result TEXT, run_id TEXT,
            created_at REAL NOT NULL, finished_at REAL, client_id TEXT
        );
        """
    )
    con.commit()

    from backend.store import sqlite_store
    sqlite_store._migrate_remote_cc_jobs(con)
    sqlite_store._migrate_remote_cc_jobs(con)  # idempotent — ikinci çağrı patlamamalı

    cols = [r[1] for r in con.execute("PRAGMA table_info(remote_cc_jobs)").fetchall()]
    con.close()
    assert "conversation_id" in cols
    assert "project_id" in cols


def test_job_create_stores_conversation_id_and_project_id(tmp_db):
    job_id = _create_job(tmp_db, job_type="chat", conversation_id="conv-1", project_id="proj-1")
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import remote_cc_job_get
        job = asyncio.run(remote_cc_job_get(job_id))
    assert job["conversation_id"] == "conv-1"
    assert job["project_id"] == "proj-1"


def test_job_create_conversation_id_and_project_id_default_to_none(tmp_db):
    job_id = _create_job(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import remote_cc_job_get
        job = asyncio.run(remote_cc_job_get(job_id))
    assert job["conversation_id"] is None
    assert job["project_id"] is None


def test_cancel_if_queued_succeeds_for_queued_job(tmp_db):
    job_id = _create_job(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import (
            remote_cc_job_cancel_if_queued, remote_cc_job_get,
        )
        ok = asyncio.run(remote_cc_job_cancel_if_queued(job_id, result='{"error": "cancelled"}'))
        job = asyncio.run(remote_cc_job_get(job_id))
    assert ok is True
    assert job["status"] == "cancelled"
    assert job["result"] == '{"error": "cancelled"}'
    assert job["finished_at"] is not None


def test_cancel_if_queued_noop_for_running_job(tmp_db):
    job_id = _create_job(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import (
            remote_cc_job_cancel_if_queued, remote_cc_job_update_status, remote_cc_job_get,
        )
        asyncio.run(remote_cc_job_update_status(job_id, "running"))
        ok = asyncio.run(remote_cc_job_cancel_if_queued(job_id, result='{"error": "cancelled"}'))
        job = asyncio.run(remote_cc_job_get(job_id))
    assert ok is False
    assert job["status"] == "running"


def test_cancel_if_queued_noop_for_missing_job(tmp_db):
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import remote_cc_job_cancel_if_queued
        ok = asyncio.run(remote_cc_job_cancel_if_queued("nonexistent", result="{}"))
    assert ok is False


# ══════════════════════════════════════════════════════════════════
# AUDIT-007 — queued → running geçişi atomik
# ══════════════════════════════════════════════════════════════════

def test_mark_running_succeeds_for_queued_job(tmp_db):
    job_id = _create_job(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import (
            remote_cc_job_get, remote_cc_job_mark_running,
        )
        ok = asyncio.run(remote_cc_job_mark_running(job_id))
        job = asyncio.run(remote_cc_job_get(job_id))
    assert ok is True
    assert job["status"] == "running"


def test_mark_running_loses_race_against_cancel_and_leaves_job_cancelled(tmp_db):
    """AUDIT-007: cancel önce davranırsa `running` geçişi 0 satır etkilemeli —
    job `cancelled` kalır, çağıran arka plan görevi Bridge'e gitmez."""
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import (
            remote_cc_job_cancel_if_queued, remote_cc_job_get, remote_cc_job_mark_running,
        )
        job_id = _create_job(tmp_db)
        cancelled = asyncio.run(
            remote_cc_job_cancel_if_queued(job_id, result='{"error": "cancelled"}')
        )
        ok = asyncio.run(remote_cc_job_mark_running(job_id))
        job = asyncio.run(remote_cc_job_get(job_id))
    assert cancelled is True
    assert ok is False
    assert job["status"] == "cancelled"


def test_mark_running_noop_for_terminal_or_missing_job(tmp_db):
    job_id = _create_job(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_job_repo import (
            remote_cc_job_get, remote_cc_job_mark_running, remote_cc_job_update_status,
        )
        asyncio.run(remote_cc_job_update_status(job_id, "done", result="ok"))
        ok_done = asyncio.run(remote_cc_job_mark_running(job_id))
        ok_missing = asyncio.run(remote_cc_job_mark_running("nonexistent"))
        job = asyncio.run(remote_cc_job_get(job_id))
    assert ok_done is False
    assert ok_missing is False
    assert job["status"] == "done"


# ══════════════════════════════════════════════════════════════════
# RCC-JOBCANCEL-1 — RemoteCcJobService."cancelled" long-poll terminal olarak sayılır
# ══════════════════════════════════════════════════════════════════

class TestRemoteCcJobServiceCancelledIsTerminal:

    def _make_service(self, mock_repo):
        from backend.features.remote_cc.job_service import RemoteCcJobService
        service = RemoteCcJobService()
        service._repo = mock_repo
        return service

    def test_wait_for_terminal_treats_cancelled_as_terminal(self):
        repo = MagicMock()
        repo.remote_cc_job_get = AsyncMock(return_value={"id": "j1", "status": "cancelled"})
        service = self._make_service(repo)

        result = asyncio.run(service.wait_for_terminal("j1", 5.0, client_id="dev-machine"))

        assert result["status"] == "cancelled"
        repo.remote_cc_job_get.assert_awaited_once()  # tek okuma yeterliydi, poll döngüsüne girmedi


# ══════════════════════════════════════════════════════════════════
# AUDIT-001 — restart sonrası zombi job temizliği + stale `running` long-poll
# ══════════════════════════════════════════════════════════════════

class TestRemoteCcJobStaleRunning:
    """`wait_for_terminal`, zaman aşımını geçmiş `running` job'ı `failed` sayar."""

    def _make_service(self, job):
        from backend.features.remote_cc.job_service import RemoteCcJobService
        repo = MagicMock()
        repo.remote_cc_job_get = AsyncMock(return_value=job)
        service = RemoteCcJobService()
        service._repo = repo
        return service, repo

    def test_stale_running_job_returned_as_failed(self):
        from backend.config import settings
        old = time.time() - (settings.bridge_client_timeout + 3600)
        service, repo = self._make_service(
            {"id": "j1", "status": "running", "created_at": old, "result": None, "finished_at": None}
        )

        result = asyncio.run(service.wait_for_terminal("j1", 5.0, client_id="dev-machine"))

        assert result["status"] == "failed"
        assert "job_stale_timeout" in result["result"]
        assert result["finished_at"] is not None
        repo.remote_cc_job_get.assert_awaited_once()  # poll döngüsüne girmedi

    def test_fresh_running_job_is_not_marked_failed(self):
        from backend.features.remote_cc import job_service as job_service_mod
        service, _repo = self._make_service(
            {"id": "j1", "status": "running", "created_at": time.time(), "result": None}
        )

        with patch.object(job_service_mod, "_POLL_INTERVAL_SECONDS", 0.01):
            result = asyncio.run(service.wait_for_terminal("j1", 0.03, client_id="dev-machine"))

        assert result["status"] == "running"

    def test_stale_queued_job_is_not_marked_failed(self):
        """Yalnızca `running` eskir — `queued` job'ın temizliği startup'ın işi."""
        from backend.config import settings
        from backend.features.remote_cc import job_service as job_service_mod
        old = time.time() - (settings.bridge_client_timeout + 3600)
        service, _repo = self._make_service(
            {"id": "j1", "status": "queued", "created_at": old, "result": None}
        )

        with patch.object(job_service_mod, "_POLL_INTERVAL_SECONDS", 0.01):
            result = asyncio.run(service.wait_for_terminal("j1", 0.03, client_id="dev-machine"))

        assert result["status"] == "queued"

    def test_startup_cleanup_marks_queued_and_running_failed(self, tmp_db):
        """main.py startup bloğuyla aynı UPDATE — zombi job'lar `failed`a çevrilir."""
        import json
        j_queued = _create_job(tmp_db, "chat", client_id="dev-machine")
        j_running = _create_job(tmp_db, "chat", client_id="dev-machine")
        j_done = _create_job(tmp_db, "chat", client_id="dev-machine")

        with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
            from backend.store.repositories.remote_cc_job_repo import (
                remote_cc_job_get,
                remote_cc_job_update_status,
            )
            asyncio.run(remote_cc_job_update_status(j_running, "running"))
            asyncio.run(remote_cc_job_update_status(j_done, "done", result="ok"))

            from backend.store._connection import _conn
            with _conn() as con:
                cur = con.execute(
                    "UPDATE remote_cc_jobs SET status='failed', result=?, finished_at=?"
                    " WHERE status IN ('queued', 'running')",
                    (json.dumps({"error": "service_restarted"}), time.time()),
                )
                assert cur.rowcount == 2

            for job_id in (j_queued, j_running):
                job = asyncio.run(remote_cc_job_get(job_id))
                assert job["status"] == "failed"
                assert "service_restarted" in job["result"]
                assert job["finished_at"] is not None

            untouched = asyncio.run(remote_cc_job_get(j_done))
            assert untouched["status"] == "done"
