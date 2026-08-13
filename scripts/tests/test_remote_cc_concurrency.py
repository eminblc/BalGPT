"""RCC-CAP-1 — `/chat` eşzamanlılık kapağı (features/remote_cc/concurrency.py).

İki katman test edilir:
  1. `RemoteCcChatLimiter` saf durum makinesi (admit/discard/run_slot/stats)
  2. `chat()` route'unun kapak davranışı: kuyruk da doluysa 429 + Retry-After
     (job kaydı OLUŞTURULMAZ) ve admit sonrası hata olursa yuvanın geri
     verilmesi (sızıntı olsaydı kapasite her hatada restart'a kadar küçülürdü)

Route testleri `test_remote_cc_chat.py`'nin doğrudan-çağrı desenini kullanır
(FastAPI DI yok); limiter singleton'ı her testte sıfırlanır — o dosyadaki
`_fresh_chat_limiter` fixture'ıyla aynı gerekçe.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException


def _claims(scope=()):
    from backend.guards.remote_cc_auth import RemoteCcTokenClaims
    return RemoteCcTokenClaims(sub="dev-machine", scope=tuple(scope), jti="jti-1", iat=0, exp=0)


@pytest.fixture(autouse=True)
def _fresh_limiter():
    from backend.features.remote_cc.concurrency import reset_remote_cc_chat_limiter

    reset_remote_cc_chat_limiter()
    yield
    reset_remote_cc_chat_limiter()


# ══════════════════════════════════════════════════════════════════
# RemoteCcChatLimiter — saf durum makinesi
# ══════════════════════════════════════════════════════════════════

def test_limiter_capacity_is_concurrent_plus_queued():
    from backend.features.remote_cc.concurrency import RemoteCcChatLimiter

    assert RemoteCcChatLimiter(2, 8).capacity == 10


def test_limiter_clamps_degenerate_config():
    from backend.features.remote_cc.concurrency import RemoteCcChatLimiter

    limiter = RemoteCcChatLimiter(0, -5)  # en az 1 koşucu, 0 kuyruk
    assert limiter.capacity == 1


def test_limiter_admits_up_to_capacity_then_rejects():
    from backend.features.remote_cc.concurrency import RemoteCcChatLimiter

    limiter = RemoteCcChatLimiter(1, 2)
    assert [limiter.admit() for _ in range(4)] == [True, True, True, False]


def test_limiter_discard_returns_slot():
    from backend.features.remote_cc.concurrency import RemoteCcChatLimiter

    limiter = RemoteCcChatLimiter(1, 0)
    assert limiter.admit()
    assert not limiter.admit()
    limiter.discard()
    assert limiter.admit()


def test_limiter_discard_never_goes_negative():
    from backend.features.remote_cc.concurrency import RemoteCcChatLimiter

    limiter = RemoteCcChatLimiter(1, 1)
    limiter.discard()  # hiç admit edilmeden — sayaç 0'ın altına inmemeli
    assert [limiter.admit() for _ in range(3)] == [True, True, False]


@pytest.mark.asyncio
async def test_limiter_run_slot_releases_admission_on_exit():
    from backend.features.remote_cc.concurrency import RemoteCcChatLimiter

    limiter = RemoteCcChatLimiter(1, 0)
    assert limiter.admit()
    async with limiter.run_slot():
        assert limiter.stats()["running"] == 1
    assert limiter.stats() == {
        "running": 0, "admitted": 0, "max_concurrent": 1, "max_queued": 0,
    }


@pytest.mark.asyncio
async def test_limiter_run_slot_releases_admission_on_error():
    from backend.features.remote_cc.concurrency import RemoteCcChatLimiter

    limiter = RemoteCcChatLimiter(1, 0)
    assert limiter.admit()
    with pytest.raises(RuntimeError):
        async with limiter.run_slot():
            raise RuntimeError("bridge patladı")
    assert limiter.stats()["admitted"] == 0
    assert limiter.admit()


@pytest.mark.asyncio
async def test_limiter_second_job_queues_until_first_slot_frees():
    from backend.features.remote_cc.concurrency import RemoteCcChatLimiter

    limiter = RemoteCcChatLimiter(1, 5)
    order: list[str] = []
    first_in = asyncio.Event()
    release_first = asyncio.Event()

    async def first():
        assert limiter.admit()
        async with limiter.run_slot():
            order.append("first_in")
            first_in.set()
            await release_first.wait()
        order.append("first_out")

    async def second():
        await first_in.wait()
        assert limiter.admit()  # kuyrukta yer var → kabul, ama koşu yuvası dolu
        order.append("second_queued")
        async with limiter.run_slot():
            order.append("second_in")

    t1 = asyncio.create_task(first())
    t2 = asyncio.create_task(second())
    await first_in.wait()
    for _ in range(5):  # second'a koşma şansı ver — yuva boşalmadan giremesin
        await asyncio.sleep(0)
    assert "second_in" not in order
    release_first.set()
    await asyncio.gather(t1, t2)
    assert order == ["first_in", "second_queued", "first_out", "second_in"]


def test_limiter_singleton_reads_settings_and_reset_recreates():
    from backend.config import settings
    from backend.features.remote_cc.concurrency import (
        get_remote_cc_chat_limiter,
        reset_remote_cc_chat_limiter,
    )

    with patch.object(settings, "remote_cc_chat_max_concurrent", 3), \
         patch.object(settings, "remote_cc_chat_max_queued", 4):
        reset_remote_cc_chat_limiter()
        limiter = get_remote_cc_chat_limiter()
        assert limiter.capacity == 7
        assert get_remote_cc_chat_limiter() is limiter  # singleton
    reset_remote_cc_chat_limiter()
    assert get_remote_cc_chat_limiter() is not limiter


# ══════════════════════════════════════════════════════════════════
# chat() route — kapak davranışı
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_chat_endpoint_returns_429_without_creating_job_when_full():
    from backend.config import settings
    from backend.features.remote_cc.concurrency import (
        get_remote_cc_chat_limiter,
        reset_remote_cc_chat_limiter,
    )
    from backend.routers.remote_cc import _chat

    job_create = AsyncMock(return_value="job-x")
    with patch.object(settings, "remote_cc_chat_max_concurrent", 1), \
         patch.object(settings, "remote_cc_chat_max_queued", 0):
        reset_remote_cc_chat_limiter()
        assert get_remote_cc_chat_limiter().admit()  # tek yuvayı doldur
        with patch(
            "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create", job_create,
        ), patch.object(_chat, "_run_chat_job", AsyncMock()):
            with pytest.raises(HTTPException) as exc_info:
                await _chat.chat(_chat._ChatRequest(message="merhaba"), _claims(["chat"]))

    assert exc_info.value.status_code == 429
    assert exc_info.value.detail == "chat_capacity_full"
    assert exc_info.value.headers["Retry-After"] == "30"
    job_create.assert_not_awaited()  # reddedilen istek ne DB satırı ne task bırakır


@pytest.mark.asyncio
async def test_chat_endpoint_discards_slot_when_job_create_fails():
    """admit() sonrası job kaydı patlarsa yuva GERİ verilmeli — sızıntı olursa
    kapasite her hatada bir azalır ve restart'a kadar geri gelmezdi."""
    from backend.features.remote_cc.concurrency import get_remote_cc_chat_limiter
    from backend.routers.remote_cc import _chat

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(side_effect=RuntimeError("db down")),
    ), patch.object(_chat, "_run_chat_job", AsyncMock()):
        with pytest.raises(RuntimeError):
            await _chat.chat(_chat._ChatRequest(message="merhaba"), _claims(["chat"]))

    assert get_remote_cc_chat_limiter().stats() == {
        "running": 0, "admitted": 0, "max_concurrent": 2, "max_queued": 8,
    }
