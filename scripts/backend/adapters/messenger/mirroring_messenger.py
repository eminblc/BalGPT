"""Birincil messenger'ı saran bildirim aynası decorator'ı — RWEB-NOTIF-1.

`messenger_factory.get_messenger()` non-web yolunda (aktif web chat oturumu
YOKKEN) döndürülen instance'ı sarar: her giden `send_text/send_buttons/
send_list/send_image/send_video/send_document` çağrısının özet metnini
`NotificationStore`'a yazar ve bağlı `/remote/ws/notifications` soketlerine
push eder, ardından çağrıyı olduğu gibi sarılan (`inner`) messenger'a devreder.

Web-origin yanıtlar zaten `get_web_messenger()` üzerinden (bu decorator'ın
SARMADIĞI ayrı bir singleton) gittiğinden ayna çift kayıt yapmaz — yalnızca
gerçek WhatsApp/Telegram trafiğini yakalar.

RVOICE-7 (plan §5.7): her aynalanan mesaj ayrıca `VoiceAnnouncer.announce_system()`
ile sesli oturuma da seslendirilir (`kind="system"`) — sesli WS bağlantısı açık
ve pasif mod kapalıysa. Aksi halde (bağlantı yok/pasif mod) no-op; best-effort,
asıl bildirim/mesaj akışını asla bloklamaz/başarısız kılmaz.

OCP: mevcut messenger sınıflarına (WhatsAppMessenger/TelegramMessenger/...)
dokunulmadan decorator ile genişletilir. `supports_interactive_buttons` /
`supports_media` bayrakları sarılan instance'tan yansıtılır ki
`isinstance(messenger, InteractiveMessenger|MediaMessenger)` kontrolleri
(bkz. `adapters/messenger/__init__.py` docstring) decorator üzerinde de aynı
şekilde çalışsın.
"""
from __future__ import annotations

import logging
from typing import Any

from ...guards.runtime_state import get_active_remote_sockets
from .notification_store import get_notification_store

logger = logging.getLogger(__name__)

_NOTIFICATION_SOCKET_KIND = "notification"


class MirroringMessenger:
    """Sarılan (`inner`) messenger'a delege eder, ayrıca her mesajı aynalar."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.supports_interactive_buttons = getattr(inner, "supports_interactive_buttons", False)
        self.supports_media = getattr(inner, "supports_media", False)

    async def send_text(self, to: str, text: str) -> None:
        await self._mirror(text)
        await self.inner.send_text(to, text)

    async def send_buttons(self, to: str, text: str, buttons: list[dict]) -> None:
        await self._mirror(text)
        await self.inner.send_buttons(to, text, buttons)

    async def send_list(self, to: str, text: str, sections: list[dict]) -> None:
        await self._mirror(text or "(liste)")
        await self.inner.send_list(to, text, sections)

    async def send_typing(self, to: str) -> None:
        # Aynalanmaz — geçici gösterge, bildirim geçmişinde anlamsız.
        if hasattr(self.inner, "send_typing"):
            await self.inner.send_typing(to)

    async def send_image(self, to: str, source: str, caption: str = "") -> None:
        await self._mirror(caption or "(görsel)")
        await self.inner.send_image(to, source, caption=caption)

    async def send_video(self, to: str, source: str, caption: str = "") -> None:
        await self._mirror(caption or "(video)")
        await self.inner.send_video(to, source, caption=caption)

    async def send_document(self, to: str, source: str, filename: str, caption: str = "") -> None:
        await self._mirror(caption or filename)
        await self.inner.send_document(to, source, filename, caption=caption)

    async def _mirror(self, text: str) -> None:
        """Notification'ı store'a yazar, bağlı WS'lere push eder ve sesli oturuma seslendirir
        (best-effort, ana gönderimi engellemez)."""
        try:
            item = get_notification_store().add(text)
        except Exception as exc:
            logger.warning("MirroringMessenger: bildirim kaydı başarısız: %s", exc)
            return
        for ws in get_active_remote_sockets(_NOTIFICATION_SOCKET_KIND):
            try:
                await ws.send_json({"type": "notification", "notification": item})
            except Exception as exc:
                logger.debug("MirroringMessenger: WS push başarısız (görmezden geliniyor): %s", exc)
        try:
            from ...features.voice.announcer import get_voice_announcer
            await get_voice_announcer().announce_system(text)
        except Exception as exc:
            logger.debug("MirroringMessenger: sesli duyuru başarısız (görmezden geliniyor): %s", exc)
