"""STT (Speech-to-Text) servisi — faster-whisper, izole worker süreci (RVOICE-1).

Torch/ctranslate2 yükünün ana API sürecine sızmaması için transkripsiyon ayrı
bir `multiprocessing` worker'ında çalışır. Worker çökerse (ör. CUDA hatası,
OOM) watchdog thread'i otomatik yeniden başlatır — ana API bundan etkilenmez.

Özellikler:
    - Lazy-load: model yalnızca ilk `transcribe()` çağrısında yüklenir.
    - Prewarm: `prewarm()` modeli ilk sözceden önce arka planda yükletir
      (RVOICE-STT-PREWARM-1; sesli sayfa bağlanınca çağrılır).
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
# Sözce zaman aşımı = max_utterance_s + bu pay (sn). Model yüklemesini KAPSAMAZ —
# yükleme worker'ın "loading"/"loaded" sinyaliyle ayrı süre (voice_stt_load_timeout_s) alır.
_REQUEST_GRACE_S = 30.0
# transcribe() bekleme döngüsünün dilim uzunluğu (sn): reader thread'i son tarihi
# değiştirebilir (yükleme bitti → kısa sözce süresi), bu yüzden en çok bu kadar bloke olunur.
_WAIT_SLICE_S = 1.0
# Worker → parent durum bildirimleri (response_q üçlüsünde `ok` alanı None, payload bu değerler).
_STATUS_LOADING = "loading"
_STATUS_LOADED = "loaded"
# RVOICE-STT-PREWARM-1: ısınma işi ses taşımaz — iş dörtlüsünde `audio_bytes` yerine bu işaretçi.
_WARMUP_MARKER = None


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


def sniff_audio_content_type(audio_bytes: bytes, default: str = "audio/webm") -> str:
    """Segmentin biçimini İÇERİĞİNDEN tanır (RVOICE-AUDIT-008).

    İstemci WAV (VAD yolu) ya da webm/ogg-opus (bas-konuş/MediaRecorder yolu)
    gönderebilir; WS protokolünde içerik tipi alanı yoktur. Önceden her segment
    `.webm` uzantısıyla diske yazılıyordu — ffmpeg/PyAV içeriği koklayarak
    çoğunlukla kurtarıyordu ama uzantı yanıltıcıydı.
    """
    head = audio_bytes[:12]
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if head[:4] == b"\x1aE\xdf\xa3":  # EBML → webm/mkv
        return "audio/webm"
    if head[:4] == b"OggS":
        return "audio/ogg"
    if head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    return default


def estimate_wav_duration_s(audio_bytes: bytes) -> float | None:
    """PCM WAV başlığından süreyi (sn) çıkarır; WAV değilse/başlık bozuksa None.

    Sunucu tarafı süre limiti (`VOICE_STT_MAX_UTTERANCE_S`) için — istemci
    beyanına güvenmeden, transkripsiyona girmeden önce uygulanır
    (RVOICE-AUDIT-008). `wave` modülü kullanılmaz: kırpık/akış WAV'larında
    istisna fırlatır; burada yalnızca fmt chunk'ı okunur.
    """
    if len(audio_bytes) < 44 or audio_bytes[:4] != b"RIFF" or audio_bytes[8:12] != b"WAVE":
        return None
    pos = 12
    byte_rate: int | None = None
    data_size: int | None = None
    while pos + 8 <= len(audio_bytes):
        chunk_id = audio_bytes[pos:pos + 4]
        chunk_size = int.from_bytes(audio_bytes[pos + 4:pos + 8], "little")
        body = pos + 8
        if chunk_id == b"fmt " and body + 16 <= len(audio_bytes):
            byte_rate = int.from_bytes(audio_bytes[body + 8:body + 12], "little")
        elif chunk_id == b"data":
            # Akış WAV'larında data boyutu 0/0xFFFFFFFF olabilir → kalan byte'ları kullan.
            remaining = len(audio_bytes) - body
            data_size = chunk_size if 0 < chunk_size <= remaining else remaining
            break
        pos = body + chunk_size + (chunk_size & 1)
    if not byte_rate or data_size is None:
        return None
    return data_size / byte_rate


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
            if audio_bytes is _WARMUP_MARKER:
                # Isınma işi (RVOICE-STT-PREWARM-1): modeli yükler, tempfile/transcribe yapmaz.
                # Model zaten hazırsa no-op (idle sayacı `finally`'de tazelenir).
                if model is None:
                    response_q.put((job_id, None, _STATUS_LOADING))
                    _try_load()
                    response_q.put((job_id, None, _STATUS_LOADED))
                response_q.put((job_id, True, {"warmed": True, "device": active_device}))
                continue

            if model is None:
                # Soğuk/yeniden yükleme (ilk istek ya da idle_unload sonrası) uzun sürebilir
                # (ilk indirme) — parent o süre boyunca sözce yerine yükleme zaman aşımını uygular.
                response_q.put((job_id, None, _STATUS_LOADING))
                _try_load()
                response_q.put((job_id, None, _STATUS_LOADED))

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
        # RVOICE-STT-COLD-START-1: model yükleme/indirme için sözceden ayrı zaman aşımı.
        self._load_timeout_s = settings.voice_stt_load_timeout_s

        # "spawn" tercih edilir: ana API sürecinde zaten çalışan thread'lerle
        # (uvicorn/asyncio) fork() sonrası paylaşılan kilit/CUDA context riski olmaz.
        self._ctx = mp.get_context("spawn")
        self._request_q: mp.Queue = self._ctx.Queue()
        self._response_q: mp.Queue = self._ctx.Queue()
        self._process: mp.process.BaseProcess | None = None
        self._lock = threading.Lock()
        self._pending: dict[str, asyncio.Future] = {}
        # job_id → son tarih (time.monotonic). Reader thread'i durum sinyaliyle günceller.
        self._deadlines: dict[str, float] = {}
        self._deadline_lock = threading.Lock()
        self._reader_thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._stopping = False
        # RVOICE-STT-PREWARM-1: bağlantı fırtınasında tek ısınma (olay döngüsü iş parçacığında okunur/yazılır).
        self._prewarm_inflight = False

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
        """Worker process'in canlılığını periyodik kontrol eder, çökerse yeniden başlatır.

        RVOICE-AUDIT-002: çökme anında (1) o worker'da işlenmekte olan/bekleyen
        istekler artık 90 sn'lik timeout'u beklemeden hemen `STTError` ile
        düşürülür, (2) `request_q`'da kalan bayat job'lar/sentinel boşaltılır
        (yeni worker'ın sahipsiz iş yapmasını ya da bayat `None` sentinel'iyle
        anında çıkmasını önler), (3) `_spawn_worker` hatası thread'i öldürmez.
        """
        while not self._stopping:
            time.sleep(_WATCHDOG_POLL_S)
            if self._stopping:
                break
            try:
                with self._lock:
                    if self._process is None or self._process.is_alive():
                        continue
                    exitcode = self._process.exitcode
                    logger.warning("STT worker çöktü (exitcode=%s) — yeniden başlatılıyor", exitcode)
                    self._fail_pending(f"STT worker çöktü (exitcode={exitcode})")
                    self._drain_request_queue()
                    self._spawn_worker()
            except Exception:
                logger.exception("STT watchdog: yeniden başlatma denemesi başarısız (bir sonraki turda tekrar denenecek)")

    def _reader_loop(self) -> None:
        """response_q'dan gelen sonuçları bekleyen asyncio Future'lara bağlar."""
        while not self._stopping:
            try:
                job_id, ok, payload = self._response_q.get(timeout=1.0)
            except _queue.Empty:
                continue
            except Exception:
                logger.exception("STT reader: response_q okunamadı")
                continue
            if ok is None:  # durum sinyali (yükleniyor/hazır) — sonuç değil
                self._on_worker_status(payload)
                continue
            fut = self._pending.pop(job_id, None)
            if fut is None:
                continue
            result = payload if ok else STTError(payload)
            self._resolve_future_threadsafe(fut, result)

    def _utterance_timeout_s(self) -> float:
        return self._max_utterance_s + _REQUEST_GRACE_S

    def _on_worker_status(self, status: Any) -> None:
        """Worker'ın yükleme durumuna göre bekleyen tüm isteklerin son tarihini ayarlar.

        Worker tek iş parçacıklı: yükleme sürerken kuyruktaki tüm istekler onun arkasında
        bekler, bu yüzden hepsi yükleme süresini alır; "loaded" sonrası sözce süresine döner.
        """
        if status == _STATUS_LOADING:
            budget = self._load_timeout_s
        elif status == _STATUS_LOADED:
            budget = self._utterance_timeout_s()
        else:
            return
        now = time.monotonic()
        with self._deadline_lock:
            for job_id in self._deadlines:
                self._deadlines[job_id] = now + budget

    @staticmethod
    def _resolve_future_threadsafe(fut: "asyncio.Future", result: Any) -> None:
        """Future'ı kendi loop'unda, timeout ile iptal edilmişse dokunmadan çözer.

        RVOICE-AUDIT-002: önceki sürüm `set_result`'ı doğrudan planlıyordu — `transcribe()`
        `wait_for` ile zaten iptal ettiyse `InvalidStateError` loop callback'inde
        patlayıp asyncio hata logu üretiyordu.
        """
        def _apply() -> None:
            if fut.done():
                return
            if isinstance(result, BaseException):
                fut.set_exception(result)
            else:
                fut.set_result(result)

        try:
            fut.get_loop().call_soon_threadsafe(_apply)
        except RuntimeError:
            pass  # loop kapanmış (shutdown) — sonuç artık kimseyi ilgilendirmiyor

    def _fail_pending(self, message: str) -> None:
        """Bekleyen tüm transcribe Future'larını `STTError(message)` ile düşürür."""
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            self._resolve_future_threadsafe(fut, STTError(message))

    def _drain_request_queue(self) -> None:
        """`request_q`'daki bayat job'ları/sentinel'i boşaltır (worker ölüyken çağrılmalı)."""
        drained = 0
        while True:
            try:
                self._request_q.get_nowait()
                drained += 1
            except _queue.Empty:
                break
            except Exception:
                break
        if drained:
            logger.info("STT request kuyruğundan %d bayat kayıt temizlendi", drained)

    async def transcribe(
        self,
        audio_bytes: bytes,
        content_type: str | None = None,
        estimated_duration_s: float | None = None,
    ) -> dict[str, Any]:
        """Bir söz (utterance) segmentini metne çevirir.

        Args:
            audio_bytes: Ham ses segmenti (wav / opus-webm / ogg).
            content_type: MIME type; geçici dosya uzantısını belirlemekte kullanılır.
                `None` (varsayılan) → içerikten koklanır (`sniff_audio_content_type`).
            estimated_duration_s: İstemcinin bildirdiği süre (sn) — ön-kontrol
                amaçlı; `None` ise WAV başlığından hesaplanır (RVOICE-AUDIT-008).
                Sunucu boyut limitini her zaman uygular.

        Returns:
            {"text": str, "lang": str, "duration": float, "rtf": float, "device": str}

        Raises:
            STTError: Segment limiti aşıldığında veya worker hata döndürdüğünde/timeout'ta.
        """
        if len(audio_bytes) > self._max_bytes:
            raise STTError(
                f"Ses segmenti çok büyük ({len(audio_bytes)} byte > {self._max_bytes} byte limiti)"
            )
        if content_type is None:
            content_type = sniff_audio_content_type(audio_bytes)
        if estimated_duration_s is None:
            estimated_duration_s = estimate_wav_duration_s(audio_bytes)
        if estimated_duration_s is not None and estimated_duration_s > self._max_utterance_s:
            raise STTError(
                f"Ses segmenti çok uzun ({estimated_duration_s:.1f}s > {self._max_utterance_s}s limiti)"
            )

        self._ensure_started()

        suffix = _suffix_for_content_type(content_type)
        return await self._run_job(
            audio_bytes, suffix, self._lang, initial_budget_s=self._utterance_timeout_s()
        )

    async def prewarm(self) -> bool:
        """STT modelini arka planda yükletir (RVOICE-STT-PREWARM-1).

        Ses taşımayan bir ısınma işi worker kuyruğuna girer; worker modeli yükler
        (zaten yüklüyse no-op). Sonraki gerçek sözceler AYNI kuyrukta ısınmanın
        arkasında sıralanır ve yükleme yapmadan işlenir. Zaman aşımı yükleme
        zaman aşımıdır (`voice_stt_load_timeout_s`); aşılırsa mevcut geri
        dönüştürme mantığı çalışır.

        Returns:
            True → ısınma isteği gönderildi ve tamamlandı; False → zaten bir ısınma
            sürüyor (bağlantı fırtınasında tek ısınma), hiçbir şey yapılmadı.

        Raises:
            STTError: yükleme başarısız/zaman aşımı (çağıran loglar, bağlantıyı düşürmez).
        """
        if self._prewarm_inflight:
            return False
        self._prewarm_inflight = True
        try:
            # Süreç başlatma (spawn) olay döngüsünü bloke etmesin.
            await asyncio.get_running_loop().run_in_executor(None, self._ensure_started)
            await self._run_job(
                _WARMUP_MARKER, ".wav", self._lang, initial_budget_s=float(self._load_timeout_s)
            )
            return True
        finally:
            self._prewarm_inflight = False

    async def _run_job(
        self, audio_bytes: bytes | None, suffix: str, lang: str, *, initial_budget_s: float
    ) -> dict[str, Any]:
        """İşi worker kuyruğuna koyup sonucu (ya da zaman aşımını) bekler."""
        job_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[job_id] = fut

        with self._deadline_lock:
            self._deadlines[job_id] = time.monotonic() + initial_budget_s
        self._request_q.put((job_id, audio_bytes, suffix, lang))

        try:
            while True:
                with self._deadline_lock:
                    remaining = self._deadlines.get(job_id, 0.0) - time.monotonic()
                if remaining <= 0:
                    # Son tarihle aynı anda gelen sonuç atılmasın (wait_for'un eski davranışı).
                    if fut.done():
                        return fut.result()
                    break
                try:
                    # shield: dilim zaman aşımı future'ı iptal etmesin, bir sonraki dilimde beklensin.
                    return await asyncio.wait_for(
                        asyncio.shield(fut), timeout=min(remaining, _WAIT_SLICE_S)
                    )
                except asyncio.TimeoutError:
                    continue
        finally:
            with self._deadline_lock:
                self._deadlines.pop(job_id, None)

        self._pending.pop(job_id, None)
        # RVOICE-AUDIT-002: yanıt vermeyen (asılı) worker'ı geri dönüştür —
        # aksi halde sonraki her istek aynı takılı sürecin arkasında sırada
        # bekleyip aynı timeout'a düşer. Bir sonraki transcribe() yeni worker açar.
        await asyncio.get_running_loop().run_in_executor(
            None, self._recycle_worker, "STT worker yanıt vermedi (timeout)"
        )
        raise STTError("STT worker yanıt vermedi (timeout)")

    def _recycle_worker(self, reason: str) -> None:
        """Worker'ı zorla sonlandırır, bekleyen istekleri düşürür, kuyruğu boşaltır.

        Sürecin `None`'a çekilmesi watchdog'un yeniden başlatmasını engeller;
        yeniden başlatma bir sonraki `transcribe()` → `_ensure_started()`'a bırakılır
        (idle sırasında gereksiz model yüklemesi olmaz).
        """
        with self._lock:
            proc = self._process
            self._process = None
            if proc is not None and proc.is_alive():
                proc.terminate()
                proc.join(timeout=5.0)
                if proc.is_alive():
                    proc.kill()
                    proc.join(timeout=2.0)
            self._fail_pending(reason)
            self._drain_request_queue()
        logger.warning("STT worker geri dönüştürüldü: %s", reason)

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
                self._process.join(timeout=2.0)
            self._process = None
            # RVOICE-AUDIT-002: worker sentinel'i tüketmeden terminate edildiyse `None`
            # kuyrukta kalır ve bir sonraki worker ilk okumada hemen çıkardı; bekleyen
            # istek varsa (uzun transcribe sırasında kapatma) hemen düşürülür.
            self._fail_pending("STT worker kapatıldı (kill-switch)")
            self._drain_request_queue()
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
                self._process.join(timeout=2.0)
        self._fail_pending("STT servisi kapatılıyor")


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
