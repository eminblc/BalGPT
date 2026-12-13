"""BUG-BR-6: Scheduler `main` Bridge oturumunu kilit altında resume etmeli.

`features/scheduler.py::_run_bridge_query`, kullanıcı sohbetiyle AYNI "main"
Bridge oturumuna POST eder. Kullanıcı yolunda o oturum
`_bridge_client.forward_locked` tarafından `session_mgr.lock("{sender}:main")`
ile serileştirilir. Scheduler bu kilidi almadığında, sohbet sürerken tetiklenen
bir zamanlı görev ikinci bir eşzamanlı `/query` doğuruyor; iki çağrı aynı
`data/claude_sessions/main.json` dosyasını resume ediyor ve son biten çağrı
diğerinin oturum UUID'sini eziyordu — kullanıcının konuşması sessizce sıfırlanır.

Bu dosya `test_bridge_client_concurrency.py` ile aynı deseni kullanır: sahte
`/query` gecikmeli çalışır, eşzamanlı aktif çağrı sayısı sayılır. Böylece
serileşme zamanlamaya bağlı kırılgan varsayımlar olmadan kanıtlanır.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def _fresh_locks():
    """`session_mgr` süreç-genelinde singleton; pytest-asyncio her teste yeni bir
    event loop verdiğinden önbelleklenmiş `asyncio.Lock`'lar eski loop'a bağlı
    kalır. Üretimde (FastAPI + AsyncIOScheduler) tek bir loop vardır, dolayısıyla
    bu yalnızca test izolasyonu içindir.
    """
    from backend.guards import get_session_mgr

    get_session_mgr()._locks.clear()
    yield
    get_session_mgr()._locks.clear()


def _main_lock() -> asyncio.Lock:
    """forward_locked ile birebir aynı anahtar — sözleşme burada sabitlenir."""
    from backend.config import get_settings
    from backend.guards import get_session_mgr

    return get_session_mgr().lock(f"{get_settings().owner_id}:main")


def _fake_response(payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(return_value=payload)
    return resp


def _client_ctx(post_fn) -> MagicMock:
    """`httpx.AsyncClient(...)` async context manager sahtesi."""
    client = MagicMock()
    client.post = post_fn
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


@pytest.mark.asyncio
async def test_posts_while_holding_lock_and_releases_after():
    """Kilit boşsa: POST kilit TUTULURKEN yapılır, sonra bırakılır."""
    from backend.features import scheduler

    lock = _main_lock()
    assert not lock.locked()

    held: list[bool] = []

    async def _post(url, headers=None, json=None, **kw):
        held.append(lock.locked())
        return _fake_response({"answer": "cevap"})

    notes: list[str] = []

    with patch.object(scheduler, "_send_notification", lambda t: notes.append(t) or asyncio.sleep(0)), \
         patch("httpx.AsyncClient", _client_ctx(_post)):
        await scheduler._run_bridge_query("test", silent=True)

    assert held == [True], "POST sırasında 'main' kilidi tutulmuyordu"
    assert not lock.locked(), "Başarı yolunda kilit bırakılmadı"
    assert notes == ["cevap"]


@pytest.mark.asyncio
async def test_lock_released_when_bridge_fails():
    """Bridge hata verse bile kilit bırakılır — kalıcı kilitlenme olmamalı.

    Sızdırılan kilit, kullanıcının SONRAKİ mesajlarını forward_locked'da
    zaman aşımına düşürürdü (bkz. `bridge.unavailable`).
    """
    from backend.features import scheduler

    lock = _main_lock()

    async def _post(url, headers=None, json=None, **kw):
        raise RuntimeError("bridge down")

    with patch.object(scheduler, "_send_notification", AsyncMock()), \
         patch("httpx.AsyncClient", _client_ctx(_post)), \
         patch.object(scheduler, "logger", MagicMock()):
        await scheduler._run_bridge_query("test", silent=True)

    assert not lock.locked(), "Hata yolunda kilit sızdırıldı"


@pytest.mark.asyncio
async def test_user_chat_and_scheduled_task_never_overlap():
    """Asıl regresyon: sohbet sürerken zamanlı görev tetiklenir → örtüşme YOK.

    Düzeltmeden önce burada `max_active == 2` görülüyordu.
    """
    from backend.features import scheduler

    lock = _main_lock()
    active = {"n": 0, "max": 0}

    async def _post(url, headers=None, json=None, **kw):
        active["n"] += 1
        active["max"] = max(active["max"], active["n"])
        await asyncio.sleep(0.05)
        active["n"] -= 1
        return _fake_response({"answer": "ok"})

    async def _user_query():
        """forward_locked'ın yaptığı gibi aynı kilidi alan sahte kullanıcı sorgusu."""
        async with lock:
            await _post("user", json={"session_id": "main"})

    with patch.object(scheduler, "_send_notification", AsyncMock()), \
         patch("httpx.AsyncClient", _client_ctx(_post)):
        await asyncio.gather(_user_query(), scheduler._run_bridge_query("t", silent=True))

    assert active["max"] == 1, (
        f"'main' oturumunda {active['max']} eşzamanlı /query — serileşme yok"
    )
    assert not lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["tr", "en"])
async def test_skips_query_when_lock_times_out(lang):
    """Kilit alınamazsa sorgu GÖNDERİLMEZ; görev atlanır ve sahip bilgilendirilir.

    Göndermek, tam da bu bug'ın bozduğu şeyi yapardı. `lock_timeout` tabanı
    30 sn olduğundan testi bekletmemek için `asyncio.wait_for` kısa kesilir
    (scheduler `asyncio`'yu fonksiyon içinde import eder → aynı modül nesnesi).

    Bildirim metni sahibin diline bağlıdır (`owner_lang`: kayıtlı tercih ya da `.env`
    `DEFAULT_LANGUAGE`); test dili sabitler ve metni i18n anahtarıyla karşılaştırır, böylece
    makinenin dil ayarından bağımsız yeşildir (TEST-BACKEND-SCAN-IGNORED-DIRS-1).
    """
    from backend.features import scheduler
    from backend.i18n import t

    async def _owner_lang() -> str:
        return lang

    lock = _main_lock()
    posted: list = []

    async def _post(url, headers=None, json=None, **kw):
        posted.append(json)
        return _fake_response({"answer": "ok"})

    notes: list[str] = []

    async def _notify(text: str) -> None:
        notes.append(text)

    real_wait_for = asyncio.wait_for

    async def _short_wait_for(aw, timeout=None):
        return await real_wait_for(aw, timeout=0.2)

    await lock.acquire()  # kullanıcının canlı /query'si gibi davran
    try:
        with patch.object(scheduler, "_send_notification", _notify), \
             patch("httpx.AsyncClient", _client_ctx(_post)), \
             patch.object(scheduler, "logger", MagicMock()), \
             patch.object(scheduler, "owner_lang", _owner_lang), \
             patch("asyncio.wait_for", _short_wait_for):
            await real_wait_for(scheduler._run_bridge_query("test", silent=True), 30)
    finally:
        lock.release()

    assert posted == [], f"Kilit tutulurken POST edildi: {posted}"
    assert notes == [t("scheduler.session_busy", lang)], f"Sahip bilgilendirilmedi: {notes}"
