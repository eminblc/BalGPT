"""Token kullanım istatistikleri repository — token_usage tablosu (SRP).

per-call istatistikleri (token_usage) ve per-item istatistikleri
(task_token_usage) olmak üzere iki kayıt katmanı sağlar.
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone

from ._thread_runner import run_in_thread
from .._connection import _conn


def _sync_add_usage(
    model_id: str,
    model_name: str,
    backend: str,
    input_tokens: int,
    output_tokens: int,
    session_id: str | None = None,
    context: str = "bridge_query",
) -> None:
    ts = datetime.now(timezone.utc).isoformat()
    with _conn() as con:
        con.execute(
            """
            INSERT INTO token_usage
                (id, timestamp, model_id, model_name, backend,
                 input_tokens, output_tokens, total_tokens, session_id, context)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                ts,
                model_id,
                model_name,
                backend,
                input_tokens,
                output_tokens,
                input_tokens + output_tokens,
                session_id,
                context,
            ),
        )


def _sync_get_summary(since_ts: float) -> dict:
    """Verilen Unix timestamp'ten bu yana backend ve model bazında özet döndürür."""
    since_iso = datetime.fromtimestamp(since_ts, tz=timezone.utc).isoformat()
    with _conn() as con:
        rows = con.execute(
            """
            SELECT backend, model_name, model_id,
                   COUNT(*) AS calls,
                   SUM(input_tokens) AS input_tokens,
                   SUM(output_tokens) AS output_tokens,
                   SUM(total_tokens) AS total_tokens
            FROM token_usage
            WHERE timestamp >= ?
            GROUP BY backend, model_name, model_id
            ORDER BY total_tokens DESC
            """,
            (since_iso,),
        ).fetchall()
    return [dict(r) for r in rows]


def _sync_get_totals(since_ts: float) -> dict:
    since_iso = datetime.fromtimestamp(since_ts, tz=timezone.utc).isoformat()
    with _conn() as con:
        row = con.execute(
            """
            SELECT COUNT(*) AS calls,
                   SUM(input_tokens) AS input_tokens,
                   SUM(output_tokens) AS output_tokens,
                   SUM(total_tokens) AS total_tokens
            FROM token_usage
            WHERE timestamp >= ?
            """,
            (since_iso,),
        ).fetchone()
    return dict(row) if row else {}


# ── Async public API ──────────────────────────────────────────────


async def add_usage(
    model_id: str,
    model_name: str,
    backend: str,
    input_tokens: int,
    output_tokens: int,
    session_id: str | None = None,
    context: str = "bridge_query",
) -> None:
    """Token kullanımını kaydet — non-blocking."""
    await run_in_thread(
        _sync_add_usage,
        model_id,
        model_name,
        backend,
        input_tokens,
        output_tokens,
        session_id,
        context,
    )


async def get_summary(timespan_hours: int = 24) -> list[dict]:
    """Son `timespan_hours` saat içindeki backend+model bazında kullanım özeti."""
    since = time.time() - timespan_hours * 3600
    return await run_in_thread(_sync_get_summary, since)


async def get_totals(timespan_hours: int = 24) -> dict:
    """Son `timespan_hours` saat içindeki toplam token ve çağrı sayısı."""
    since = time.time() - timespan_hours * 3600
    return await run_in_thread(_sync_get_totals, since)


# ══════════════════════════════════════════════════════════════════
# Per-item token kayıt API'si — TOKEN-PER-ITEM-1
# ══════════════════════════════════════════════════════════════════


# EXEC-TOKEN-RECORD-1: isteğe bağlı deneme ölçümü kolonları (NULL = ölçülmedi).
TASK_USAGE_EXTRA_COLUMNS: tuple[str, ...] = (
    "attempt", "outcome", "num_turns", "ctx_first", "ctx_last", "cost_usd", "context_flags",
)


