"""Gitea reverse-proxy için tekil httpx.AsyncClient yaşam döngüsü (SRP).

`routers/git_gate_proxy_router.py` her istek için yeni bir AsyncClient
açmaz — bağlantı havuzunu bu tekil örnek üzerinden paylaşır. `_registry.py`
startup/shutdown hook'larıyla açılıp kapatılır (WebhookProxyManager ile
aynı yaşam döngüsü deseni).
"""
from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)


class GitProxyClientManager:
    """Gitea'ya yönlendirilen isteklerin paylaşımlı httpx.AsyncClient'ını kapsüller."""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None

    def get(self) -> httpx.AsyncClient:
        """Aktif client'ı döndürür; henüz açılmadıysa oluşturur.

        Büyük repo clone/push işlemleri uzun sürebilir — timeout geniş tutulur.
        Redirect'ler proxy tarafından TAKİP EDİLMEZ; 3xx + Location aynen
        istemciye iletilir (Gitea'nın kendi ROOT_URL'i doğru üretir).
        """
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(300.0, connect=10.0),
                follow_redirects=False,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
            logger.info("Git gate proxy client kapatıldı.")


_manager = GitProxyClientManager()


def get_proxy_client() -> httpx.AsyncClient:
    return _manager.get()


async def lifecycle_shutdown() -> None:
    await _manager.close()
