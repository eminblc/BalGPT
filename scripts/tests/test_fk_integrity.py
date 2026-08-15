"""BUG-DATA-4 — referans bütünlüğü testleri.

`PRAGMA foreign_keys` SQLite'ta bağlantı başına ve varsayılan olarak KAPALI'dır.
Bu proje şemasında `REFERENCES` bildirimleri baştan beri vardı ama pragma hiç
açılmadığı için uygulanmıyordu: silinen bir projenin `work_plans` / `agent_runs`
satırları var olmayan bir `project_id`'ye işaret etmeye devam ediyordu.

Kapsam:
  - pragma'nın gerçekten açık olduğu (ve import yolunda kapatılabildiği),
  - proje/görev silmenin yetim satır bırakmadığı,
  - budamanın (retention) bağlı job kayıtları yüzünden düşmediği,
  - birikmiş yetim satırları temizleyen migration.
"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest


@pytest.fixture
def tmp_db(tmp_path):
    """Her test için temiz geçici SQLite DB; şema kurulmuş."""
    db_file = tmp_path / "test_fk.db"
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store import sqlite_store
        sqlite_store.init_db()
        yield db_file


def _seed(db_file, project_id="proj-a", task_id="task-a", plan_id="plan-1", run_id="run-1"):
    """Bir proje + görev ve bunlara bağlı plan/run kayıtları oluşturur."""
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store._connection import _conn
        now = time.time()
        with _conn() as con:
            con.execute(
                "INSERT INTO projects (id,name,path,created_at,updated_at) VALUES (?,?,?,?,?)",
                (project_id, "Proje A", "/tmp/proje-a", now, now),
            )
            con.execute(
                "INSERT INTO scheduled_tasks (id,description,action_type) VALUES (?,?,?)",
                (task_id, "Görev", "send_message"),
            )
            con.execute(
                "INSERT INTO work_plans (id,title,created_at,project_id) VALUES (?,?,?,?)",
                (plan_id, "Plan", now, project_id),
            )
            con.execute(
                "INSERT INTO agent_runs (id,agent_type,session_id,created_at,project_id,task_id) "
                "VALUES (?,?,?,?,?,?)",
                (run_id, "test", "sess-1", now, project_id, task_id),
            )


def _fk_violations(db_file) -> list:
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store._connection import _conn
        with _conn() as con:
            return con.execute("PRAGMA foreign_key_check").fetchall()


# ── pragma'nın kendisi ────────────────────────────────────────────

def test_foreign_keys_pragma_on_by_default(tmp_db):
    """`_conn()` bağlantıları foreign key zorlamasıyla açılır."""
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store._connection import _conn
        with _conn() as con:
            assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_foreign_keys_pragma_can_be_disabled_for_bulk_restore(tmp_db):
    """Toplu geri yükleme (`/import`) zorlamayı kapatabilmeli."""
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store._connection import _conn
        with _conn(foreign_keys=False) as con:
            assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 0


def test_dangling_reference_insert_is_rejected(tmp_db):
    """Var olmayan bir projeye bağlı plan INSERT'i artık reddedilir."""
    import sqlite3
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store._connection import _conn
        with pytest.raises(sqlite3.IntegrityError):
            with _conn() as con:
                con.execute(
                    "INSERT INTO work_plans (id,title,created_at,project_id) VALUES (?,?,?,?)",
                    ("plan-x", "Plan", time.time(), "yok-boyle-proje"),
                )


# ── asıl hata: proje silme yetim kayıt bırakıyordu ────────────────

