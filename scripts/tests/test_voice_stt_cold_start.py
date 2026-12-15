"""RVOICE-STT-COLD-START-1 — soğuk STT model yüklemesi sözce zaman aşımına takılmaz.

Worker model yüklemeden önce/sonra `(job_id, None, "loading"|"loaded")` bildirir; parent
yükleme boyunca `voice_stt_load_timeout_s`, sonra sözce süresini uygular. Süreler küçültülerek
sınanır (gerçek 90/100 sn beklenmez).
"""
from __future__ import annotations

import asyncio
import queue
import sys
import threading
import time
import types
from unittest.mock import MagicMock

import pytest

from backend.features.voice import stt_service
from backend.features.voice.stt_service import STTError, STTService

RESULT = {"text": "merhaba", "lang": "tr", "duration": 1.0, "rtf": 0.1, "device": "cpu"}


def _make_service(monkeypatch, *, utterance_s: float, load_s: float):
    """Gerçek reader/deadline mantığı, sahte süreç + sahte kuyruklar."""
    monkeypatch.setattr(stt_service, "_REQUEST_GRACE_S", 0.0)
    monkeypatch.setattr(stt_service, "_WAIT_SLICE_S", 0.05)
    svc = STTService()
    svc._max_utterance_s = utterance_s
    svc._load_timeout_s = load_s
    svc._ensure_started = MagicMock()
    svc._process = MagicMock(is_alive=MagicMock(return_value=True))
    svc._request_q = MagicMock()
    svc._request_q.get_nowait = MagicMock(side_effect=queue.Empty())
    svc._response_q = queue.Queue()
    reader = threading.Thread(target=svc._reader_loop, daemon=True)
    reader.start()
    return svc, reader


def _fake_worker(svc, script):
    """request_q.put çağrılınca `script(job_id)`'yi ayrı thread'de koşturur."""
    def put(job):
        threading.Thread(target=script, args=(job[0],), daemon=True).start()
    svc._request_q.put = put


@pytest.mark.asyncio
async def test_slow_load_does_not_hit_utterance_timeout_nor_recycle(monkeypatch):
    """Hazır sinyali sözce süresinden uzun gecikse de istek düşmez, worker geri dönüştürülmez."""
    svc, _ = _make_service(monkeypatch, utterance_s=0.3, load_s=3.0)
    svc._recycle_worker = MagicMock()

    def script(job_id):
        svc._response_q.put((job_id, None, "loading"))
        time.sleep(1.0)  # sözce süresi (0.3) 3x aşılır
        svc._response_q.put((job_id, None, "loaded"))
        svc._response_q.put((job_id, True, RESULT))

    _fake_worker(svc, script)
    try:
        result = await svc.transcribe(b"\x00" * 10)
    finally:
        svc._stopping = True

    assert result["text"] == "merhaba"
    svc._recycle_worker.assert_not_called()
    assert svc._deadlines == {}


@pytest.mark.asyncio
async def test_load_exceeding_load_timeout_recycles_worker(monkeypatch):
    """Yükleme zaman aşımı da aşılırsa yine geri dönüştürme + STTError."""
    svc, _ = _make_service(monkeypatch, utterance_s=0.2, load_s=0.6)
    svc._recycle_worker = MagicMock()
    _fake_worker(svc, lambda job_id: svc._response_q.put((job_id, None, "loading")))
    t0 = time.monotonic()
    try:
        with pytest.raises(STTError, match="timeout"):
            await svc.transcribe(b"\x00" * 10)
    finally:
        svc._stopping = True

    assert time.monotonic() - t0 >= 0.55  # sözce süresinde (0.2) değil, yükleme süresinde düştü
    svc._recycle_worker.assert_called_once()


@pytest.mark.asyncio
async def test_hang_after_loaded_falls_back_to_utterance_timeout(monkeypatch):
    """Yükleme bitti ama transcribe asıldı: uzun yükleme süresi değil sözce süresi uygulanır."""
    svc, _ = _make_service(monkeypatch, utterance_s=0.3, load_s=30.0)
    svc._recycle_worker = MagicMock()

    def script(job_id):
        svc._response_q.put((job_id, None, "loading"))
        time.sleep(0.1)
        svc._response_q.put((job_id, None, "loaded"))  # sonra sonuç yok

    _fake_worker(svc, script)
    t0 = time.monotonic()
    try:
        with pytest.raises(STTError, match="timeout"):
            await svc.transcribe(b"\x00" * 10)
    finally:
        svc._stopping = True

    assert time.monotonic() - t0 < 5.0  # 30 sn yükleme süresini beklemedi
    svc._recycle_worker.assert_called_once()


