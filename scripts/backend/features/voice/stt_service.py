"""STT (Speech-to-Text) servisi — faster-whisper, izole worker süreci (RVOICE-1).

Torch/ctranslate2 yükünün ana API sürecine sızmaması için transkripsiyon ayrı
bir `multiprocessing` worker'ında çalışır. Worker çökerse (ör. CUDA hatası,
OOM) watchdog thread'i otomatik yeniden başlatır — ana API bundan etkilenmez.

Özellikler:
    - Lazy-load: model yalnızca ilk `transcribe()` çağrısında yüklenir.
    - Idle unload: `VOICE_STT_IDLE_UNLOAD_S` saniye boşta kalınca model
      bellekten atılır (16 GB RAM'li makinede bellek baskısını azaltır).
    - GPU (CUDA) öncelikli; kullanılamazsa otomatik CPU int8'e düşer.
    - Segment süre/boyut limitleri: `VOICE_STT_MAX_UTTERANCE_S`,
      `VOICE_STT_MAX_BYTES` (aşılırsa `STTError`).

`faster-whisper` paketi kurulu değilse worker ilk transcribe denemesinde
`STTError` döndürür; modül import'u başarısız olmaz (opsiyonel bağımlılık —
kurulum senkronu RVOICE-9'da ele alınır).

Public API:
    get_stt_service() -> STTService   (process-wide singleton)
    STTService.transcribe(audio_bytes, content_type) -> dict
"""
from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import multiprocessing as mp
import os
import queue as _queue
import tempfile
import threading
import time
import uuid
from typing import Any

from ...config import get_settings

logger = logging.getLogger(__name__)

_WATCHDOG_POLL_S = 2.0


class STTError(Exception):
    """STT worker hatası veya segment doğrulama hatası."""


def _suffix_for_content_type(content_type: str) -> str:
    """MIME type'tan geçici dosya uzantısı çıkarır (faster-whisper dosya yolu bekler)."""
    mapping = {
        "audio/webm": ".webm",
        "audio/ogg": ".ogg",
        "audio/opus": ".opus",
        "audio/wav": ".wav",
        "audio/mpeg": ".mp3",
    }
    return mapping.get(content_type.split(";")[0].strip().lower(), ".webm")


def _configure_cuda_lib_path() -> None:
    """pip ile kurulan `nvidia-cublas-cu12`/`nvidia-cudnn-cu12` paketlerinin `.so`
    dizinlerini `LD_LIBRARY_PATH`'e ekler (RVOICE-16).

    Bu paketler sistem genelinde ayrı bir CUDA toolkit kurulumu OLMADAN GPU
    desteği sağlar (bkz. `requirements/voice.txt`) ama ctranslate2 bunları
    LD_LIBRARY_PATH olmadan bulamaz (`libcublas.so.12 is not found` hatası).

    ÖNEMLİ: glibc'nin dinamik linker'ı LD_LIBRARY_PATH'i yalnızca `execve()`
    anında (process başlangıcında) okur — worker sürecinin İÇİNDEN
    `os.environ[...]` atamak (import'tan önce bile olsa) etkisizdir, çünkü
    ctranslate2'nin native `.so`'su daha önce başlayan dlopen arama yolunu
    kullanır. Bu yüzden bu fonksiyon PARENT süreçte (`STTService._spawn_worker`),
    `mp.Process(...).start()` çağrılmadan ÖNCE çağrılmalıdır — spawn edilen
    worker bu ortamı execve ile miras alır. Paketler kurulu değilse (CPU-only
    kurulum) sessizce atlanır — `_try_load` zaten CPU'ya düşer.
    """
    import importlib.util

    lib_dirs: list[str] = []
    for pkg in ("nvidia.cublas", "nvidia.cudnn"):
        spec = importlib.util.find_spec(pkg)
        if not spec or not spec.submodule_search_locations:
            continue
        for loc in spec.submodule_search_locations:
            lib_dir = os.path.join(loc, "lib")
            if os.path.isdir(lib_dir):
                lib_dirs.append(lib_dir)
    if not lib_dirs:
        return
    existing = os.environ.get("LD_LIBRARY_PATH", "")
    os.environ["LD_LIBRARY_PATH"] = os.pathsep.join(lib_dirs + ([existing] if existing else []))


