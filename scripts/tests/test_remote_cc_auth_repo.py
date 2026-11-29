"""RCC-6 — remote_cc_auth_repo (client_credentials başarısız deneme kilidi) testleri.

`test_remote_cc_jobs.py`'nin tmp-SQLite fixture deseniyle aynı — gerçek DB'ye
dokunmadan `init_db()` çalıştırılmış geçici bir dosyada test eder.
"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest


@pytest.fixture
def tmp_db(tmp_path):
    """Her test için temiz geçici SQLite DB; init_db çalıştırılmış."""
    db_file = tmp_path / "test_remote_cc_auth_repo.db"
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store import sqlite_store
        sqlite_store.init_db()
        yield db_file


def _get_lockout(tmp_db, ip="1.2.3.4"):
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_auth_repo import remote_cc_auth_get_lockout
        return asyncio.run(remote_cc_auth_get_lockout(ip))


def _record_failure(tmp_db, ip="1.2.3.4"):
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_auth_repo import remote_cc_auth_record_failure
        return asyncio.run(remote_cc_auth_record_failure(ip))


def _reset_lockout(tmp_db, ip="1.2.3.4"):
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.repositories.remote_cc_auth_repo import remote_cc_auth_reset_lockout
        asyncio.run(remote_cc_auth_reset_lockout(ip))


def test_get_lockout_unknown_ip_returns_zeros(tmp_db):
    assert _get_lockout(tmp_db) == (0, 0.0)


def test_first_failure_does_not_lock(tmp_db):
    fail_count, locked_until = _record_failure(tmp_db)
    assert fail_count == 1
    assert locked_until == 0.0


def test_second_failure_does_not_lock(tmp_db):
    _record_failure(tmp_db)
    fail_count, locked_until = _record_failure(tmp_db)
    assert fail_count == 2
    assert locked_until == 0.0


def test_third_failure_locks(tmp_db):
    _record_failure(tmp_db)
    _record_failure(tmp_db)
    before = time.time()
    fail_count, locked_until = _record_failure(tmp_db)
    assert fail_count == 3
    assert locked_until > before


def test_lockout_persists_across_get_calls(tmp_db):
    _record_failure(tmp_db)
    _record_failure(tmp_db)
    _record_failure(tmp_db)
    fail_count, locked_until = _get_lockout(tmp_db)
    assert fail_count == 3
    assert locked_until > time.time()


def test_different_ips_tracked_independently(tmp_db):
    _record_failure(tmp_db, ip="1.1.1.1")
    _record_failure(tmp_db, ip="1.1.1.1")
    _record_failure(tmp_db, ip="1.1.1.1")
    other_fail_count, other_locked_until = _get_lockout(tmp_db, ip="2.2.2.2")
    assert other_fail_count == 0
    assert other_locked_until == 0.0
    locked_fail_count, locked_until = _get_lockout(tmp_db, ip="1.1.1.1")
    assert locked_fail_count == 3
    assert locked_until > time.time()


def test_reset_lockout_clears_record(tmp_db):
    _record_failure(tmp_db)
    _record_failure(tmp_db)
    _record_failure(tmp_db)
    _reset_lockout(tmp_db)
    assert _get_lockout(tmp_db) == (0, 0.0)


def test_failure_during_active_lock_keeps_incrementing_and_slides_lock(tmp_db):
    """`_auth.py` kilitliyken `record_failure`'ı bir daha ÇAĞIRMAZ (önce lockout
    kontrolü yapılır) — ama repo'nun kendisi kilit HÂLÂ AKTİFKEN çağrılırsa
    fail_count büyümeye devam eder ve `locked_until` her çağrıda
    `now + _LOCK_SECONDS`'a yenilenir (sliding lockout) — bu saf SQL katmanının
    davranışıdır, repo seviyesinde doğrulanır. Süresi dolmuş kilit için bkz.
    `test_failure_after_expired_lock_starts_new_series`."""
    _record_failure(tmp_db)
    _record_failure(tmp_db)
    _, first_locked_until = _record_failure(tmp_db)
    fail_count, second_locked_until = _record_failure(tmp_db)
    assert fail_count == 4
    assert second_locked_until >= first_locked_until


def _record_failure_with_instant_expiry(tmp_db, ip="1.2.3.4"):
    """Kilit süresini 0'a indirerek anında sona eren bir kilit üret."""
    with patch(
        "backend.store.repositories.remote_cc_auth_repo._LOCK_SECONDS", 0,
    ):
        return _record_failure(tmp_db, ip=ip)


def test_failure_after_expired_lock_starts_new_series(tmp_db):
    """RCC-AUTH-LOCKOUT-RESET-1 (`totp_repo.py` BUG-COR-4 ikizi): kilit süresi
    dolduktan sonraki ilk hatalı deneme yeni bir 15 dk kilit (ve owner'a yeni
    kilit bildirimi) üretmemeli — sayaç sıfırlanıp 3 deneme hakkı geri gelmeli."""
    for _ in range(3):
        _record_failure_with_instant_expiry(tmp_db)
    fail_count, expired_until = _get_lockout(tmp_db)
    assert fail_count == 3
    assert 0 < expired_until <= time.time()  # kilit kurulmuştu, süresi doldu

    # Kilit bittikten sonraki ilk hata: yeni serinin 1.'si, kilit YOK
    assert _record_failure(tmp_db) == (1, 0.0)

    # Ve tam 3 deneme sonra yeniden kilitlenmeli
    assert _record_failure(tmp_db) == (2, 0.0)
    fail_count, locked_until = _record_failure(tmp_db)
    assert fail_count == 3
    assert locked_until > time.time()


def test_expired_lock_reset_is_per_ip(tmp_db):
    """Bir IP'nin süresi dolmuş kilidinin sıfırlanması başka IP'nin aktif
    kilidini etkilemez."""
    for _ in range(3):
        _record_failure_with_instant_expiry(tmp_db, ip="1.1.1.1")
    for _ in range(3):
        _record_failure(tmp_db, ip="2.2.2.2")

    assert _record_failure(tmp_db, ip="1.1.1.1") == (1, 0.0)
    fail_count, locked_until = _get_lockout(tmp_db, ip="2.2.2.2")
    assert fail_count == 3
    assert locked_until > time.time()