def _sync_record_task_usage(
    task_id: str,
    task_type: str,
    model_id: str,
    model_name: str,
    backend: str,
    input_tokens: int,
    output_tokens: int,
    cache_read: int = 0,
    cache_write: int = 0,
    run_id: str | None = None,
    started_at: float | None = None,
    finished_at: float | None = None,
    extra: dict | None = None,
) -> None:
    """task_token_usage tablosuna tek bir iş birimine ait token verisi yaz."""
    extra = extra or {}
    unknown = set(extra) - set(TASK_USAGE_EXTRA_COLUMNS)
    if unknown:
        raise ValueError(f"Bilinmeyen task_token_usage kolonu: {sorted(unknown)!r}")
    columns = [
        "id", "task_id", "task_type", "run_id", "model_id", "model_name", "backend",
        "input_tokens", "output_tokens", "cache_read", "cache_write",
        "started_at", "finished_at", "created_at", *TASK_USAGE_EXTRA_COLUMNS,
    ]
    values = [
        str(uuid.uuid4()), task_id, task_type, run_id, model_id, model_name, backend,
        input_tokens, output_tokens, cache_read, cache_write,
        started_at, finished_at, time.time(), *(extra.get(col) for col in TASK_USAGE_EXTRA_COLUMNS),
    ]
    placeholders = ", ".join("?" for _ in columns)
    with _conn() as con:
        con.execute(
            f"INSERT INTO task_token_usage ({', '.join(columns)}) VALUES ({placeholders})",  # noqa: S608 — kolonlar sabit
            values,
        )


def _sync_get_task_type_summary(since_ts: float, limit: int = 10) -> list[dict]:
    """Verilen Unix timestamp'ten bu yana en yüksek token tüketen görev kayıtlarını döndürür."""
    with _conn() as con:
        rows = con.execute(
            """
            SELECT task_type, task_id, run_id,
                   SUM(input_tokens)  AS input_tokens,
                   SUM(output_tokens) AS output_tokens,
                   SUM(input_tokens + output_tokens) AS total_tokens,
                   COUNT(*) AS calls,
                   MIN(started_at) AS started_at
            FROM task_token_usage
            WHERE created_at >= ?
            GROUP BY task_type, task_id
            ORDER BY total_tokens DESC
            LIMIT ?
            """,
            (since_ts, limit),
        ).fetchall()
    return [dict(r) for r in rows]


# ── Async public API (per-item) ───────────────────────────────────


async def record_task_usage(
    task_id: str,
    task_type: str,
    model_id: str,
    model_name: str,
    backend: str,
    input_tokens: int,
    output_tokens: int,
    cache_read: int = 0,
    cache_write: int = 0,
    run_id: str | None = None,
    started_at: float | None = None,
    finished_at: float | None = None,
    **extra: object,
) -> None:
    """Per-item token kullanımını non-blocking olarak kaydet.

    EXEC-TOKEN-RECORD-1: `extra` yalnız `TASK_USAGE_EXTRA_COLUMNS` anahtarlarını alır
    (attempt, outcome, num_turns, ctx_first, ctx_last, cost_usd, context_flags).
    """
    await run_in_thread(
        _sync_record_task_usage,
        task_id,
        task_type,
        model_id,
        model_name,
        backend,
        input_tokens,
        output_tokens,
        cache_read,
        cache_write,
        run_id,
        started_at,
        finished_at,
        dict(extra),
    )


async def get_task_type_summary(timespan_hours: int = 24, limit: int = 10) -> list[dict]:
    """Son `timespan_hours` saat içindeki en pahalı `limit` iş birimi kaydı."""
    since = time.time() - timespan_hours * 3600
    return await run_in_thread(_sync_get_task_type_summary, since, limit)


# ── Run bazlı toplamlar (DASH-2 — /backlog-history token sütunu) ──────────

_IN_CHUNK = 500  # SQLite değişken sınırının (999) güvenli altında


def _sync_get_totals_by_run_ids(run_ids: tuple[str, ...]) -> dict[str, dict]:
    """Verilen run_id'ler için input/output token toplamları → {run_id: {...}}."""
    result: dict[str, dict] = {}
    if not run_ids:
        return result
    with _conn() as con:
        for start in range(0, len(run_ids), _IN_CHUNK):
            chunk = run_ids[start:start + _IN_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            rows = con.execute(
                f"""
                SELECT run_id,
                       SUM(input_tokens)  AS input_tokens,
                       SUM(output_tokens) AS output_tokens,
                       COUNT(*)           AS calls
                FROM task_token_usage
                WHERE run_id IN ({placeholders})
                GROUP BY run_id
                """,
                chunk,
            ).fetchall()
            for r in rows:
                d = dict(r)
                result[str(d["run_id"])] = d
    return result


async def get_totals_by_run_ids(run_ids: list[str]) -> dict[str, dict]:
    """Run ID listesi için token toplamları (async); bilinmeyen ID'ler sonuçta yer almaz."""
    return await run_in_thread(_sync_get_totals_by_run_ids, tuple(dict.fromkeys(run_ids)))
