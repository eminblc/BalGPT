"""/internal/backlog/status — EXEC-STATUS-OOP-1.

Backend süreci DIŞINDA başlatılan backlog executor koşusu (cron/CLI sarmalayıcısı
`BacklogExecutorAgent.run()`'ı doğrudan çağırır) bellek-içi kuyruk sayacına hiç
girmez; yalnız DB'ye (`agent_runs`, status=running) ve progress dosyasına yazar.
Parametresiz durum ucu iki kaynağı birleştirmeli, aksi halde `/backlog durum` ve
`/dashboard` koşu sürerken "çalışmıyor" der.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from backend.routers.internal_router import _discover_active_backlog_project_ids, router

_RUNTIME_IDS = "backend.guards.runtime_state.get_active_backlog_project_ids"
_DB_ACTIVE = "backend.store.repositories.agent_run_repo.agent_run_list_active"
_PROJECT_STATUS = "backend.routers.internal_router._read_backlog_project_status"


def _run(project_id: str, *, agent_type: str = "backlog_executor", status: str = "running") -> dict:
    return {
        "id": f"run-{project_id or 'blank'}",
        "project_id": project_id,
        "agent_type": agent_type,
        "status": status,
    }


# ── Keşif yardımcısı ────────────────────────────────────────────────────────

async def test_discover_adds_db_running_row_missing_from_memory():
    """Cron'dan başlatılan koşu: bellekte yok, DB'de running → aday listesine girer."""
    with patch(_RUNTIME_IDS, return_value=[]), \
         patch(_DB_ACTIVE, AsyncMock(return_value=[_run("my-project")])):
        assert await _discover_active_backlog_project_ids() == ["my-project"]


async def test_discover_keeps_memory_first_and_dedups():
    """Bellek-içi ID önde kalır; DB'de de görünen aynı proje ikinci kez eklenmez."""
    rows = [_run("in-memory"), _run("cron-project")]
    with patch(_RUNTIME_IDS, return_value=["in-memory"]), \
         patch(_DB_ACTIVE, AsyncMock(return_value=rows)):
        assert await _discover_active_backlog_project_ids() == ["in-memory", "cron-project"]


async def test_discover_ignores_other_types_pending_rows_and_blank_project():
    """Yalnız status=running backlog_executor satırları aday olur."""
    rows = [
        _run("scanner-project", agent_type="scanner"),
        _run("queued-project", status="pending"),
        _run(""),
        {"agent_type": "backlog_executor", "status": "running"},
        _run("live-project"),
    ]
    with patch(_RUNTIME_IDS, return_value=[]), \
         patch(_DB_ACTIVE, AsyncMock(return_value=rows)):
        assert await _discover_active_backlog_project_ids() == ["live-project"]


async def test_discover_falls_back_to_memory_when_db_fails():
    """DB okunamazsa uç 500 vermez; bellek-içi liste döner."""
    with patch(_RUNTIME_IDS, return_value=["in-memory"]), \
         patch(_DB_ACTIVE, AsyncMock(side_effect=RuntimeError("database is locked"))):
        assert await _discover_active_backlog_project_ids() == ["in-memory"]


# ── Uç: parametresiz GET ─────────────────────────────────────────────────────

def _make_app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    return app


async def test_status_endpoint_lists_out_of_process_run_as_active():
    """Dışarıdan başlatılan koşu `active` listesinde döner, `last` None kalır."""
    progress = {"project_id": "my-project", "status": "running", "completed": 3, "total_items": 10}
    with patch(_RUNTIME_IDS, return_value=[]), \
         patch(_DB_ACTIVE, AsyncMock(return_value=[_run("my-project")])), \
         patch(_PROJECT_STATUS, AsyncMock(return_value=dict(progress))):
        async with AsyncClient(transport=ASGITransport(app=_make_app()), base_url="http://127.0.0.1") as client:
            resp = await client.get("/internal/backlog/status")
    assert resp.status_code == 200
    body = resp.json()
    assert [entry["project_id"] for entry in body["active"]] == ["my-project"]
    assert body["last"] is None


async def test_status_endpoint_drops_candidate_corrected_to_idle():
    """Aday, progress/DB doğrulamasında idle'a düşerse `active`'e girmez (eski davranış korunur)."""
    idle = {"project_id": "my-project", "status": "idle", "message": "Backlog executor çalışmıyor"}
    with patch(_RUNTIME_IDS, return_value=[]), \
         patch(_DB_ACTIVE, AsyncMock(return_value=[_run("my-project")])), \
         patch(_PROJECT_STATUS, AsyncMock(return_value=dict(idle))):
        async with AsyncClient(transport=ASGITransport(app=_make_app()), base_url="http://127.0.0.1") as client:
            resp = await client.get("/internal/backlog/status")
    assert resp.status_code == 200
    assert resp.json()["active"] == []
