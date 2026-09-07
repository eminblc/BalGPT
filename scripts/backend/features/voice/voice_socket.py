"""VoiceSocket — `/remote/voice/ws` bağlantısı için yazım-serileştirici sarmalayıcı (RVOICE-AUDIT-001).

Neden var: aynı Starlette `WebSocket` nesnesine üç ayrı yerden eşzamanlı
`send_json()` gidiyor — (1) `voice_ws` receive loop'u (`state`/`transcript`/
`error`), (2) paralel `web_voice_*` görevlerinin `VoiceMessenger._deliver()`
push'u, (3) `VoiceAnnouncer._push()` (backlog ilerleme/sistem bildirimi).
Starlette `WebSocket.send()` eşzamanlı çağrı için kilit tutmaz; uvicorn'un
`websockets`/`wsproto` uygulamaları çerçeveyi atomik yazsa da bu bir
uygulama detayıdır, sözleşme değil. Bu sarmalayıcı:

  - tüm gönderimleri bağlantı-yerel bir `asyncio.Lock` ile serileştirir,
  - bağlantı koptuktan sonra (`mark_closed()` — `voice_ws` `finally`'sinde
    çağrılır) gelen push denemelerini `RuntimeError` fırlatmak yerine sessizce
    `False` döndürerek reddeder — geç kalan arka plan görevleri (Bridge
    cevabı, announcer) log gürültüsü/istisna üretmez; `VoiceMessenger`
    zaten `get_active_remote_sockets("voice")` boş dönünce kuyruğa alır.

`register_remote_socket()`'a ham `WebSocket` yerine bu sarmalayıcı kaydedilir;
tüketiciler (`VoiceMessenger`, `VoiceAnnouncer`, `runtime_control`) yalnızca
`send_json()`/`close()` çağırdığından arayüz aynı kalır (LSP).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


class VoiceSocket:
    """Tek bir voice WS bağlantısının serileştirilmiş, kapanış-farkında gönderim yüzü."""

    def __init__(self, websocket: Any) -> None:
        self._ws = websocket
        self._lock = asyncio.Lock()
        self._closed = False

    @property
    def raw(self) -> Any:
        return self._ws

    @property
    def is_open(self) -> bool:
        return not self._closed

    def mark_closed(self) -> None:
        """Bağlantının kapandığını işaretler; sonraki `send_json()` çağrıları no-op olur."""
        self._closed = True

    async def send_json(self, payload: dict[str, Any]) -> bool:
        """Payload'ı serileştirilmiş biçimde gönderir. Kapalıysa `False` döner (istisna yok)."""
        if self._closed:
            logger.debug("VoiceSocket: bağlantı kapalı, gönderim atlandı (type=%s)", payload.get("type"))
            return False
        async with self._lock:
            if self._closed:
                return False
            try:
                await self._ws.send_json(payload)
            except Exception:
                # Karşı taraf sessizce koptuysa Starlette RuntimeError/ConnectionClosed
                # fırlatır; bir kez işaretleyip sonraki push'ları da keseriz.
                self._closed = True
                raise
        return True

    async def close(self, code: int = 1000) -> None:
        """Bağlantıyı kapatır (kill-switch / public gate). İdempotenttir."""
        if self._closed:
            return
        self._closed = True
        async with self._lock:
            await self._ws.close(code=code)
