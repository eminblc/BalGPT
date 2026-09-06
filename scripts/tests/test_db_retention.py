"""BUG-DATA-3 — log tablosu retention/prune birim testleri.

Test kapsamı:
    retention_repo._sync_prune_expired():
        - retention_days <= 0 → hiçbir şey silinmez
        - messages / bridge_calls (REAL ts) eski satırlar silinir, yeniler kalır
        - token_usage (ISO-8601 TEXT timestamp) doğru cutoff ile budanır
        - agent_runs: eski + bitmiş run silinir, eski ama 'running' run korunur
        - remote_cc_jobs (AUDIT-008): terminal job'lar kendi 90 günlük
          penceresiyle silinir, terminal olmayanlar korunur, `result` kolonu
          7 gün sonra NULL'lanır
        - Dönüş değeri yalnızca satır silinen tabloları içerir

    DbRetentionService:
        - prune_once() repo'yu retention_days ile çağırır
        - start()/stop() arka plan görevini yönetir
        - Budama hatası döngüyü öldürmez
"""
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest


# ── Fixture ──────────────────────────────────────────────────────

@pytest.fixture
def tmp_db(tmp_path):
    """Her test için temiz geçici SQLite DB; init_db çalıştırılmış."""
    db_file = tmp_path / "test_retention.db"
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store import sqlite_store
        sqlite_store.init_db()
        yield db_file


# ── Yardımcılar ──────────────────────────────────────────────────

def _insert_message(db_file, ts: float) -> str:
    msg_id = str(uuid.uuid4())
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store._connection import _conn
        with _conn() as con:
            con.execute(
                "INSERT INTO messages (id, direction, sender, msg_type, ts) VALUES (?,?,?,?,?)",
                (msg_id, "in", "905000000000", "text", ts),
            )
    return msg_id


def _insert_bridge_call(db_file, ts: float) -> str:
    call_id = str(uuid.uuid4())
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store._connection import _conn
        with _conn() as con:
            con.execute(
                "INSERT INTO bridge_calls (id, sender, session_id, ts) VALUES (?,?,?,?)",
                (call_id, "905000000000", "main", ts),
            )
    return call_id


def _insert_token_usage(db_file, ts: float) -> str:
    row_id = str(uuid.uuid4())
    iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store._connection import _conn
        with _conn() as con:
            con.execute(
                "INSERT INTO token_usage (id, timestamp, model_id, model_name, backend,"
                " input_tokens, output_tokens, total_tokens) VALUES (?,?,?,?,?,?,?,?)",
                (row_id, iso, "claude-opus-5", "Opus 5", "anthropic", 10, 20, 30),
            )
    return row_id


def _insert_agent_run(db_file, ts: float, status: str = "completed") -> str:
    run_id = str(uuid.uuid4())
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store._connection import _conn
        with _conn() as con:
            con.execute(
                "INSERT INTO agent_runs (id, agent_type, session_id, status, created_at)"
                " VALUES (?,?,?,?,?)",
                (run_id, "scheduler_cron", "sess", status, ts),
            )
    return run_id


def _insert_remote_cc_job(
    db_file, ts: float, status: str = "done", result: str | None = "cevap metni"
) -> str:
    job_id = str(uuid.uuid4())
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store._connection import _conn
        with _conn() as con:
            con.execute(
                "INSERT INTO remote_cc_jobs (id, job_type, status, result, created_at)"
                " VALUES (?,?,?,?,?)",
                (job_id, "chat", status, result, ts),
            )
    return job_id


def _job_results(db_file) -> dict[str, str | None]:
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store._connection import _conn
        with _conn() as con:
            rows = con.execute("SELECT id, result FROM remote_cc_jobs").fetchall()
            return {r["id"]: r["result"] for r in rows}


def _ids(db_file, table: str) -> set[str]:
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store._connection import _conn
        with _conn() as con:
            return {r["id"] for r in con.execute(f"SELECT id FROM {table}").fetchall()}


def _prune(db_file, days: int, now: float | None = None) -> dict[str, int]:
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store.repositories.retention_repo import _sync_prune_expired
        return _sync_prune_expired(days, now)