def _worker_loop(
    model_name: str,
    device_pref: str,
    idle_unload_s: int,
    request_q: "mp.Queue",
    response_q: "mp.Queue",
) -> None:
    """Worker süreci ana döngüsü — ayrı process içinde çalışır (izolasyon).

    Parent'tan gelen `(job_id, audio_bytes, suffix, lang)` job'larını sırayla
    işler; `None` sentinel'i alınca döngüden çıkar (graceful shutdown).
    Import/çökme hataları bu süreçte kalır, ana API'ye sızmaz — parent
    tarafındaki watchdog thread'i process ölümünü algılayıp yeniden başlatır.
    """
    logging.basicConfig(level=logging.INFO)
    log = logging.getLogger("voice.stt_worker")

    model = None
    active_device: str | None = None
    last_used = time.monotonic()

    def _try_load() -> None:
        nonlocal model, active_device
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise STTError(
                f"faster-whisper paketi kurulu değil: {exc}. "
                "Kurulum: pip install faster-whisper"
            ) from exc

        if device_pref == "auto":
            candidates = [("cuda", "int8_float16"), ("cpu", "int8")]
        elif device_pref == "cuda":
            candidates = [("cuda", "int8_float16"), ("cpu", "int8")]
        else:
            candidates = [(device_pref, "int8")]

        last_exc: Exception | None = None
        for dev, compute_type in candidates:
            try:
                model = WhisperModel(model_name, device=dev, compute_type=compute_type)
                active_device = dev
                log.info(
                    "STT modeli yüklendi: %s device=%s compute_type=%s",
                    model_name, dev, compute_type,
                )
                return
            except Exception as exc:  # CUDA yok / driver hatası / VRAM yetersiz vb.
                last_exc = exc
                log.warning("STT model yükleme denemesi başarısız (device=%s): %s", dev, exc)
        raise STTError(f"STT modeli hiçbir cihazda yüklenemedi: {last_exc}")

    while True:
        try:
            job = request_q.get(timeout=1.0)
        except _queue.Empty:
            if model is not None and (time.monotonic() - last_used) > idle_unload_s:
                log.info("STT modeli boşta kaldı (%ds) — bellekten atılıyor", idle_unload_s)
                model = None
                active_device = None
                gc.collect()
            continue

        if job is None:  # shutdown sentinel
            break

        job_id, audio_bytes, suffix, lang = job
        tmp_path = None
        try:
            if model is None:
                _try_load()

            fd, tmp_path = tempfile.mkstemp(suffix=suffix)
            with os.fdopen(fd, "wb") as f:
                f.write(audio_bytes)

            t0 = time.monotonic()
            segments, info = model.transcribe(tmp_path, language=lang, vad_filter=True)
            text = "".join(seg.text for seg in segments).strip()
            elapsed = time.monotonic() - t0
            duration = getattr(info, "duration", None) or 0.0
            rtf = (elapsed / duration) if duration else 0.0

            response_q.put((job_id, True, {
                "text": text,
                "lang": getattr(info, "language", lang),
                "duration": round(duration, 3),
                "rtf": round(rtf, 3),
                "device": active_device,
            }))
        except Exception as exc:
            log.exception("STT transcribe hatası (job=%s)", job_id)
            response_q.put((job_id, False, str(exc)))
        finally:
            last_used = time.monotonic()
            if tmp_path and os.path.exists(tmp_path):
                with contextlib.suppress(OSError):
                    os.remove(tmp_path)