def test_project_delete_leaves_no_orphans(tmp_db):
    _seed(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.project_repo import project_delete
        assert asyncio.run(project_delete("proj-a")) is True

    assert _fk_violations(tmp_db) == []


def test_project_delete_preserves_child_rows(tmp_db):
    """Plan/run kayıtları silinmez — yalnızca project_id NULL'lanır (denetim verisi)."""
    _seed(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.project_repo import project_delete
        asyncio.run(project_delete("proj-a"))

        from backend.store._connection import _conn
        with _conn() as con:
            plan = con.execute("SELECT * FROM work_plans WHERE id='plan-1'").fetchone()
            run = con.execute("SELECT * FROM agent_runs WHERE id='run-1'").fetchone()

    assert plan is not None and plan["project_id"] is None
    assert run is not None and run["project_id"] is None
    # Görev silinmediği için task_id bağı korunmalı
    assert run["task_id"] == "task-a"


def test_project_delete_returns_false_for_unknown_id(tmp_db):
    """Var olmayan proje: çocuk temizliği eklenmiş olsa da dönüş değeri değişmez."""
    _seed(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.project_repo import project_delete
        assert asyncio.run(project_delete("yok")) is False


def test_project_delete_only_detaches_its_own_children(tmp_db):
    """Başka projeye ait plan/run kayıtlarına dokunulmaz."""
    _seed(tmp_db, project_id="proj-a", task_id="task-a")
    _seed(tmp_db, project_id="proj-b", task_id="task-b", plan_id="plan-b", run_id="run-b")
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store._connection import _conn
        from backend.store.repositories.project_repo import project_delete
        asyncio.run(project_delete("proj-a"))
        with _conn() as con:
            kept = con.execute("SELECT * FROM work_plans WHERE id='plan-b'").fetchone()
            kept_run = con.execute("SELECT * FROM agent_runs WHERE id='run-b'").fetchone()

    assert kept["project_id"] == "proj-b"
    assert kept_run["project_id"] == "proj-b"


# ── görev silme ───────────────────────────────────────────────────

def test_task_delete_leaves_no_orphans(tmp_db):
    _seed(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.task_repo import task_delete
        asyncio.run(task_delete("task-a"))

        from backend.store._connection import _conn
        with _conn() as con:
            run = con.execute("SELECT * FROM agent_runs WHERE id='run-1'").fetchone()

    assert _fk_violations(tmp_db) == []
    # Run geçmişi korunur, yalnızca görev bağı kopar
    assert run is not None and run["task_id"] is None
    assert run["project_id"] == "proj-a"


# ── retention budaması ────────────────────────────────────────────

def test_prune_expired_detaches_jobs_before_deleting_runs(tmp_db):
    """agent_runs budanırken bağlı remote_cc_jobs kaydı budamayı düşürmemeli."""
    _seed(tmp_db)
    old = time.time() - 400 * 86400
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store._connection import _conn
        with _conn() as con:
            con.execute("UPDATE agent_runs SET created_at=?, status='done' WHERE id='run-1'", (old,))
            con.execute(
                "INSERT INTO remote_cc_jobs (id,job_type,run_id,created_at) VALUES (?,?,?,?)",
                ("job-1", "tool", "run-1", old),
            )
        from backend.store.repositories.retention_repo import prune_expired
        deleted = asyncio.run(prune_expired(30))
        with _conn() as con:
            job = con.execute("SELECT * FROM remote_cc_jobs WHERE id='job-1'").fetchone()

    assert deleted.get("agent_runs") == 1
    # Job kaydı yaşar, yalnızca kopan referans NULL'lanır
    assert job is not None and job["run_id"] is None
    assert _fk_violations(tmp_db) == []


def test_prune_expired_keeps_running_run_and_its_job_link(tmp_db):
    """Korunan (running) run'ın job bağı koparılmamalı."""
    _seed(tmp_db)
    old = time.time() - 400 * 86400
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store._connection import _conn
        with _conn() as con:
            con.execute(
                "UPDATE agent_runs SET created_at=?, status='running' WHERE id='run-1'", (old,)
            )
            con.execute(
                "INSERT INTO remote_cc_jobs (id,job_type,run_id,created_at) VALUES (?,?,?,?)",
                ("job-1", "tool", "run-1", old),
            )
        from backend.store.repositories.retention_repo import prune_expired
        asyncio.run(prune_expired(30))
        with _conn() as con:
            job = con.execute("SELECT * FROM remote_cc_jobs WHERE id='job-1'").fetchone()

    assert job["run_id"] == "run-1"


# ── birikmiş yetim satırları temizleyen migration ──────────────────

def test_migration_nulls_pre_existing_orphans(tmp_db):
    """Pragma kapalıyken birikmiş yetim referanslar bir kez temizlenir."""
    _seed(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store._connection import _conn
        from backend.store import sqlite_store

        # Zorlama kapalıyken ebeveynleri sil — eski davranışı taklit eder
        with _conn(foreign_keys=False) as con:
            con.execute("DELETE FROM projects WHERE id='proj-a'")
            con.execute("DELETE FROM scheduled_tasks WHERE id='task-a'")
        assert _fk_violations(tmp_db) != []

        sqlite_store.init_db_migrations()

        with _conn() as con:
            plan = con.execute("SELECT * FROM work_plans WHERE id='plan-1'").fetchone()
            run = con.execute("SELECT * FROM agent_runs WHERE id='run-1'").fetchone()

    assert _fk_violations(tmp_db) == []
    assert plan["project_id"] is None
    assert run["project_id"] is None and run["task_id"] is None


def test_migration_is_idempotent_and_keeps_valid_links(tmp_db):
    """Geçerli referanslar migration'dan etkilenmez; iki kez çalışmak güvenli."""
    _seed(tmp_db)
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store import sqlite_store
        from backend.store._connection import _conn

        sqlite_store.init_db_migrations()
        sqlite_store.init_db_migrations()

        with _conn() as con:
            run = con.execute("SELECT * FROM agent_runs WHERE id='run-1'").fetchone()

    assert run["project_id"] == "proj-a"
    assert run["task_id"] == "task-a"
