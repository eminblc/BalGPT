"""Owner bildirimleri — `/remote-cc/*` için tek nokta (RCC-DETECT-1, SRP).

Önceden her çağrı yeri kendi bildirim helper'ını taşıyordu (`_chat.py`'de üç
tane, `_tools.py`'de `_notify_git_push`, `_tools_files.py`'de `_notify_owner`,
`service.py`'de idle-close) — hepsi aynı beş satırın kopyasıydı ve üçü ortak
bir kusuru paylaşıyordu:

  1. **Kaynak IP yoktu.** Bildirimlerde "uzak görev başladı" yazıyordu ama
     NEREDEN geldiği yazmıyordu. Çalınmış bir client_secret ile owner'in kendi
     makinesi, bildirimlerde birbirinin aynısı görünüyordu.
  2. **Hatalar `logger.debug`'da yutuluyordu.** Messenger kesintisi ile
     "hiç aktivite yok" ayırt edilemiyordu: bildirim gitmiyorsa sessizce
     hiçbir iz kalmıyordu. Artık `logger.warning` (`exc_info`) —
     `outputs/logs/app.log`'da görünür.
  3. Rutin/güvenlik ayrımı her kopyada elle yapılıyordu.

İki sınıf bildirim vardır ve `remote_cc_notify_owner` ayarı YALNIZCA ilkini
kapatır:

  - **routine** — bilgilendirme (job başladı/bitti, tool çağrıldı, dosya
    okundu). Ertelenebilir; `settings.remote_cc_notify_owner=false` ile
    susturulabilir.
  - **security** — ertelenemez uyarı (needs_owner, auth lockout). Ayar ne
    olursa olsun gider; `_chat_notify.py::_notify_owner_needs_owner`'ın önceden
    elle uyguladığı kural buydu.

Kaynak IP'yi çağıran taraf verir (`routers/remote_cc/_request_meta.py`), bu
modül yalnızca mesajın sonuna tek satır olarak ekler — hangi bildirim
tipinin IP taşıyacağına dair karar tek yerde toplanmasın diye değil, IP'nin
BİÇİMİ tek yerde kalsın diye.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class RemoteCcOwnerNotifier:
    """Owner'a `/remote-cc/*` kaynaklı Telegram/WhatsApp bildirimi gönderir."""

    async def routine(self, key: str, *, source_ip: str | None = None, **params) -> None:
        """Bilgilendirme — `settings.remote_cc_notify_owner=false` ise gönderilmez."""
        from ...config import settings

        if not settings.remote_cc_notify_owner:
            return
        await self._send(key, source_ip=source_ip, **params)

    async def security(self, key: str, *, source_ip: str | None = None, **params) -> None:
        """Ertelenemez uyarı — `remote_cc_notify_owner` ayarından BAĞIMSIZ gider."""
        await self._send(key, source_ip=source_ip, **params)

    async def _send(self, key: str, *, source_ip: str | None = None, **params) -> None:
        from ...config import settings

        if not settings.owner_id:
            return
        try:
            from ...adapters.messenger.messenger_factory import get_messenger
            from ...i18n import t

            lang = settings.default_language
            text = t(key, lang, **params)
            if source_ip:
                text = f"{text}\n{t('remote_cc.source_ip_line', lang, ip=source_ip)}"
            await get_messenger().send_text(settings.owner_id, text)
        except Exception:
            # RCC-DETECT-1 (c): `logger.debug` DEĞİL — bildirim sessizce
            # düşerse tespit katmanı kör kalır ve bunu fark etmenin başka
            # yolu yoktur.
            logger.warning("remote_cc: owner bildirimi gönderilemedi (key=%s)", key, exc_info=True)


_notifier: RemoteCcOwnerNotifier | None = None


def get_remote_cc_notifier() -> RemoteCcOwnerNotifier:
    """Modül düzeyinde singleton — `job_service.py` ile aynı erişim deseni."""
    global _notifier
    if _notifier is None:
        _notifier = RemoteCcOwnerNotifier()
    return _notifier


__all__ = ["RemoteCcOwnerNotifier", "get_remote_cc_notifier"]
