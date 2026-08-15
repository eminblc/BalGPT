"""IMP-4 — paylaşımlı httpx.AsyncClient havuzu testleri.

Buradaki asıl güvence: mesaj gönderen adaptörler her çağrıda YENİ bir
AsyncClient açmamalı (bağlantı havuzu/keep-alive kaybolmasın).
"""
import httpx
import pytest

from backend.adapters import http_pool


@pytest.fixture(autouse=True)
async def _clean_pools():
    """Her testten önce ve sonra havuz kaydını temizle (test izolasyonu)."""
    await http_pool.lifecycle_shutdown()
    http_pool._pools.clear()
    yield
    await http_pool.lifecycle_shutdown()
    http_pool._pools.clear()


async def test_ayni_isim_ayni_client_dondurur():
    """Aynı havuz adı için tekrar tekrar aynı client örneği dönmeli."""
    first = http_pool.get_http_client("whatsapp")
    second = http_pool.get_http_client("whatsapp")

    assert first is second
    assert isinstance(first, httpx.AsyncClient)


async def test_farkli_isimler_ayri_havuz_alir():
    """Adaptörler birbirinin bağlantı limitini tüketmesin diye havuzlar ayrı."""
    whatsapp = http_pool.get_http_client("whatsapp")
    telegram = http_pool.get_http_client("telegram")

    assert whatsapp is not telegram


async def test_havuz_keepalive_limitleriyle_kurulur():
    """Havuz, modülde tanımlı keep-alive limitleriyle oluşturulmalı."""
    pool = http_pool.SharedHttpClient("test")

    assert pool._limits is http_pool._DEFAULT_LIMITS
    assert http_pool._DEFAULT_LIMITS.max_keepalive_connections > 0
    assert http_pool._DEFAULT_LIMITS.keepalive_expiry > 0


async def test_shutdown_client_i_kapatir_ve_serbest_birakir():
    """lifecycle_shutdown açık client'ı kapatmalı; sonraki çağrı yenisini kurmalı."""
    client = http_pool.get_http_client("whatsapp")

    await http_pool.lifecycle_shutdown()

    assert client.is_closed
    fresh = http_pool.get_http_client("whatsapp")
    assert fresh is not client
    assert not fresh.is_closed


async def test_shutdown_bos_havuzda_hata_vermez():
    """Hiç client açılmamışken kapanış sessizce geçmeli (idempotent)."""
    await http_pool.lifecycle_shutdown()
    await http_pool.lifecycle_shutdown()
