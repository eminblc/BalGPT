"""Pytest genelinde messenger tekilini mock'lar.

Settings gerçek `scripts/backend/.env`'den okunur — testler ayrı bir ortam
kullanmaz. Bu yüzden mock'lanmadan `get_messenger()` gerçek
TelegramMessenger/WhatsAppMessenger döner ve `.send_text()` çağıran her test
(doğrudan bu davranışı hedeflemese bile) canlı Telegram/WhatsApp API'sine
istek atar. Her test dosyasının kendi başına `get_messenger` çağrı noktasını
patch'lemesi güvenilmez — bu autouse fixture tek nokta olarak singleton'ı
(`messenger_factory._instance`) baştan mock'a çevirir; test dosyaları kendi
`get_messenger`/`_instance` fixture'larıyla bunun üzerine yazabilir (ör.
`test_adapters_messenger.py`'nin `reset_messenger_singleton`'ı), bu durumda
o dosyanın kendi izolasyonu geçerli olur.
"""
from __future__ import annotations

import atexit
import shutil
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

# ── TEST-DB-ISOLATION-1: depo DB'si — import anından itibaren geçici dizine ──────
# `backend.guards` gibi modüller İMPORT sırasında DB okur (DedupGuard → `_conn()`); bu
# toplama aşamasında olur, autouse fixture'lardan önce. O yüzden yalıtımın ilk katmanı
# conftest import'unda kurulur: oturum boyunca geçerli geçici dizin, şemalı şablon DB
# (şema kodu tek kaynak: `sqlite_store.init_db` + `init_db_migrations`) ve import-zamanı
# DB'si (şablonun kopyası). Test başına ikinci katman `_isolated_store_db`'dedir.
_STORE_TMP_DIR = Path(tempfile.mkdtemp(prefix="root99-test-db-"))
atexit.register(shutil.rmtree, _STORE_TMP_DIR, ignore_errors=True)
_STORE_SCHEMA_TEMPLATE = _STORE_TMP_DIR / "schema-template.db"
_STORE_IMPORT_TIME_DB = _STORE_TMP_DIR / "import-time" / "personal_agent.db"


def _install_session_level_db_isolation() -> None:
    from backend.store import _connection, sqlite_store

    _connection._resolve_db_path = lambda: _STORE_SCHEMA_TEMPLATE
    sqlite_store._resolve_db_path = _connection._resolve_db_path
    sqlite_store.init_db()
    sqlite_store.init_db_migrations()
    _STORE_IMPORT_TIME_DB.parent.mkdir()
    shutil.copyfile(_STORE_SCHEMA_TEMPLATE, _STORE_IMPORT_TIME_DB)
    _connection._resolve_db_path = lambda: _STORE_IMPORT_TIME_DB
    sqlite_store._resolve_db_path = _connection._resolve_db_path


_install_session_level_db_isolation()


@pytest.fixture(autouse=True)
def _no_real_messenger_sends():
    from backend.adapters.messenger import messenger_factory

    mock = AsyncMock()
    mock.supports_interactive_buttons = True
    mock.supports_media = True
    messenger_factory.set_messenger(mock)
    yield mock
    messenger_factory.reset_messenger()


@pytest.fixture(autouse=True)
def _no_stt_prewarm_on_connect(monkeypatch):
    """RVOICE-STT-PREWARM-1: `voice_ws` bağlanınca gerçek STT worker'ı spawn etmesin.
    Isınmayı sınayan testler (`test_voice_stt_prewarm.py`) ayarı kendisi açar."""
    from backend.config import settings

    monkeypatch.setattr(settings, "voice_stt_prewarm_on_connect", False)


@pytest.fixture(autouse=True)
def _isolated_last_settings(monkeypatch, tmp_path):
    """EXEC-LAST-SETTINGS-1: sihirbaz testleri başlatma kaydını gerçek `data/`ya yazmasın
    (sunucuda testler canlı dizinde koşar; sahte proje kaydı "en son ayar" olmasın)."""
    from backend.features.backlog_executor import _last_settings

    monkeypatch.setattr(_last_settings, "_data_dir", lambda: tmp_path / "last_settings_data")


@pytest.fixture(autouse=True)
def _pinned_parallel_limits(monkeypatch):
    """EXEC-PARALLEL-HW-1: paralel sınırı donanımdan + `.env`'den hesaplanır; testler
    makineden bağımsız olsun diye 2026-10-08 sunucusunun değerine (15 GB / 16 iş
    parçacığı → 6 / onay > 4 / ★3) sabitlenir. Başka değer isteyen test `_active`'i
    kendisi monkeypatch'ler."""
    from backend.features.backlog_executor import parallel_policy as pp

    limits = pp.ParallelLimits.from_resources(pp.FALLBACK_RAM_GB, pp.FALLBACK_CPU_THREADS)
    monkeypatch.setattr(pp, "_active", limits)
    yield limits


@pytest.fixture(autouse=True)
def _isolated_store_db(monkeypatch, tmp_path_factory):
    """TEST-DB-ISOLATION-1 (BUG-DATA-4): mock'lanmamış bir depo/servis çağrısı canlı
    `data/personal_agent.db`'ye yazmasın. `_resolve_db_path` her testte şemalı, boş bir
    geçici DB'ye (ve `scheduler.db` gibi komşu dosyalar o geçici dizine) çevrilir.
    Kendi DB'sini `patch("backend.store._connection._resolve_db_path", …)` ile veren
    testler bunun üzerine yazabilir; `_resolve_db_path`'i adıyla import eden modüller
    de aynı sahte yola bağlanır."""
    from backend.features.backup import _db_importer
    from backend.store import _connection, sqlite_store

    # `tmp_path` değil ayrı dizin: testler kendi `tmp_path`'inin içeriğini sayıp doğruluyor.
    db_dir = tmp_path_factory.mktemp("isolated_store_data")
    db_file = db_dir / "personal_agent.db"
    shutil.copyfile(_STORE_SCHEMA_TEMPLATE, db_file)

    def _isolated_db_path():
        return db_file

    monkeypatch.setattr(_connection, "_resolve_db_path", _isolated_db_path)
    monkeypatch.setattr(sqlite_store, "_resolve_db_path", _isolated_db_path)
    monkeypatch.setattr(_db_importer, "_resolve_db_path", _isolated_db_path)
    yield db_file
