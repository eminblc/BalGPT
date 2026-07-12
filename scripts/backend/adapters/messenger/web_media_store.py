"""Web chat medya token deposu — RWEB-MEDIA-1.

Bot→web medya gönderiminde ham dosya yolu istemciye asla çıkmaz: `WebMessenger`
gönderilecek her medya için `register()` çağırıp TTL'li (varsayılan 15 dk)
rastgele bir token alır; WS payload'ına yalnızca bu token'ı içeren
`/remote/api/media/{token}` URL'i konur. `routers/remote/_media.py` bu token'ı
`resolve()` ile gerçek yola çevirip `FileResponse` döner.

Tek instance (`get_web_media_store()`) — process ömrü boyunca bellek-içi;
personal-agent restart'ında kayıtlar sıfırlanır (kabul edilen sınırlama —
`guards/runtime_state.py`'deki soket kaydı gibi diğer remote in-memory
store'larla simetrik).
"""
from __future__ import annotations

import time
import uuid
from pathlib import Path
from threading import Lock

_TTL_SECONDS = 15 * 60  # RWEB-MEDIA-1 plan: TTL ~15 dk


class WebMediaStore:
    """Token → (dosya yolu, dosya adı, son geçerlilik) eşlemesi; süresi geçenleri süpürür."""

    def __init__(self, ttl_seconds: float = _TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._entries: dict[str, tuple[str, str, float]] = {}
        self._lock = Lock()

    def register(self, path: str, filename: str | None = None) -> str:
        """Dosya yolunu kaydeder, `ttl_seconds` sonra geçersiz olacak bir token döner."""
        token = uuid.uuid4().hex
        expires_at = time.monotonic() + self._ttl
        name = filename or Path(path).name
        with self._lock:
            self._sweep_locked()
            self._entries[token] = (path, name, expires_at)
        return token

    def resolve(self, token: str) -> tuple[str, str] | None:
        """Token geçerliyse `(path, filename)` döner; yok/süresi geçmişse `None`."""
        with self._lock:
            self._sweep_locked()
            entry = self._entries.get(token)
            if entry is None:
                return None
            path, name, expires_at = entry
            if time.monotonic() > expires_at:
                del self._entries[token]
                return None
            return path, name

    def _sweep_locked(self) -> None:
        """Süresi geçmiş kayıtları temizler — çağıran taraf `self._lock`'u tutuyor olmalı."""
        now = time.monotonic()
        expired = [t for t, (_, _, exp) in self._entries.items() if now > exp]
        for t in expired:
            del self._entries[t]


_instance: WebMediaStore | None = None


def get_web_media_store() -> WebMediaStore:
    """Süreç boyunca tek `WebMediaStore` örneği döner (singleton)."""
    global _instance
    if _instance is None:
        _instance = WebMediaStore()
    return _instance


def set_web_media_store(instance: WebMediaStore) -> None:
    """Test enjeksiyonu için singleton'ı override et. Production kodunda çağrılmamalı."""
    global _instance
    _instance = instance


def reset_web_media_store() -> None:
    """Test izolasyonu için singleton'ı sıfırla. Production kodunda çağrılmamalı."""
    global _instance
    _instance = None
