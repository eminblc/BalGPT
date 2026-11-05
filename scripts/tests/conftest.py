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

from unittest.mock import AsyncMock

import pytest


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
