"""RemoteCcJob repository — remote_cc_jobs tablosu için veri erişim katmanı (RCC-3, SRP).

`agent_run_repo.py` ile aynı kalıp: sync `_sync_*` implementasyonlar +
`run_in_thread` üzerinden async public API. `/remote-cc/jobs*` endpoint'leri
(`routers/remote_cc/_jobs.py`, `features/remote_cc/job_service.py`) ve
gelecekteki RCC-4/5 tool/chat executor'ları bu modülü kullanır. `run_id`,
işi fiilen yürüten `AgentLifecycleManager` (`features/orchestrator/core.py`)
run kaydına referanstır — job henüz bir run başlatmadıysa (status='queued')
NULL olabilir.
"""
from __future__ import annotations

import time
import uuid

from ._thread_runner import run_in_thread
from .._connection import _conn

_TERMINAL_STATUSES = ("done", "failed")


# ── Sync implementasyonlar (_sync_* prefix) ───────────────────────


def _sync_remote_cc_job_create(
    job_type: str,
    params_summary: str,
    run_id: str | None,
) -> str:
    """Yeni job kaydı oluştur (status='queued'), job_id döndür."""
    job_id = str(uuid.uuid4())
    created_at = time.time()
    with _conn() as con:
        con.execute(
            """
            INSERT INTO remote_cc_jobs
              (id, job_type, status, params_summary, result, run_id, created_at, finished_at)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (job_id, job_type, "queued", params_summary, None, run_id, created_at, None),
        )
    return job_id


def _sync_remote_cc_job_update_status(
    job_id: str,
    status: str,
    result: str | None,
    run_id: str | None,
) -> None:
    """Job durumunu güncelle — tek atomik UPDATE.

    `result`/`run_id` None geçilirse mevcut değer korunur (COALESCE).
    status in ('done','failed') → finished_at=now — `agent_run_repo`'daki
    `completed_at` ile aynı kural: her terminal-status çağrısında yenilenir,
    tekrar çağrıya karşı korumalı değildir (pratikte bir job terminal duruma
    yalnızca bir kez geçer).
    """
    now = time.time()
    finished_at = now if status in _TERMINAL_STATUSES else None
    with _conn() as con:
        con.execute(
            """
            UPDATE remote_cc_jobs
               SET status=?,
                   result=COALESCE(?, result),
                   run_id=COALESCE(?, run_id),
                   finished_at=COALESCE(?, finished_at)
             WHERE id=?
            """,
            (status, result, run_id, finished_at, job_id),
        )


def _sync_remote_cc_job_get(job_id: str) -> dict | None:
    """Tek job kaydı getir."""
    with _conn() as con:
        row = con.execute(
            "SELECT * FROM remote_cc_jobs WHERE id=?", (job_id,)
        ).fetchone()
        return dict(row) if row else None


def _sync_remote_cc_job_list(limit: int) -> list[dict]:
    """Son N job kaydı (en yeni önce)."""
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM remote_cc_jobs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


# ── Async public API ──────────────────────────────────────────────


async def remote_cc_job_create(
    job_type: str,
    *,
    params_summary: str = "",
    run_id: str | None = None,
) -> str:
    """Yeni job kaydı oluştur (status='queued'), job_id döndür."""
    return await run_in_thread(_sync_remote_cc_job_create, job_type, params_summary, run_id)


async def remote_cc_job_update_status(
    job_id: str,
    status: str,
    *,
    result: str | None = None,
    run_id: str | None = None,
) -> None:
    """Job durumunu güncelle (status in ('done','failed') → finished_at=now)."""
    return await run_in_thread(_sync_remote_cc_job_update_status, job_id, status, result, run_id)


async def remote_cc_job_get(job_id: str) -> dict | None:
    """Tek job kaydı getir."""
    return await run_in_thread(_sync_remote_cc_job_get, job_id)


async def remote_cc_job_list(*, limit: int = 20) -> list[dict]:
    """Son N job kaydı (en yeni önce)."""
    return await run_in_thread(_sync_remote_cc_job_list, limit)