@pytest.mark.asyncio
async def test_no_status_signal_keeps_utterance_timeout(monkeypatch):
    """Durum sinyali gelmezse (eski davranış) sözce zaman aşımı geçerli."""
    svc, _ = _make_service(monkeypatch, utterance_s=0.2, load_s=30.0)
    svc._recycle_worker = MagicMock()
    _fake_worker(svc, lambda job_id: None)
    try:
        with pytest.raises(STTError, match="timeout"):
            await svc.transcribe(b"\x00" * 10)
    finally:
        svc._stopping = True
    svc._recycle_worker.assert_called_once()


@pytest.mark.asyncio
async def test_queued_job_behind_loading_job_also_gets_load_budget(monkeypatch):
    """Yüklenen worker'ın arkasında bekleyen ikinci istek de yükleme süresini alır."""
    svc, _ = _make_service(monkeypatch, utterance_s=0.3, load_s=3.0)
    svc._recycle_worker = MagicMock()
    job_ids: list[str] = []

    def script(job_id):
        job_ids.append(job_id)
        if len(job_ids) < 2:
            return  # ikinci iş de kuyruğa girene dek bekle
        svc._response_q.put((job_ids[0], None, "loading"))
        time.sleep(1.0)
        svc._response_q.put((job_ids[0], None, "loaded"))
        for j in job_ids:
            svc._response_q.put((j, True, RESULT))

    _fake_worker(svc, script)
    try:
        r = await asyncio.gather(svc.transcribe(b"\x00" * 10), svc.transcribe(b"\x00" * 10))
    finally:
        svc._stopping = True
    assert [x["text"] for x in r] == ["merhaba", "merhaba"]
    svc._recycle_worker.assert_not_called()


def _run_worker_with_fake_model(jobs_between_idle: bool, idle_unload_s: int):
    """_worker_loop'u thread'de sahte faster_whisper ile koşturur; (request_q, response_q, thread, loads)."""
    loads: list[str] = []

    class FakeModel:
        def __init__(self, name, device, compute_type):
            loads.append(name)

        def transcribe(self, path, language, vad_filter):
            return [types.SimpleNamespace(text="x")], types.SimpleNamespace(duration=1.0, language="tr")

    fake = types.ModuleType("faster_whisper")
    fake.WhisperModel = FakeModel
    sys.modules["faster_whisper"] = fake
    request_q: queue.Queue = queue.Queue()
    response_q: queue.Queue = queue.Queue()
    t = threading.Thread(
        target=stt_service._worker_loop,
        args=("small", "cpu", idle_unload_s, request_q, response_q),
        daemon=True,
    )
    t.start()
    return request_q, response_q, t, loads


def _drain(response_q, n, timeout=5.0):
    out = []
    for _ in range(n):
        out.append(response_q.get(timeout=timeout))
    return out


def test_worker_reports_loading_then_loaded_around_lazy_and_reload(monkeypatch):
    """Worker ilk yüklemeden ve idle_unload sonrası yeniden yüklemeden önce/sonra durum bildirir;
    model hazırken (yükleme yok) bildirim gelmez."""
    saved = sys.modules.get("faster_whisper")
    request_q, response_q, thread, loads = _run_worker_with_fake_model(True, idle_unload_s=0)
    try:
        request_q.put(("j1", b"a", ".wav", "tr"))
        first = _drain(response_q, 3)
        assert first[0] == ("j1", None, "loading")
        assert first[1] == ("j1", None, "loaded")
        assert first[2][0] == "j1" and first[2][1] is True

        time.sleep(1.5)  # idle (get timeout 1 sn) → model atılır
        request_q.put(("j2", b"a", ".wav", "tr"))
        second = _drain(response_q, 3)
        assert [x[:3] if x[1] is None else (x[0], x[1]) for x in second][:2] == [
            ("j2", None, "loading"), ("j2", None, "loaded"),
        ]
        assert len(loads) == 2  # yeniden yüklendi
    finally:
        request_q.put(None)
        thread.join(timeout=5)
        if saved is None:
            sys.modules.pop("faster_whisper", None)
        else:
            sys.modules["faster_whisper"] = saved


def test_worker_no_status_when_model_already_loaded():
    saved = sys.modules.get("faster_whisper")
    request_q, response_q, thread, loads = _run_worker_with_fake_model(False, idle_unload_s=600)
    try:
        request_q.put(("j1", b"a", ".wav", "tr"))
        _drain(response_q, 3)
        request_q.put(("j2", b"a", ".wav", "tr"))
        only = response_q.get(timeout=5)
        assert only[0] == "j2" and only[1] is True  # loading/loaded yok
        assert len(loads) == 1
    finally:
        request_q.put(None)
        thread.join(timeout=5)
        if saved is None:
            sys.modules.pop("faster_whisper", None)
        else:
            sys.modules["faster_whisper"] = saved
