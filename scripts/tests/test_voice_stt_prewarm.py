"""RVOICE-STT-PREWARM-1 — sesli sayfa bağlanınca STT modeli arka planda ısınır.

Router: `voice_ws` kabulde fire-and-forget ısınma başlatır (ayar kapalıyken başlatmaz, hata bağlantıyı
düşürmez). Servis: ısınma işi worker kuyruğuna ses taşımadan girer, tek ısınma (fırtına), zaman aşımı
yükleme süresi. Worker: ısınma işi modeli yükler, sonraki sözce yeniden yüklemez.
"""
from __future__ import annotations

import asyncio
import json
import queue
import sys
import threading
import time
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.config import settings
from backend.features.voice import stt_service
from backend.features.voice.stt_service import STTError, STTService
from backend.routers.remote._voice import voice_ws

from tests.test_voice import _mock_voice_ws, _voice_ws_patches
from tests.test_voice_stt_cold_start import RESULT, _fake_worker, _make_service


# ── Router ──────────────────────────────────────────────────────────────────

async def _run_ws(stt, messages=None):
    ws = _mock_voice_ws(messages or [])
    patches = _voice_ws_patches()
    with patches[0], patches[1], patches[2], patches[3], patches[4], \
         patch("backend.routers.remote._voice.get_stt_service", return_value=stt):
        await voice_ws(ws)
        await asyncio.sleep(0)  # ısınma görevine tur ver
        await asyncio.sleep(0)
    return ws


@pytest.mark.asyncio
async def test_connect_triggers_one_prewarm_without_blocking(monkeypatch):
    """Bağlanınca ısınma bir kez tetiklenir; ısınma bitmese bile bağlantı/döngü bloke olmaz."""
    monkeypatch.setattr(settings, "voice_stt_prewarm_on_connect", True)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_prewarm():
        started.set()
        await release.wait()
        return True

    stt = MagicMock(prewarm=AsyncMock(side_effect=slow_prewarm))
    ws = await asyncio.wait_for(
        _run_ws(stt, [{"type": "websocket.receive", "text": json.dumps({"type": "passive", "on": False})}]),
        timeout=3.0,  # ısınma sürerken voice_ws yine de döner
    )
    stt.prewarm.assert_awaited_once()
    assert started.is_set() and not release.is_set()
    kinds = [c.args[0].get("type") for c in ws.send_json.await_args_list]
    assert kinds[0] == "state"  # döngü ısınmayı beklemeden çalıştı
    release.set()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_prewarm_disabled_by_setting_is_not_triggered(monkeypatch):
    monkeypatch.setattr(settings, "voice_stt_prewarm_on_connect", False)
    stt = MagicMock(prewarm=AsyncMock())
    await _run_ws(stt)
    stt.prewarm.assert_not_called()


@pytest.mark.asyncio
async def test_prewarm_failure_does_not_drop_connection(monkeypatch, caplog):
    monkeypatch.setattr(settings, "voice_stt_prewarm_on_connect", True)
    stt = MagicMock(prewarm=AsyncMock(side_effect=STTError("model indirilemedi")))
    with caplog.at_level("WARNING"):
        ws = await _run_ws(
            stt, [{"type": "websocket.receive", "text": json.dumps({"type": "passive", "on": False})}]
        )
    ws.close.assert_not_awaited()
    assert "STT ısınması başarısız" in caplog.text
    assert [c.args[0].get("type") for c in ws.send_json.await_args_list][0] == "state"


@pytest.mark.asyncio
async def test_prewarm_non_awaitable_service_does_not_drop_connection(monkeypatch):
    """get_stt_service() beklenmedik biçimde patlarsa da bağlantı düşmez."""
    monkeypatch.setattr(settings, "voice_stt_prewarm_on_connect", True)
    ws = _mock_voice_ws([])
    patches = _voice_ws_patches()
    with patches[0], patches[1], patches[2], patches[3], patches[4], \
         patch("backend.routers.remote._voice.get_stt_service", side_effect=RuntimeError("boom")):
        await voice_ws(ws)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    ws.close.assert_not_awaited()


# ── Servis (parent) ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_service_prewarm_sends_audioless_job_and_uses_load_budget(monkeypatch):
    svc, _ = _make_service(monkeypatch, utterance_s=0.2, load_s=3.0)
    svc._recycle_worker = MagicMock()
    jobs: list[tuple] = []

    def script(job_id):
        svc._response_q.put((job_id, None, "loading"))
        time.sleep(0.6)  # sözce süresini (0.2) aşar, yükleme süresi (3.0) içinde
        svc._response_q.put((job_id, None, "loaded"))
        svc._response_q.put((job_id, True, {"warmed": True, "device": "cpu"}))

    put = None

    def capture(job):
        jobs.append(job)
        threading.Thread(target=script, args=(job[0],), daemon=True).start()

    svc._request_q.put = capture
    try:
        assert await svc.prewarm() is True
    finally:
        svc._stopping = True
    assert len(jobs) == 1 and jobs[0][1] is None  # ses yok
    svc._recycle_worker.assert_not_called()
    assert svc._prewarm_inflight is False


@pytest.mark.asyncio
async def test_service_concurrent_prewarm_is_single(monkeypatch):
    """Bağlantı fırtınasında tek ısınma: sürerken gelen çağrılar no-op (False)."""
    svc, _ = _make_service(monkeypatch, utterance_s=1.0, load_s=3.0)
    jobs: list[tuple] = []

    def capture(job):
        jobs.append(job)

        def script():
            time.sleep(0.3)
            svc._response_q.put((job[0], True, {"warmed": True}))

        threading.Thread(target=script, daemon=True).start()

    svc._request_q.put = capture
    try:
        results = await asyncio.gather(*(svc.prewarm() for _ in range(5)))
    finally:
        svc._stopping = True
    assert sorted(results) == [False] * 4 + [True]
    assert len(jobs) == 1
    assert await _again(svc) is True  # bittikten sonra yeni ısınma yine çalışır