# ── retention_repo testleri ──────────────────────────────────────

def test_prune_disabled_when_days_is_zero(tmp_db):
    """retention_days=0 → budama kapalı, hiçbir satır silinmez."""
    old = _insert_message(tmp_db, time.time() - 400 * 86400)
    assert _prune(tmp_db, 0) == {}
    assert _ids(tmp_db, "messages") == {old}


def test_prune_disabled_when_days_is_negative(tmp_db):
    """Negatif retention_days de budamayı kapatır (kaza koruması)."""
    old = _insert_message(tmp_db, time.time() - 400 * 86400)
    assert _prune(tmp_db, -1) == {}
    assert _ids(tmp_db, "messages") == {old}


def test_prune_deletes_old_messages_keeps_recent(tmp_db):
    """messages: cutoff'tan eski satır silinir, yeni satır korunur."""
    now = time.time()
    old = _insert_message(tmp_db, now - 200 * 86400)
    recent = _insert_message(tmp_db, now - 10 * 86400)

    deleted = _prune(tmp_db, 180, now)

    assert deleted == {"messages": 1}
    assert _ids(tmp_db, "messages") == {recent}
    assert old not in _ids(tmp_db, "messages")


def test_prune_deletes_old_bridge_calls(tmp_db):
    """bridge_calls da aynı REAL ts kuralıyla budanır."""
    now = time.time()
    _insert_bridge_call(tmp_db, now - 200 * 86400)
    recent = _insert_bridge_call(tmp_db, now - 1 * 86400)

    deleted = _prune(tmp_db, 180, now)

    assert deleted == {"bridge_calls": 1}
    assert _ids(tmp_db, "bridge_calls") == {recent}


def test_prune_token_usage_uses_iso_cutoff(tmp_db):
    """token_usage.timestamp ISO-8601 TEXT — cutoff da ISO olarak bind edilmeli."""
    now = time.time()
    _insert_token_usage(tmp_db, now - 200 * 86400)
    recent = _insert_token_usage(tmp_db, now - 5 * 86400)

    deleted = _prune(tmp_db, 180, now)

    assert deleted == {"token_usage": 1}
    assert _ids(tmp_db, "token_usage") == {recent}


def test_prune_keeps_recent_token_usage_at_boundary(tmp_db):
    """Cutoff'un hemen içindeki ISO kayıt silinmez (sınır davranışı)."""
    now = time.time()
    just_inside = _insert_token_usage(tmp_db, now - 179 * 86400)

    assert _prune(tmp_db, 180, now) == {}
    assert _ids(tmp_db, "token_usage") == {just_inside}


def test_prune_agent_runs_protects_running(tmp_db):
    """Eski ama hâlâ 'running' olan run silinmez; biten eski run silinir."""
    now = time.time()
    old_done = _insert_agent_run(tmp_db, now - 200 * 86400, status="completed")
    old_running = _insert_agent_run(tmp_db, now - 200 * 86400, status="running")
    old_pending = _insert_agent_run(tmp_db, now - 200 * 86400, status="pending")

    deleted = _prune(tmp_db, 180, now)

    assert deleted == {"agent_runs": 1}
    remaining = _ids(tmp_db, "agent_runs")
    assert old_done not in remaining
    assert remaining == {old_running, old_pending}


def test_prune_returns_only_affected_tables(tmp_db):
    """Silinen satırı olmayan tablolar dönüş sözlüğünde yer almaz."""
    now = time.time()
    _insert_message(tmp_db, now - 200 * 86400)
    _insert_bridge_call(tmp_db, now - 1 * 86400)   # taze — silinmez

    deleted = _prune(tmp_db, 180, now)

    assert deleted == {"messages": 1}


def test_prune_on_empty_db_is_noop(tmp_db):
    """Boş DB'de budama hata vermez, boş sözlük döner."""
    assert _prune(tmp_db, 180) == {}


