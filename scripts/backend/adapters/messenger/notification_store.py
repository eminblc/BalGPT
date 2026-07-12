"""Bildirim aynası ring buffer — RWEB-NOTIF-1.

`MirroringMessenger` her giden mesajı buraya yazar; `/remote/api/notifications`
(REST) bu geçmişi web paneline ilk açılışta sunar. Bellek-içi, tek kullanıcı
senaryosuna göre tasarlanmıştır (99-root single-user) — süreç yeniden
başladığında sıfırlanır; kalıcılık gerekmez çünkü Telegram zaten mesajların
asıl kalıcı kopyasını tutar.
"""
from __future__ import annotations

import time
import uuid
from typing import Any

_MAX_NOTIFICATIONS = 100


class NotificationStore:
    """Bellek-içi ring buffer — en fazla `_MAX_NOTIFICATIONS` kayıt tutar."""

    def __init__(self) -> None:
        self._items: list[dict[str, Any]] = []

    def add(self, text: str) -> dict[str, Any]:
        """Yeni bildirim ekler, kapasite aşılırsa en eskisini atar; eklenen kaydı döner."""
        item: dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "text": text,
            "ts": time.time(),
            "read": False,
        }
        self._items.append(item)
        if len(self._items) > _MAX_NOTIFICATIONS:
            self._items.pop(0)
        return item

    def list_recent(self) -> list[dict[str, Any]]:
        """En eski → en yeni sırayla tüm kayıtların kopyasını döner."""
        return list(self._items)

    def unread_count(self) -> int:
        return sum(1 for item in self._items if not item["read"])

    def mark_all_read(self) -> None:
        for item in self._items:
            item["read"] = True


_instance: NotificationStore | None = None


def get_notification_store() -> NotificationStore:
    """Süreç boyunca tek örnek (single-user, bellek-içi)."""
    global _instance
    if _instance is None:
        _instance = NotificationStore()
    return _instance


def reset_notification_store() -> None:
    """Test izolasyonu için singleton'ı sıfırla. Production kodunda çağrılmamalı."""
    global _instance
    _instance = None
