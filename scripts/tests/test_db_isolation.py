"""TEST-DB-ISOLATION-1 — test takımı canlı `data/personal_agent.db`'ye yazmasın.

`conftest.py::_isolated_store_db` her testte `store._connection._resolve_db_path`'i
şeması kurulmuş geçici bir DB'ye çevirir. Bu dosya o yalıtımın bozulmadığını sabitler:
yol depo içi `data/`'ya işaret etmez, mock'lanmamış bir depo çağrısı geçici DB'ye
yazar, kendi DB'sini patch'leyen testler yine üzerine yazabilir.

Canlı DB'nin mtime/hash'i bilerek koruma ölçütü yapılmadı: sunucuda testler canlı
dizinde koşar ve canlı servis aynı dosyaya meşru olarak yazar (kararsız olurdu).
Kararlı ölçüt: bağlantının gerçekte açtığı dosya yolu (`PRAGMA database_list`).
"""
from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import patch

from backend.store import _connection

# Depo içi canlı veri dizini — conftest'ten bağımsız, modül dosyasından türetilir
# (`_connection.py` → store → backend → scripts → 99-root).
_REPO_DATA_DIR = Path(_connection.__file__).resolve().parents[3] / "data"


def _is_inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _opened_db_file() -> Path:
    """`_conn()`'un gerçekte açtığı DB dosyasının yolu."""
    with _connection._conn() as con:
        row = con.execute("PRAGMA database_list").fetchone()
    return Path(row["file"])


def test_resolved_db_path_is_outside_repo_data_dir():
    assert not _is_inside(_connection._resolve_db_path(), _REPO_DATA_DIR)


def test_conn_opens_a_file_outside_repo_data_dir():
    assert not _is_inside(_opened_db_file(), _REPO_DATA_DIR)


def test_unmocked_repo_call_writes_to_isolated_schema_db():
    """BUG-DATA-4 senaryosu: `agent_run_create` mock'lanmadan çağrılır (scheduler
    testlerindeki gibi) — şema hazır geçici DB'ye yazılır, depo `data/`'sına değil."""
    from backend.store.repositories.agent_run_repo import agent_run_create

    run_id = asyncio.run(agent_run_create("scheduler_cron", "isolation-session"))

    assert run_id
    db_file = _opened_db_file()
    assert not _is_inside(db_file, _REPO_DATA_DIR)
    with sqlite3.connect(str(db_file)) as con:
        count = con.execute("SELECT COUNT(*) FROM agent_runs WHERE id = ?", (run_id,)).fetchone()[0]
    assert count == 1


def test_isolated_db_has_migrated_schema():
    with _connection._conn() as con:
        tables = {r["name"] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"projects", "agent_runs", "remote_cc_jobs"} <= tables


def test_isolated_db_starts_empty_each_test_a():
    """Önceki testin satırı sızmaz (a/b çifti: sıra bağımsız, ikisi de 0 görmeli)."""
    _insert_marker_row_and_expect_clean_start()


def test_isolated_db_starts_empty_each_test_b():
    _insert_marker_row_and_expect_clean_start()


def _insert_marker_row_and_expect_clean_start():
    with _connection._conn() as con:
        before = con.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0]
        con.execute(
            "INSERT INTO agent_runs (id, agent_type, session_id, status, created_at) "
            "VALUES ('marker', 'x', 's', 'running', 0)"
        )
    assert before == 0


def test_per_test_patch_still_overrides_isolation(tmp_path):
    own = tmp_path / "own.db"
    with patch("backend.store._connection._resolve_db_path", return_value=own):
        assert _connection._resolve_db_path() == own
        assert _opened_db_file().resolve() == own.resolve()
    assert _connection._resolve_db_path() != own


def test_backup_importer_resolves_isolated_path_too():
    """`_db_importer` ismi doğrudan import eder; yalıtım onu da kapsamalı."""
    from backend.features.backup import _db_importer

    assert not _is_inside(_db_importer._resolve_db_path(), _REPO_DATA_DIR)


def test_scheduler_db_dir_follows_isolation():
    """scheduler.db konumu `_resolve_db_path().parent`'ten türetilir → depo `data/`'sı değil."""
    assert not _is_inside(_connection._resolve_db_path().parent, _REPO_DATA_DIR)


def test_import_time_layer_is_outside_repo_data_dir(request):
    """`backend.guards` DedupGuard'ı İMPORT sırasında DB okur (toplama aşaması, fixture
    öncesi) — conftest import'unda kurulan ilk yalıtım katmanı da depo `data/`'sı dışında."""
    conftest = next(
        p for p in request.config.pluginmanager.get_plugins() if hasattr(p, "_STORE_IMPORT_TIME_DB")
    )
    assert not _is_inside(conftest._STORE_IMPORT_TIME_DB, _REPO_DATA_DIR)
    assert not _is_inside(conftest._STORE_SCHEMA_TEMPLATE, _REPO_DATA_DIR)
    assert conftest._STORE_IMPORT_TIME_DB.exists()