def test_retention_policies_cover_expected_tables():
    """BUG-DATA-3'ün dört tablosu + AUDIT-008'in remote_cc_jobs'ı registry'de olmalı."""
    from backend.store.repositories.retention_repo import RETENTION_POLICIES
    tables = {p.table for p in RETENTION_POLICIES}
    assert tables == {
        "messages", "bridge_calls", "token_usage", "agent_runs", "remote_cc_jobs",
    }


# ── AUDIT-008: remote_cc_jobs satır + result budaması ────────────

def test_remote_cc_jobs_use_own_window_not_global(tmp_db):
    """Terminal job kendi 90 günlük penceresiyle silinir; global 180 gün değil."""
    now = time.time()
    stale = _insert_remote_cc_job(tmp_db, now - 100 * 86400)
    fresh = _insert_remote_cc_job(tmp_db, now - 80 * 86400)

    deleted = _prune(tmp_db, 180, now)

    assert deleted["remote_cc_jobs"] == 1
    remaining = _ids(tmp_db, "remote_cc_jobs")
    assert stale not in remaining
    assert fresh in remaining


def test_remote_cc_jobs_protects_non_terminal(tmp_db):
    """Yaşına bakılmaksızın `queued`/`running` job silinmez (long-poll eden istemci)."""
    now = time.time()
    old_queued = _insert_remote_cc_job(tmp_db, now - 400 * 86400, status="queued")
    old_running = _insert_remote_cc_job(tmp_db, now - 400 * 86400, status="running")
    for status in ("done", "failed", "cancelled"):
        _insert_remote_cc_job(tmp_db, now - 400 * 86400, status=status)

    deleted = _prune(tmp_db, 180, now)

    assert deleted["remote_cc_jobs"] == 3
    assert _ids(tmp_db, "remote_cc_jobs") == {old_queued, old_running}


def test_remote_cc_job_result_is_nulled_after_short_window(tmp_db):
    """7 günden eski job'ın `result` metni boşaltılır, satır ve durum kalır."""
    now = time.time()
    old = _insert_remote_cc_job(tmp_db, now - 10 * 86400)
    recent = _insert_remote_cc_job(tmp_db, now - 2 * 86400)

    deleted = _prune(tmp_db, 180, now)

    assert deleted == {"remote_cc_jobs.result": 1}
    assert _job_results(tmp_db) == {old: None, recent: "cevap metni"}


def test_remote_cc_job_result_redaction_ignores_status(tmp_db):
    """Boşaltma terminal olmayan job'ları da kapsar — kayıt yine korunur."""
    now = time.time()
    queued = _insert_remote_cc_job(tmp_db, now - 30 * 86400, status="queued")

    assert _prune(tmp_db, 180, now) == {"remote_cc_jobs.result": 1}
    assert _job_results(tmp_db) == {queued: None}


def test_result_redaction_not_double_counted(tmp_db):
    """Zaten NULL olan `result` tekrar sayılmaz (ikinci tur sessiz)."""
    now = time.time()
    _insert_remote_cc_job(tmp_db, now - 10 * 86400)

    assert _prune(tmp_db, 180, now) == {"remote_cc_jobs.result": 1}
    assert _prune(tmp_db, 180, now) == {}


def test_disabled_retention_also_disables_remote_cc_jobs(tmp_db):
    """Genel budama kapalıyken tabloya özel pencere de çalışmaz (tek kill-switch)."""
    now = time.time()
    job = _insert_remote_cc_job(tmp_db, now - 400 * 86400)

    assert _prune(tmp_db, 0, now) == {}
    assert _job_results(tmp_db) == {job: "cevap metni"}


def test_agent_run_detach_still_precedes_job_prune(tmp_db):
    """Mevcut detach mantığı korunur: run silinir, bağlı taze job satırı kalır."""
    now = time.time()
    run_id = _insert_agent_run(tmp_db, now - 200 * 86400, status="completed")
    job_id = _insert_remote_cc_job(tmp_db, now - 1 * 86400)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store._connection import _conn
        with _conn() as con:
            con.execute(
                "UPDATE remote_cc_jobs SET run_id=? WHERE id=?", (run_id, job_id)
            )

    deleted = _prune(tmp_db, 180, now)

    assert deleted == {"agent_runs": 1}
    assert _ids(tmp_db, "remote_cc_jobs") == {job_id}
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store._connection import _conn
        with _conn() as con:
            row = con.execute(
                "SELECT run_id FROM remote_cc_jobs WHERE id=?", (job_id,)
            ).fetchone()
    assert row["run_id"] is None


