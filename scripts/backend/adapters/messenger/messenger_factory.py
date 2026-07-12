"""Messenger factory — MESSENGER_TYPE env değerine göre uygun adaptörü döndürür.

OCP-5: _MESSENGERS dict registry — yeni platform = yeni dosya + register_messenger() çağrısı.
llm_factory.py ile aynı pattern.

Singleton instance döndürür; uygulama boyunca tek örnek kullanılır.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ...config import settings
from ...guards.runtime_state import get_active_web_session_id
from .whatsapp_messenger import WhatsAppMessenger
from .telegram_messenger import TelegramMessenger
from .cli_messenger import CLIMessenger
from .web_messenger import WebMessenger
from .voice_messenger import VoiceMessenger
from .mirroring_messenger import MirroringMessenger

if TYPE_CHECKING:
    from . import AbstractMessenger

logger = logging.getLogger(__name__)

_instance: AbstractMessenger | None = None

_MESSENGERS: dict[str, type] = {
    "whatsapp": WhatsAppMessenger,
    "telegram": TelegramMessenger,
    "cli":      CLIMessenger,
    "web":      WebMessenger,
}

# REMOTE-5: `get_messenger()` MESSENGER_TYPE'a göre TEK bir singleton döndürür
# (whatsapp/telegram/cli/web arasından). Remote web istemcisi (`/remote/ws`) ise
# ayrı bir kanaldır ve birincil kanalla (örn. Telegram) AYNI ANDA çalışabilmesi
# gerekir — bu yüzden `WebMessenger` için MESSENGER_TYPE seçiminden bağımsız,
# kendi başına ayrı bir singleton tutulur (get_web_messenger).
_web_instance: WebMessenger | None = None

# RVOICE-3: `/remote/voice/ws` de aynı sebeple ayrı bir singleton tutar —
# `web_channel_context` bir `web_voice_*` session_id'siyle aktifken
# `get_messenger()` bu adaptörü döner (chat WS'in "web_*" session'ları için
# `get_web_messenger()` dönmesiyle simetrik, bkz. aşağıda).
_VOICE_SESSION_PREFIX = "web_voice_"
_voice_instance: VoiceMessenger | None = None


def register_messenger(name: str, cls: type) -> None:
    """Yeni messenger backend'i kaydet (OCP: mevcut kodu değiştirmeden genişletme)."""
    _MESSENGERS[name] = cls


def get_messenger() -> AbstractMessenger:
    """Yapılandırılmış messenger adaptörünü döndür (singleton).

    Thread/coroutine safety: GIL koruması altında double-check pattern.
    Hızlı yol (instance mevcut) lock almadan çalışır; ilk oluşturma iç kontrol ile korunur.

    RWEB-NOTIF-1: Bu (non-web) yolda döndürülen instance `MirroringMessenger`
    ile sarılıdır — her giden mesaj web paneli bildirim aynasına da yazılır.
    Aktif web chat oturumu varsa yukarıda `get_web_messenger()` döner (SARILMAZ);
    böylece web-origin yanıtlar çift kayıt olmaz (bkz. mirroring_messenger.py).

    RVOICE-3: Aktif oturum `web_voice_*` önekliyse (bkz. `routers/remote/_voice.py`
    `web_channel_context`) bunun yerine `get_voice_messenger()` döner — sesli
    görevin yanıtı TTS token'larıyla birlikte voice WS'ine gider, chat WS'ine değil.
    """
    active_session = get_active_web_session_id()
    if active_session is not None:
        if active_session.startswith(_VOICE_SESSION_PREFIX):
            return get_voice_messenger()
        return get_web_messenger()

    global _instance
    # Hızlı yol: zaten oluşturulmuşsa hemen dön
    if _instance is not None:
        return _instance

    messenger_type = settings.messenger_type.lower()
    cls = _MESSENGERS.get(messenger_type)
    if cls is None:
        if settings.environment == "production":
            raise ValueError(
                f"Bilinmeyen MESSENGER_TYPE={messenger_type!r}. "
                "Geçerli değerler: whatsapp, telegram, cli"
            )
        logger.warning(
            "Bilinmeyen MESSENGER_TYPE=%r — varsayılan 'whatsapp' kullanılıyor",
            messenger_type,
        )
        cls = WhatsAppMessenger

    # GIL koruması: CPython'da global atama atomik — aynı anda iki coroutine
    # buraya girerse aynı tip instance oluşur, gereksiz yeniden oluşturma zararsız
    if _instance is None:
        _instance = MirroringMessenger(cls())
        logger.info("Messenger: %s (mirrored)", cls.__name__)
    return _instance


def set_messenger(instance: AbstractMessenger) -> None:
    """Test enjeksiyonu için singleton'ı override et.

    Kullanım (pytest):
        set_messenger(mock_messenger)
        yield
        reset_messenger()

    Production kodunda çağrılmamalı.
    """
    global _instance
    _instance = instance


def reset_messenger() -> None:
    """Test izolasyonu için singleton'ı sıfırla — bir sonraki get_messenger() yeniden oluşturur.

    Production kodunda çağrılmamalı.
    """
    global _instance
    _instance = None


def get_web_messenger() -> WebMessenger:
    """Remote web istemcisi (`/remote/ws`) için AYRI singleton döndürür (REMOTE-5).

    `get_messenger()`'dan bağımsızdır — MESSENGER_TYPE ne olursa olsun (whatsapp/
    telegram/cli) her zaman kullanılabilir; böylece Telegram + web paralel çalışabilir.
    """
    global _web_instance
    if _web_instance is None:
        _web_instance = WebMessenger()
    return _web_instance


def set_web_messenger(instance: WebMessenger) -> None:
    """Test enjeksiyonu için web singleton'ını override et. Production kodunda çağrılmamalı."""
    global _web_instance
    _web_instance = instance


def reset_web_messenger() -> None:
    """Test izolasyonu için web singleton'ını sıfırla. Production kodunda çağrılmamalı."""
    global _web_instance
    _web_instance = None


def get_voice_messenger() -> VoiceMessenger:
    """Sesli asistan WS'i (`/remote/voice/ws`) için AYRI singleton döndürür (RVOICE-3).

    `get_web_messenger()` ile aynı gerekçe: MESSENGER_TYPE'tan bağımsız, chat
    ve Telegram ile paralel çalışabilir.
    """
    global _voice_instance
    if _voice_instance is None:
        _voice_instance = VoiceMessenger()
    return _voice_instance


def set_voice_messenger(instance: VoiceMessenger) -> None:
    """Test enjeksiyonu için voice singleton'ını override et. Production kodunda çağrılmamalı."""
    global _voice_instance
    _voice_instance = instance


def reset_voice_messenger() -> None:
    """Test izolasyonu için voice singleton'ını sıfırla. Production kodunda çağrılmamalı."""
    global _voice_instance
    _voice_instance = None
