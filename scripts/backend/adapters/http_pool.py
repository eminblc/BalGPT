"""Giden HTTP çağrıları için paylaşımlı httpx.AsyncClient havuzu (IMP-4).

Mesaj gönderen adaptörler (WhatsApp Cloud API, Telegram Bot API) her çağrıda
`async with httpx.AsyncClient(...)` açtığında TCP + TLS el sıkışması sıfırdan
kurulur: her mesaj için gereksiz gidiş-dönüş gecikmesi ve soket tüketimi.
Bu modül isimlendirilmiş tekil client örneklerini kapsülleyerek keep-alive
bağlantı havuzunun çağrılar arasında paylaşılmasını sağlar.

Timeout client'a değil **isteğe** verilir (`client.post(..., timeout=15)`),
böylece tek havuz farklı timeout gereksinimlerine sahip çağrılara hizmet eder
ve mevcut çağrı başına davranış birebir korunur.

Yaşam döngüsü: `features/_registry.py` içindeki "http_pool" manifest'i
kapanışta `lifecycle_shutdown()` çağırır (LIFO'da en son kapanan).
"""
from __future__ import annotations

import asyncio
import logging

import httpx

logger = logging.getLogger(__name__)

# Havuz sınırları — tek kullanıcılı bot için cömert ama sınırsız değil.
# keepalive_expiry, httpx varsayılanından (5 sn) uzun tutulur: menü/çok parçalı
# mesaj gönderimleri arasındaki boşluklarda bağlantı yeniden kullanılabilsin.
_DEFAULT_LIMITS = httpx.Limits(
    max_connections=20,
    max_keepalive_connections=10,
    keepalive_expiry=30.0,
)

# Çağıran timeout vermezse kullanılacak emniyet değeri; tüm mevcut çağrı
# noktaları kendi timeout'unu açıkça geçirir.
_FALLBACK_TIMEOUT = 30.0


def _current_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class SharedHttpClient:
    """Tek bir httpx.AsyncClient örneğini yaşam döngüsüyle birlikte kapsüller."""

    def __init__(self, name: str, *, limits: httpx.Limits | None = None) -> None:
        self._name = name
        self._limits = limits or _DEFAULT_LIMITS
        self._client: httpx.AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def get(self) -> httpx.AsyncClient:
        """Aktif client'ı döndürür; yoksa veya event loop değiştiyse yenisini kurar.

        httpx bağlantı havuzu kendisini oluşturan event loop'a bağlıdır; loop
        değişince (test koşumları, yeniden başlatma) eski havuzdaki soketler
        zaten o loop ile birlikte kapanmıştır, referans düşürülür.
        """
        loop = _current_loop()
        if self._client is not None and self._loop is not loop:
            logger.debug("http_pool[%s]: event loop değişti, client yenileniyor.", self._name)
            self._client = None
        if self._client is None:
            self._client = httpx.AsyncClient(
                limits=self._limits,
                timeout=_FALLBACK_TIMEOUT,
            )
            self._loop = loop
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            client, self._client, self._loop = self._client, None, None
            await client.aclose()
            logger.info("http_pool[%s] kapatıldı.", self._name)


_pools: dict[str, SharedHttpClient] = {}


def get_http_client(name: str) -> httpx.AsyncClient:
    """`name` havuzunun paylaşımlı client'ını döndürür (yoksa oluşturur).

    Havuzlar isme göre ayrılır (ör. "whatsapp", "telegram"); böylece bir
    adaptörün bağlantıları diğerinin limitini tüketmez.
    """
    pool = _pools.get(name)
    if pool is None:
        pool = SharedHttpClient(name)
        _pools[name] = pool
    return pool.get()


async def lifecycle_shutdown() -> None:
    """Açık tüm paylaşımlı client'ları kapatır (uygulama kapanışı)."""
    for pool in list(_pools.values()):
        try:
            await pool.close()
        except Exception as exc:  # kapanışta hata diğer havuzları bloklamaz
            logger.warning("http_pool kapatma hatası: %s", exc)
