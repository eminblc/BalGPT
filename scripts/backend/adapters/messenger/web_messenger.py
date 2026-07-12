"""Web (remote client WebSocket) messenger adaptörü — REMOTE-5.

`/remote/ws` bağlantısı `routers/remote/_chat.py` tarafından kabul edilip
`guards/runtime_state.register_remote_socket()` ile kaydedilir (REMOTE-2/REMOTE-4).
Bu adaptör o kayda salt-okunur erişen `get_active_remote_sockets()` üzerinden
aktif bağlantı(lar)a JSON payload push eder; hiçbir bağlantı yoksa mesajı
bellek-içi kuyruğa alır — bir sonraki bağlantı `flush_pending()` çağırdığında
kuyruktaki mesajlar sırayla teslim edilir.

Not (çoklu-messenger netleştirmesi): `messenger_factory.get_messenger()`
MESSENGER_TYPE env'ine göre TEK bir singleton döndürür (whatsapp/telegram/cli).
Web istemcisi ayrı bir kanaldır ve birincil kanalla (örn. Telegram) AYNI ANDA
çalışabilmesi gerekir; bu yüzden ayrı bir `get_web_messenger()` singleton'ı
eklendi (bkz. messenger_factory.py) — `get_messenger()`'ın MESSENGER_TYPE
seçimini etkilemez. Yanıtların "hangi kanaldan geldiyse oraya" gönderilmesi
(dispatcher'ın mesaj kaynağına göre get_web_messenger() çağırması) bu görevin
kapsamı dışıdır; bkz. EXECUTORS_COMMENTS.md.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from ...guards.runtime_state import get_active_remote_sockets
from .web_media_store import get_web_media_store

logger = logging.getLogger(__name__)

# WMSG-1: Bağlantı hiç kurulmazsa kuyruğun sınırsız büyümesini önle.
_MAX_QUEUE_SIZE = 200


class WebMessenger:
    """Remote web client (`/remote/ws`) için mesajlaşma adaptörü.

    Tek kullanıcı senaryosuna göre tasarlanmıştır (99-root single-user); aktif
    bağlantı(lar) varsa hepsine push eder (normalde tek bağlantı olur), yoksa
    kuyruklar.
    """

    supports_interactive_buttons: bool = True
    supports_media: bool = True  # RWEB-MEDIA-1: MediaMessenger protokolü (send_image/video/document)

    def __init__(self) -> None:
        self._queue: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()

    async def send_text(self, to: str, text: str) -> None:
        await self._deliver({"type": "text", "text": text})

    async def send_buttons(self, to: str, text: str, buttons: list[dict]) -> None:
        """buttons: [{"id": "btn_id", "title": "Başlık"}, ...]."""
        await self._deliver({"type": "buttons", "text": text, "buttons": buttons})

    async def send_list(self, to: str, text: str, sections: list[dict]) -> None:
        """sections: [{"title": "...", "rows": [{"id": ..., "title": ..., "description": ...}]}]."""
        await self._deliver({"type": "list", "text": text, "sections": sections})

    async def send_typing(self, to: str) -> None:
        await self._deliver({"type": "typing"})

    async def send_compact_prompt(self, to: str) -> None:
        """Context penceresi eşiği aşıldığında chat frontend'ine "compact edeyim mi?"
        sorusunu tetikler (Part C). `AbstractMessenger` Protocol'ünün parçası DEĞİL —
        yalnızca web chat'e özgü, `_bridge_client.forward()` doğrudan çağırır.
        """
        await self._deliver({"type": "compact_prompt"})

    async def send_image(self, to: str, source: str, caption: str = "") -> None:
        await self._deliver_media("image", source, caption=caption)

    async def send_video(self, to: str, source: str, caption: str = "") -> None:
        await self._deliver_media("video", source, caption=caption)

    async def send_document(self, to: str, source: str, filename: str, caption: str = "") -> None:
        await self._deliver_media("document", source, filename=filename, caption=caption)

    async def _deliver_media(
        self, kind: str, source: str, *, filename: str | None = None, caption: str = "",
    ) -> None:
        """Yerel dosyayı `WebMediaStore`'a kaydedip WS'e token'lı URL push eder (RWEB-MEDIA-1).

        Ham dosya yolu (`source`) hiçbir zaman istemciye gitmez — yalnızca
        `/remote/api/media/{token}` biçiminde TTL'li (15 dk) bir URL. `filename`
        verilmezse `source`'un son bileşeni kullanılır (bkz. `WebMediaStore.register`).
        """
        token = get_web_media_store().register(source, filename)
        name = filename or Path(source).name
        await self._deliver({
            "type": "media", "kind": kind,
            "url": f"/remote/api/media/{token}",
            "filename": name, "caption": caption,
        })

    async def _deliver(self, payload: dict[str, Any]) -> None:
        """Aktif soket(ler)e JSON push et; hiçbiri yoksa ya da gönderim başarısız olursa kuyrukla."""
        sockets = get_active_remote_sockets("chat")
        if not sockets:
            await self._enqueue(payload)
            return
        for ws in sockets:
            try:
                await ws.send_json(payload)
            except Exception as exc:
                logger.warning(
                    "WebMessenger: soket gönderimi başarısız, kuyruklanıyor: %s", exc,
                )
                await self._enqueue(payload)

    async def _enqueue(self, payload: dict[str, Any]) -> None:
        async with self._lock:
            self._queue.append(payload)
            if len(self._queue) > _MAX_QUEUE_SIZE:
                self._queue.pop(0)

    async def flush_pending(self, websocket: Any) -> None:
        """Yeni kabul edilen bir `/remote/ws` bağlantısına kuyruktaki mesajları sırayla gönderir.

        `routers/remote/_chat.py` bağlantıyı `register_remote_socket()` ile
        kaydettikten sonra çağırmalıdır — bu entegrasyon REMOTE-5 kapsamı
        dışında bırakıldı (bkz. EXECUTORS_COMMENTS.md).
        """
        async with self._lock:
            pending, self._queue = self._queue, []
        for payload in pending:
            try:
                await websocket.send_json(payload)
            except Exception as exc:
                logger.warning("WebMessenger: flush_pending gönderimi başarısız: %s", exc)
                async with self._lock:
                    self._queue.append(payload)
