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