async def _again(svc):
    svc._request_q.put = lambda job: svc._response_q.put((job[0], True, {"warmed": True}))
    return await svc.prewarm()


@pytest.mark.asyncio
async def test_service_prewarm_load_timeout_recycles_worker(monkeypatch):
    svc, _ = _make_service(monkeypatch, utterance_s=0.2, load_s=0.5)
    svc._recycle_worker = MagicMock()
    _fake_worker(svc, lambda job_id: svc._response_q.put((job_id, None, "loading")))
    try:
        with pytest.raises(STTError, match="timeout"):
            await svc.prewarm()
    finally:
        svc._stopping = True
    svc._recycle_worker.assert_called_once()
    assert svc._prewarm_inflight is False  # hata sonrası yeniden denenebilir


@pytest.mark.asyncio
async def test_service_prewarm_worker_error_raises_and_resets(monkeypatch):
    svc, _ = _make_service(monkeypatch, utterance_s=1.0, load_s=3.0)
    _fake_worker(svc, lambda job_id: svc._response_q.put((job_id, False, "yüklenemedi")))
    try:
        with pytest.raises(STTError, match="yüklenemedi"):
            await svc.prewarm()
    finally:
        svc._stopping = True
    assert svc._prewarm_inflight is False


# ── Worker döngüsü (sahte faster_whisper) ───────────────────────────────────

def _run_worker(idle_unload_s: int, *, fail_load: bool = False):
    loads: list[str] = []
    transcribes: list[str] = []

    class FakeModel:
        def __init__(self, name, device, compute_type):
            if fail_load:
                raise RuntimeError("indirme hatası")
            loads.append(name)

        def transcribe(self, path, language, vad_filter):
            transcribes.append(path)
            return [types.SimpleNamespace(text="x")], types.SimpleNamespace(duration=1.0, language="tr")

    fake = types.ModuleType("faster_whisper")
    fake.WhisperModel = FakeModel
    saved = sys.modules.get("faster_whisper")
    sys.modules["faster_whisper"] = fake
    request_q: queue.Queue = queue.Queue()
    response_q: queue.Queue = queue.Queue()
    t = threading.Thread(
        target=stt_service._worker_loop,
        args=("small", "cpu", idle_unload_s, request_q, response_q),
        daemon=True,
    )
    t.start()

    def close():
        request_q.put(None)
        t.join(timeout=5)
        if saved is None:
            sys.modules.pop("faster_whisper", None)
        else:
            sys.modules["faster_whisper"] = saved

    return request_q, response_q, loads, transcribes, close


def test_worker_warmup_job_loads_model_and_next_utterance_does_not_reload():
    request_q, response_q, loads, transcribes, close = _run_worker(idle_unload_s=600)
    try:
        request_q.put(("w1", None, ".wav", "tr"))  # ısınma: ses yok
        assert response_q.get(timeout=5) == ("w1", None, "loading")
        assert response_q.get(timeout=5) == ("w1", None, "loaded")
        done = response_q.get(timeout=5)
        assert done[0] == "w1" and done[1] is True and done[2]["warmed"] is True
        assert loads == ["small"] and transcribes == []  # yükledi, transcribe/tempfile yok

        request_q.put(("j1", b"a", ".wav", "tr"))
        res = response_q.get(timeout=5)  # loading/loaded gelmez — doğrudan sonuç
        assert res[0] == "j1" and res[1] is True and res[2]["text"] == "x"
        assert loads == ["small"]  # yeniden yüklenmedi
    finally:
        close()


def test_worker_warmup_when_model_loaded_is_noop():
    request_q, response_q, loads, _, close = _run_worker(idle_unload_s=600)
    try:
        request_q.put(("j1", b"a", ".wav", "tr"))
        for _ in range(3):
            response_q.get(timeout=5)
        request_q.put(("w1", None, ".wav", "tr"))
        only = response_q.get(timeout=5)
        assert only[0] == "w1" and only[1] is True  # loading/loaded yok
        assert loads == ["small"]
    finally:
        close()


def test_worker_utterance_queued_behind_warmup_is_processed_without_reload():
    request_q, response_q, loads, _, close = _run_worker(idle_unload_s=600)
    try:
        request_q.put(("w1", None, ".wav", "tr"))
        request_q.put(("j1", b"a", ".wav", "tr"))  # ısınma bitmeden kuyruğa girdi
        got = [response_q.get(timeout=5) for _ in range(4)]
        assert [g[:2] for g in got[:2]] == [("w1", None), ("w1", None)]
        assert got[2][0] == "w1" and got[3][0] == "j1" and got[3][1] is True
        assert loads == ["small"]
    finally:
        close()


def test_worker_warmup_failure_reports_error_and_survives():
    request_q, response_q, _, _, close = _run_worker(idle_unload_s=600, fail_load=True)
    try:
        request_q.put(("w1", None, ".wav", "tr"))
        msgs = [response_q.get(timeout=5) for _ in range(2)]
        assert msgs[0] == ("w1", None, "loading")
        assert msgs[1][0] == "w1" and msgs[1][1] is False
        request_q.put(("j1", b"a", ".wav", "tr"))  # worker hâlâ canlı
        assert response_q.get(timeout=5)[0] == "j1"
    finally:
        close()