def test_redaction_update_sql_shape():
    """RedactionPolicy SQL'i sabit tablo/kolon adlarıyla kurulur, cutoff parametreli."""
    from backend.store.repositories.retention_repo import RedactionPolicy
    pol = RedactionPolicy("t", "c", "col", max_age_days=7)
    assert pol.update_sql() == "UPDATE t SET col=NULL WHERE c < ? AND col IS NOT NULL"
    assert pol.key == "t.col"


def test_delete_sql_appends_extra_where():
    """extra_where verilen politika DELETE ifadesine AND koşulu ekler."""
    from backend.store.repositories.retention_repo import RetentionPolicy
    sql = RetentionPolicy("t", "c", extra_where="status = 'x'").delete_sql()
    assert sql == "DELETE FROM t WHERE c < ? AND status = 'x'"
    assert RetentionPolicy("t", "c").delete_sql() == "DELETE FROM t WHERE c < ?"


def test_iso_cutoff_matches_stored_format():
    """_iso_cutoff, token_stat_repo'nun yazdığı biçimle karşılaştırılabilir olmalı."""
    from backend.store.repositories.retention_repo import _iso_cutoff
    ts = (datetime.now(timezone.utc) - timedelta(days=180)).timestamp()
    encoded = _iso_cutoff(ts)
    assert isinstance(encoded, str)
    assert datetime.fromisoformat(encoded).tzinfo is not None


# ── DbRetentionService testleri ──────────────────────────────────

def test_prune_once_calls_repo_with_configured_days():
    """prune_once() yapılandırılmış retention_days ile repo'yu çağırır."""
    from backend.services.db_retention import DbRetentionService

    svc = DbRetentionService(retention_days=90, interval_hours=24)
    with patch(
        "backend.store.repositories.retention_repo.prune_expired",
        new=AsyncMock(return_value={"messages": 3}),
    ) as mock_prune:
        result = asyncio.run(svc.prune_once())

    mock_prune.assert_awaited_once_with(90)
    assert result == {"messages": 3}


def test_interval_is_converted_to_seconds():
    """interval_hours saniyeye çevrilir; 0 verilse bile en az 1 saat olur."""
    from backend.services.db_retention import DbRetentionService
    assert DbRetentionService(180, 24)._interval == 86400
    assert DbRetentionService(180, 0)._interval == 3600


def test_start_runs_prune_after_initial_delay():
    """start() arka plan görevini başlatır; initial_delay sonrası budama çalışır."""
    from backend.services.db_retention import DbRetentionService

    svc = DbRetentionService(retention_days=180, interval_hours=24, initial_delay=0.0)

    async def _run():
        with patch(
            "backend.store.repositories.retention_repo.prune_expired",
            new=AsyncMock(return_value={}),
        ) as mock_prune:
            await svc.start()
            await asyncio.sleep(0.05)
            await svc.stop()
            return mock_prune

    mock_prune = asyncio.run(_run())
    assert mock_prune.await_count >= 1


def test_loop_survives_prune_error():
    """Budama exception fırlatsa bile döngü ölmez (görev iptal edilene dek yaşar)."""
    from backend.services.db_retention import DbRetentionService

    svc = DbRetentionService(retention_days=180, interval_hours=24, initial_delay=0.0)

    async def _run():
        with patch(
            "backend.store.repositories.retention_repo.prune_expired",
            new=AsyncMock(side_effect=RuntimeError("db kilitli")),
        ):
            await svc.start()
            await asyncio.sleep(0.05)
            alive = svc._task is not None and not svc._task.done()
            await svc.stop()
            return alive

    assert asyncio.run(_run()) is True


def test_stop_without_start_is_safe():
    """start() çağrılmadan stop() çağrılırsa hata olmamalı."""
    from backend.services.db_retention import DbRetentionService
    asyncio.run(DbRetentionService(180, 24).stop())