class STTService:
    """STT worker'ının parent-süreç arayüzü — izolasyon + watchdog + lazy-load.

    Kullanım: `get_stt_service()` üzerinden process-wide singleton olarak alınır.
    """

    def __init__(self) -> None:
        settings = get_settings()
        self._model_name = settings.voice_stt_model
        self._device_pref = settings.voice_stt_device
        self._lang = settings.voice_stt_lang
        self._idle_unload_s = settings.voice_stt_idle_unload_s
        self._max_utterance_s = settings.voice_stt_max_utterance_s
        self._max_bytes = settings.voice_stt_max_bytes

        # "spawn" tercih edilir: ana API sürecinde zaten çalışan thread'lerle
        # (uvicorn/asyncio) fork() sonrası paylaşılan kilit/CUDA context riski olmaz.
        self._ctx = mp.get_context("spawn")
        self._request_q: mp.Queue = self._ctx.Queue()
        self._response_q: mp.Queue = self._ctx.Queue()
        self._process: mp.process.BaseProcess | None = None
        self._lock = threading.Lock()
        self._pending: dict[str, asyncio.Future] = {}
        self._reader_thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._stopping = False

    def _ensure_started(self) -> None:
        with self._lock:
            if self._process is not None and self._process.is_alive():
                return
            self._spawn_worker()
            if self._reader_thread is None:
                self._reader_thread = threading.Thread(
                    target=self._reader_loop, daemon=True, name="stt-reader"
                )
                self._reader_thread.start()
            if self._watchdog_thread is None:
                self._watchdog_thread = threading.Thread(
                    target=self._watchdog_loop, daemon=True, name="stt-watchdog"
                )
                self._watchdog_thread.start()

    def _spawn_worker(self) -> None:
        logger.info(
            "STT worker süreci başlatılıyor (model=%s device=%s)",
            self._model_name, self._device_pref,
        )
        # RVOICE-16: parent süreçte çağrılmalı — bkz. _configure_cuda_lib_path docstring'i.
        _configure_cuda_lib_path()
        self._process = self._ctx.Process(
            target=_worker_loop,
            args=(
                self._model_name, self._device_pref, self._idle_unload_s,
                self._request_q, self._response_q,
            ),
            daemon=True,
            name="stt-worker",
        )
        self._process.start()

    def _watchdog_loop(self) -> None:
        """Worker process'in canlılığını periyodik kontrol eder, çökerse yeniden başlatır."""
        while not self._stopping:
            time.sleep(_WATCHDOG_POLL_S)
            if self._stopping:
                break
            with self._lock:
                if self._process is not None and not self._process.is_alive():
                    logger.warning(
                        "STT worker çöktü (exitcode=%s) — yeniden başlatılıyor",
                        self._process.exitcode,
                    )
                    self._spawn_worker()

    def _reader_loop(self) -> None:
        """response_q'dan gelen sonuçları bekleyen asyncio Future'lara bağlar."""
        while not self._stopping:
            try:
                job_id, ok, payload = self._response_q.get(timeout=1.0)
            except _queue.Empty:
                continue
            fut = self._pending.pop(job_id, None)
            if fut is None:
                continue
            loop = fut.get_loop()
            if ok:
                loop.call_soon_threadsafe(fut.set_result, payload)
            else:
                loop.call_soon_threadsafe(fut.set_exception, STTError(payload))

    async def transcribe(
        self,
        audio_bytes: bytes,
        content_type: str = "audio/webm",
        estimated_duration_s: float | None = None,
    ) -> dict[str, Any]:
        """Bir söz (utterance) segmentini metne çevirir.

        Args:
            audio_bytes: Ham ses segmenti (opus/webm önerilir).
            content_type: MIME type; geçici dosya uzantısını belirlemekte kullanılır.
            estimated_duration_s: İstemcinin bildirdiği süre (sn) — ön-kontrol
                amaçlı; sunucu boyut limitini her zaman uygular.

        Returns:
            {"text": str, "lang": str, "duration": float, "rtf": float, "device": str}

        Raises:
            STTError: Segment limiti aşıldığında veya worker hata döndürdüğünde/timeout'ta.
        """
        if len(audio_bytes) > self._max_bytes:
            raise STTError(
                f"Ses segmenti çok büyük ({len(audio_bytes)} byte > {self._max_bytes} byte limiti)"
            )
        if estimated_duration_s is not None and estimated_duration_s > self._max_utterance_s:
            raise STTError(
                f"Ses segmenti çok uzun ({estimated_duration_s:.1f}s > {self._max_utterance_s}s limiti)"
            )

        self._ensure_started()

        suffix = _suffix_for_content_type(content_type)
        job_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[job_id] = fut

        self._request_q.put((job_id, audio_bytes, suffix, self._lang))

        try:
            return await asyncio.wait_for(fut, timeout=self._max_utterance_s + 30)
        except asyncio.TimeoutError as exc:
            self._pending.pop(job_id, None)
            raise STTError("STT worker yanıt vermedi (timeout)") from exc

    def unload_now(self) -> None:
        """Worker sürecini hemen durdurur (RVOICE-3 §5.9 kill-switch — idle-unload'un
        elle tetiklenmiş hali). `stop()`'un aksine reader/watchdog thread'leri ve
        `_stopping` bayrağı bozulmaz — bir sonraki `transcribe()` çağrısı worker'ı
        otomatik yeniden başlatır (`_ensure_started()`).
        """
        with self._lock:
            if self._process is None or not self._process.is_alive():
                return
            with contextlib.suppress(Exception):
                self._request_q.put(None)
            self._process.join(timeout=5.0)
            if self._process.is_alive():
                self._process.terminate()
            self._process = None
        logger.info("STT worker bellekten atıldı (kill-switch)")

    def stop(self) -> None:
        """Worker sürecini ve arka plan thread'lerini durdurur (shutdown hook)."""
        self._stopping = True
        with contextlib.suppress(Exception):
            self._request_q.put(None)
        if self._process is not None:
            self._process.join(timeout=5.0)
            if self._process.is_alive():
                self._process.terminate()


_service: STTService | None = None
_service_lock = threading.Lock()


def get_stt_service() -> STTService:
    """Process-wide STTService singleton'ını döndürür (lazy oluşturma)."""
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = STTService()
    return _service
