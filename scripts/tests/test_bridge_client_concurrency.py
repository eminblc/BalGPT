"""RWEB-CONC-5: Paralel oturum entegrasyon testleri.

RWEB-CONC-2 (7ed9436), lock anahtarını sender-only'den sender:session_id'ye
taşıdı; RWEB-CONC-1 (28093ef) Telegram webhook'unu arka planda dispatch
etmeye başladı. Bu dosya, o değişikliklerin gerçekte iddia ettiği davranışı
kanıtlar:

  1. Aynı owner sender'ı paylaşan farklı Bridge session'ları — Telegram
     ("main"), bir web sekmesi ("web_<uuid>") ve bir sesli görev
     ("web_voice_<uuid>") — forward_locked() üzerinden birbirini BLOKLAMADAN
     paralel çalışır (session_mgr kilidi artık sender değil sender:session_id
     bazlı).
  2. Aynı session_id'ye (örn. aynı web sekmesi ya da aynı Telegram "main"
     oturumu) art arda gelen iki istek HÂLÂ serileşir — kilit tamamen
     kaldırılmadı, yalnızca anahtarı değişti.

`_http_pool.post` gecikmeli bir sahte yanıtla mocklanır; eşzamanlı aktif
çağrı sayısı (`max_active`) ve start/end zaman damgaları hem paralelliği hem
serileşmeyi zamanlamaya bağımlı kırılgan varsayımlar olmadan kanıtlar.
"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx


def _make_tracker() -> dict:
    return {"active": 0, "max_active": 0, "events": []}


def _slow_post_factory(tracker: dict, delay: float = 0.06):
    """`_http_pool.post` yerine geçer — istek gövdesindeki session_id'yi
    olay etiketleyicisi olarak kullanır, `delay` kadar "çalışır" gibi bekler.
    """

    async def _post(url, headers=None, json=None, **kwargs):
        label = (json or {}).get("session_id", "?")
        tracker["active"] += 1
        tracker["max_active"] = max(tracker["max_active"], tracker["active"])
        tracker["events"].append((label, "start", time.monotonic()))
        await asyncio.sleep(delay)
        tracker["events"].append((label, "end", time.monotonic()))
        tracker["active"] -= 1

        resp = MagicMock(spec=httpx.Response)
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"answer": f"answer-for-{label}"}
        return resp

    return _post


async def _run_with_mocked_bridge(coro_factory, tracker: dict, delay: float = 0.06):
    """Patch context'i açar, `coro_factory()`'yi bekler, elapsed süreyi döner."""
    mock_messenger = AsyncMock()
    with (
        patch("backend.routers._bridge_client.get_messenger", return_value=mock_messenger),
        patch("backend.routers._bridge_client._http_pool") as mock_pool,
        patch("backend.routers._bridge_client.settings") as mock_settings,
        patch("backend.routers._bridge_client.log_bridge_call"),
        patch("backend.routers._bridge_client.log_outbound"),
        patch("backend.guards.runtime_state.get_active_model", return_value=None),
    ):
        mock_settings.claude_bridge_url = "http://localhost:8013"
        mock_settings.api_key.get_secret_value.return_value = "test-key"
        mock_settings.default_model = ""
        mock_settings.conv_history_enabled = False
        mock_settings.bridge_client_timeout = 300.0
        mock_pool.post = AsyncMock(side_effect=_slow_post_factory(tracker, delay))

        t0 = time.monotonic()
        await coro_factory()
        elapsed = time.monotonic() - t0

    return elapsed, mock_pool, mock_messenger


# ---------------------------------------------------------------------------
# 1. Telegram (main) + web sekmesi (web_<uuid>) + sesli görev (web_voice_*)
#    aynı sender'ı paylaşır ama farklı session_id'lere sahiptir → paralel
#    çalışmalı, birbirini bloklamamalı.
# ---------------------------------------------------------------------------

async def test_different_channel_sessions_do_not_block_each_other():
    """RWEB-CONC-5: main/web_uuid/web_voice_* sender:session_id kilidiyle paralel ilerler."""
    from backend.routers._bridge_client import forward_locked
    from backend.guards.runtime_state import web_channel_context

    tracker = _make_tracker()
    sender = "905551110000"  # tüm kanallar aynı owner_id sender'ı paylaşır

    async def _telegram_call():
        await forward_locked(sender, "telegram msg", {"active_context": "main", "lang": "tr"})

    async def _web_tab_call():
        with web_channel_context("web_uuid-tab1"):
            await forward_locked(sender, "web tab msg", {"active_context": "main", "lang": "tr"})

    async def _voice_call():
        with web_channel_context("web_voice_task1"):
            await forward_locked(sender, "voice msg", {"active_context": "main", "lang": "tr"})

    async def _run_all():
        await asyncio.gather(_telegram_call(), _web_tab_call(), _voice_call())

    delay = 0.06
    elapsed, mock_pool, mock_messenger = await _run_with_mocked_bridge(_run_all, tracker, delay)

    # Deterministik kanıt: üçü de aynı anda "aktif" olabilmiş (kilit onları
    # sıraya sokmamış). Zamanlamaya bağlı olmayan asıl doğrulama budur.
    assert tracker["max_active"] == 3
    assert mock_pool.post.call_count == 3

    # session_id'ler gerçekten birbirinden farklı üretilmiş mi (RWEB-CONC-2'nin
    # kilit anahtarı ayrımının ön koşulu) — post edilen gövdelerden doğrula.
    session_ids = {c.kwargs["json"]["session_id"] for c in mock_pool.post.call_args_list}
    assert session_ids == {"main", "web_uuid-tab1", "web_voice_task1"}

    # Zamanlama: paralel çalıştıkları için toplam süre 3 ardışık gecikmeden
    # belirgin şekilde kısa olmalı (üçü sıraya girseydi >= 3*delay sürerdi).
    assert elapsed < delay * 3 * 0.9

    # Her kanal kendi cevabını almış olmalı.
    assert mock_messenger.send_text.await_count == 3
    sent_answers = {c.args[1] for c in mock_messenger.send_text.await_args_list}
    assert sent_answers == {
        "answer-for-main",
        "answer-for-web_uuid-tab1",
        "answer-for-web_voice_task1",
    }


# ---------------------------------------------------------------------------
# 2. Aynı Telegram "main" session_id'sine art arda gelen iki istek hâlâ
#    serileşmeli (RWEB-CONC-2: session_id aynıysa kilit hâlâ geçerli).
# ---------------------------------------------------------------------------

async def test_same_main_session_double_request_still_serializes():
    """RWEB-CONC-5: aynı sender + aynı ('main') session_id → hâlâ sıraya girer."""
    from backend.routers._bridge_client import forward_locked

    tracker = _make_tracker()
    sender = "905551110001"

    async def _call(text):
        await forward_locked(sender, text, {"active_context": "main", "lang": "tr"})

    async def _run_both():
        await asyncio.gather(_call("first"), _call("second"))

    delay = 0.06
    elapsed, mock_pool, mock_messenger = await _run_with_mocked_bridge(_run_both, tracker, delay)

    # Deterministik kanıt: aynı anda en fazla 1 istek aktifti → serileşmiş.
    assert tracker["max_active"] == 1
    assert mock_pool.post.call_count == 2

    # İkinci isteğin başlangıcı, birincinin bitişinden SONRA olmalı.
    starts = [ts for _, kind, ts in tracker["events"] if kind == "start"]
    ends = [ts for _, kind, ts in tracker["events"] if kind == "end"]
    assert min(starts) <= max(starts)
    assert sorted(starts)[1] >= sorted(ends)[0]

    # Zamanlama: serileştikleri için toplam süre en az 2 ardışık gecikme kadar.
    assert elapsed >= delay * 2 * 0.9


# ---------------------------------------------------------------------------
# 3. Aynı web sekmesi (aynı web_<uuid> session_id) için de aynı garanti
#    geçerli olmalı — yalnızca Telegram'a özgü bir davranış değil.
# ---------------------------------------------------------------------------

async def test_same_web_tab_session_double_request_still_serializes():
    """RWEB-CONC-5: aynı web_uuid session_id'sine çift istek hâlâ serileşir."""
    from backend.routers._bridge_client import forward_locked
    from backend.guards.runtime_state import web_channel_context

    tracker = _make_tracker()
    sender = "905551110002"

    async def _call(text):
        with web_channel_context("web_uuid-shared-tab"):
            await forward_locked(sender, text, {"active_context": "main", "lang": "tr"})

    async def _run_both():
        await asyncio.gather(_call("first"), _call("second"))

    delay = 0.06
    elapsed, mock_pool, mock_messenger = await _run_with_mocked_bridge(_run_both, tracker, delay)

    assert tracker["max_active"] == 1
    assert mock_pool.post.call_count == 2
    session_ids = {c.kwargs["json"]["session_id"] for c in mock_pool.post.call_args_list}
    assert session_ids == {"web_uuid-shared-tab"}
    assert elapsed >= delay * 2 * 0.9
