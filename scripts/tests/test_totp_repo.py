"""BUG-COR-4 — totp_repo (TOTP brute-force kilidi) testleri.

`test_remote_cc_auth_repo.py`'nin tmp-SQLite fixture deseniyle aynı — gerçek
DB'ye dokunmadan `init_db()` çalıştırılmış geçici bir dosyada test eder.
"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest

_SENDER = "+900000000000"
_TYPE = "owner"


@pytest.fixture
def tmp_db(tmp_path):
    """Her test için temiz geçici SQLite DB; init_db çalıştırılmış."""
    db_file = tmp_path / "test_totp_repo.db"
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store import sqlite_store
        sqlite_store.init_db()
        yield db_file


def _get_lockout(tmp_db, sender=_SENDER):
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.totp_repo import totp_get_lockout
        return asyncio.run(totp_get_lockout(sender, _TYPE))


def _record_failure(tmp_db, sender=_SENDER, lockout_duration=900.0):
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.totp_repo import totp_record_failure
        return asyncio.run(totp_record_failure(sender, _TYPE, lockout_duration))


def test_first_two_failures_do_not_lock(tmp_db):
    assert _record_failure(tmp_db) == (1, 0.0)
    assert _record_failure(tmp_db) == (2, 0.0)


def test_third_failure_locks(tmp_db):
    _record_failure(tmp_db)
    _record_failure(tmp_db)
    before = time.time()
    fail_count, locked_until = _record_failure(tmp_db)
    assert fail_count == 3
    assert locked_until > before


def test_expired_lock_resets_fail_count(tmp_db):
    """BUG-COR-4: kilit süresi dolduktan sonraki ilk yanlış kod yeni kilit
    üretmemeli — sayaç sıfırlanıp 3 deneme hakkı yeniden verilmeli."""
    # Anında sona eren kilit (lockout_duration=0) ile 3 başarısız deneme
    for _ in range(3):
        _record_failure(tmp_db, lockout_duration=0.0)
    _, expired_until = _get_lockout(tmp_db)
    assert expired_until <= time.time()  # kilit süresi doldu

    # Kilit bittikten sonraki ilk hata: yeni serinin 1.'si, kilit YOK
    fail_count, locked_until = _record_failure(tmp_db)
    assert fail_count == 1
    assert locked_until == 0.0

    # Ve tam 3 deneme sonra tekrar kilitlenmeli
    assert _record_failure(tmp_db) == (2, 0.0)
    fail_count, locked_until = _record_failure(tmp_db)
    assert fail_count == 3
    assert locked_until > time.time()


def test_active_lock_is_not_reset(tmp_db):
    """Kilit hâlâ aktifken sayaç sıfırlanmamalı (kilit erken düşmesin)."""
    for _ in range(3):
        _record_failure(tmp_db)
    fail_count, locked_until = _record_failure(tmp_db)
    assert fail_count == 4
    assert locked_until > time.time()
