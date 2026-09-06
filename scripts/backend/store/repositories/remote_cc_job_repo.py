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

from ._job_events import get_job_terminal_events
from ._thread_runner import run_in_thread
from .._connection import _conn

# RCC-JOBCANCEL-1: "cancelled" de terminal — `_execute_chat_job`'ın Bridge
# iptalini algılayınca yazdığı durum (bkz. routers/remote_cc/_chat.py) ve
# `remote_cc_job_cancel_if_queued`'un doğrudan yazdığı durum ikisi de burada.
# `finished_at` hesabı (aşağıda) VE `features/remote_cc/job_service.py`'nin
# long-poll'u (`wait_for_terminal`) bu kümeyi paylaşır — ikisi ayrı
# senkronize edilmezse bir "cancelled" job long-poll'da hiç terminal
# sayılmazdı.
_TERMINAL_STATUSES = ("done", "failed", "cancelled")


# ── Sync implementasyonlar (_sync_* prefix) ───────────────────────


def _sync_remote_cc_job_create(
    job_type: str,
    params_summary: str,
    run_id: str | None,
    client_id: str | None,
    conversation_id: str | None,
    project_id: str | None,
) -> str:
    """Yeni job kaydı oluştur (status='queued'), job_id döndür."""
    job_id = str(uuid.uuid4())
    created_at = time.time()
    with _conn() as con:
        con.execute(
            """
            INSERT INTO remote_cc_jobs
              (id, job_type, status, params_summary, result, run_id,
               created_at, finished_at, client_id, conversation_id, project_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                job_id, job_type, "queued", params_summary, None, run_id, created_at, None,
                client_id, conversation_id, project_id,
            ),
        )
    return job_id


def _sync_remote_cc_job_cancel_if_queued(job_id: str, result: str) -> bool:
    """`queued` durumundaki job'ı atomik olarak `cancelled`a çevirir.

    `WHERE status='queued'` — read-then-write yerine tek atomik UPDATE:
    arka plan task'ının tam bu anda `running`a geçirmesiyle yarışsa bile
    ikisinden yalnızca biri gerçek etkiye sahip olur (SQLite tek yazar
    kilidi). Rowcount=0 → job artık `queued` değildi (yarış kaybedildi ya
    da zaten terminal) — çağıran bu durumda mevcut kaydı yeniden okumalı.
    """
    now = time.time()
    with _conn() as con:
        cur = con.execute(
            """
            UPDATE remote_cc_jobs
               SET status='cancelled', result=?, finished_at=?
             WHERE id=? AND status='queued'
            """,
            (result, now, job_id),
        )
        return cur.rowcount > 0


def _sync_remote_cc_job_mark_running(job_id: str) -> bool:
    """`queued` durumundaki job'ı atomik olarak `running`e çevirir.

    AUDIT-007: `_sync_remote_cc_job_cancel_if_queued`'un simetriği —
    `WHERE status='queued'`. Arka plan görevi koşulsuz `running` yazdığında,
    `cancel_if_queued`'ın DB'ye `cancelled` yazması ile bellek-içi
    `mark_remote_cc_job_cancelled` arasındaki pencerede gelen bir cancel
    kayboluyordu: istemci `cancelled` yanıtı alıyor, job yine de Bridge'e
    gidiyordu. Rowcount=0 → job artık `queued` değil (iptal edildi ya da
    zaten terminal); çağıran alt sistemi HİÇ tetiklememelidir.
    """
    with _conn() as con:
        cur = con.execute(
            "UPDATE remote_cc_jobs SET status='running' WHERE id=? AND status='queued'",
            (job_id,),
        )
        return cur.rowcount > 0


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


def _sync_remote_cc_job_get(job_id: str, client_id: str | None) -> dict | None:
    """Tek job kaydı getir.

    `client_id` verilirse (RCC-JOBOWN-1) yalnızca O istemcinin açtığı kayıt
    döner — başkasının job'ı `None`'dır, yani "yok"tan ayırt edilemez (bkz.
    `routers/remote_cc/_jobs.py`'nin 404 gerekçesi). `client_id=None` filtre
    UYGULAMAZ ve yalnızca iç çağrılar içindir (`job_callback.py`) — HTTP
    yüzeyinden asla None geçilmez.
    """
    with _conn() as con:
        if client_id is None:
            row = con.execute("SELECT * FROM remote_cc_jobs WHERE id=?", (job_id,)).fetchone()
        else:
            row = con.execute(
                "SELECT * FROM remote_cc_jobs WHERE id=? AND client_id=?", (job_id, client_id)
            ).fetchone()
        return dict(row) if row else None


def _sync_remote_cc_job_list(limit: int, client_id: str | None) -> list[dict]:
    """Son N job kaydı (en yeni önce); `client_id` verilirse yalnızca o istemcininki."""
    with _conn() as con:
        if client_id is None:
            rows = con.execute(
                "SELECT * FROM remote_cc_jobs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM remote_cc_jobs WHERE client_id=? ORDER BY created_at DESC LIMIT ?",
                (client_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]


# ── Async public API ──────────────────────────────────────────────


async def remote_cc_job_create(
    job_type: str,
    *,
    params_summary: str = "",
    run_id: str | None = None,
    client_id: str | None = None,
    conversation_id: str | None = None,
    project_id: str | None = None,
) -> str:
    """Yeni job kaydı oluştur (status='queued'), job_id döndür.

    `client_id` = job'ı açan JWT'nin `sub`'ı (RCC-JOBOWN-1). Verilmezse kayıt
    hiçbir istemciye görünmez — HTTP yüzeyindeki tüm çağrı yolları bunu doldurur.

    `conversation_id`/`project_id` (RCC-JOBCANCEL-1) — `POST /jobs/{id}/cancel`'ın
    job_type'a göre hedef çözümlemesi için: `chat` job'ları `conversation_id`
    verir (`_chat.py::chat()`), `backlog_run` job'ları `project_id` verir
    (`_tools.py::BacklogRunTool.execute()`). Diğer job_type'lar ikisini de
    boş bırakır.
    """
    return await run_in_thread(
        _sync_remote_cc_job_create, job_type, params_summary, run_id, client_id,
        conversation_id, project_id,
    )


async def remote_cc_job_cancel_if_queued(job_id: str, *, result: str) -> bool:
    """`queued` job'ı atomik olarak `cancelled`a çevirir; başarılıysa True.

    `features/remote_cc/job_cancel.py::RemoteCcJobCancelService` tarafından
    kullanılır — bkz. `_sync_remote_cc_job_cancel_if_queued` docstring'i.
    """
    cancelled = await run_in_thread(_sync_remote_cc_job_cancel_if_queued, job_id, result)
    if cancelled:
        # AUDIT-027: commit'ten SONRA sinyal — uyanan long-poll DB'den
        # doğrulama okuduğunda `cancelled` kaydı görünür durumdadır.
        get_job_terminal_events().notify(job_id)
    return cancelled


async def remote_cc_job_mark_running(job_id: str) -> bool:
    """`queued` job'ı atomik olarak `running`e çevirir; başarılıysa True (AUDIT-007).

    False → job artık `queued` değil (arada iptal edildi/terminal oldu);
    çağıran arka plan görevi Bridge'e / BacklogExecutor'a GİTMEMELİDİR.
    """
    return await run_in_thread(_sync_remote_cc_job_mark_running, job_id)


async def remote_cc_job_update_status(
    job_id: str,
    status: str,
    *,
    result: str | None = None,
    run_id: str | None = None,
) -> None:
    """Job durumunu güncelle (status in ('done','failed') → finished_at=now).

    AUDIT-027: Terminal durumda bekleyen long-poll'lar uyandırılır — bildirim
    BURADA, tek yazma kapısında duruyor; her çağıran (`_chat_job.py`,
    `_tools.py`, ...) ayrı ayrı sinyal göndermek zorunda kalsaydı yeni bir
    yazıcının unutması long-poll'u sessizce yavaşlatırdı.
    """
    await run_in_thread(_sync_remote_cc_job_update_status, job_id, status, result, run_id)
    if status in _TERMINAL_STATUSES:
        get_job_terminal_events().notify(job_id)


async def remote_cc_job_get(job_id: str, *, client_id: str | None = None) -> dict | None:
    """Tek job kaydı getir (`client_id` verilirse sahiplik filtresiyle)."""
    return await run_in_thread(_sync_remote_cc_job_get, job_id, client_id)


async def remote_cc_job_list(*, limit: int = 20, client_id: str | None = None) -> list[dict]:
    """Son N job kaydı (en yeni önce; `client_id` verilirse yalnızca o istemcininki)."""
    return await run_in_thread(_sync_remote_cc_job_list, limit, client_id)
