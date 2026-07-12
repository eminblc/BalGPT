"""XTTS v2 (coqui-tts) motoru — izole worker süreci + GPU/CPU otomatik fallback (RVOICE-XTTS-3).

`TTSService` yalnızca `TTSProvider` protokolü (bkz. `tts_service.py`) üzerinden
çalıştığı için bu sınıf o protokolü uygular; `PiperTTSProvider`'ın yerine
`VOICE_TTS_BACKEND=xtts` ile geçilebilir (LSP).

Piper'dan farklı olarak XTTS ağır bir model (PyTorch + transformer tabanlı
GPT gövdesi, GPU'da ~2 GB VRAM) olduğundan ana API sürecinde in-process
çalıştırılmaz; `stt_service.py`'deki izolasyon paternine benzer şekilde ayrı
bir `multiprocessing` worker sürecinde yaşar — worker çökerse (CUDA hatası,
OOM) ana API etkilenmez, bir sonraki `ensure_loaded()`/`synthesize()` çağrısı
worker'ı otomatik yeniden başlatır.

GPU/CPU fallback notu (RVOICE-XTTS-2 bulgusunun devamı): bu donanımda XTTS
GPU'ya taşındıktan (`model.to("cuda")` başarılı) SONRA, ilk
`get_conditioning_latents()` çağrısında `CUDNN_STATUS_SUBLIBRARY_VERSION_MISMATCH`
ile patlıyor. RVOICE-XTTS-2 notu bunu STT'nin `LD_LIBRARY_PATH`'e eklediği
`nvidia-cudnn-cu12` ile torch'un kendi bundle ettiği `nvidia-cudnn-cu13`
arasındaki çakışmaya bağlamıştı; ancak bu modül GELİŞTİRİLİRKEN `LD_LIBRARY_PATH`
TAMAMEN BOŞ bir kabukta da aynı hata tekrar edildi (bkz. EXECUTORS_COMMENTS.md
RVOICE-XTTS-3 notu) — yani kök neden muhtemelen bu spesifik host'taki
NVIDIA sürücüsü/CUDA runtime uyuşmazlığı, RVOICE-16'nın ctranslate2 için
yaptığı `LD_LIBRARY_PATH` eklemesi değil. Bu yüzden burada STT'nin
`_configure_cuda_lib_path()` fonksiyonu BİLEREK tekrar kullanılmıyor (torch
zaten kendi CUDA/cuDNN paketlerini pip bağımlılığı olarak taşır, ctranslate2
gibi harici `LD_LIBRARY_PATH` çözünürlüğüne ihtiyaç duymaz) — bunun yerine
STT'deki "önce cuda dene, patlarsa cpu'ya düş" fallback DESENİ tekrar
kullanılıyor: aynı model örneği üzerinde önce `cuda`, hata alırsa `cpu`
denenir (elle doğrulandı: `.to("cuda")` + patlayan `get_conditioning_latents()`
sonrası aynı model `.to("cpu")` ile sorunsuz devam ediyor).

`coqui-tts` (`TTS` paketi) kurulu değilse worker ilk yükleme denemesinde
`TTSError` döndürür; modül import'u başarısız olmaz (opsiyonel ağır bağımlılık,
kurulum senkronu RVOICE-XTTS-5'te ele alınır).

Public API:
    XTTSProvider(model_dir, speaker_wav, device_pref, language) -> TTSProvider
"""
from __future__ import annotations

import contextlib
import logging
import multiprocessing as mp
import queue as _queue
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .tts_service import TTSError

logger = logging.getLogger(__name__)

_WORKER_READY_TIMEOUT_S = 180.0
_SYNTHESIZE_TIMEOUT_S = 60.0


def _wav_bytes_from_float_array(samples: Any, sample_rate: int) -> bytes:
    """XTTS'in döndürdüğü float32 (numpy/tensor) dalga formunu 16-bit PCM wav'a çevirir."""
    import io
    import wave

    import numpy as np

    arr = np.asarray(samples, dtype=np.float32)
    arr = np.clip(arr, -1.0, 1.0)
    pcm16 = (arr * 32767.0).astype(np.int16)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm16.tobytes())
    return buf.getvalue()


def _worker_loop(
    model_dir: str,
    speaker_wav: str,
    device_pref: str,
    language: str,
    request_q: "mp.Queue",
    response_q: "mp.Queue",
) -> None:
    """Worker süreci ana döngüsü — ayrı process içinde çalışır (izolasyon, bkz. modül docstring'i).

    Başlangıçta modeli yükler + GPU/CPU fallback'i uygular + konuşmacı latent'lerini
    bir kez hesaplar; sonucu `("ready", device)` / `("error", mesaj)` olarak
    `response_q`'ya bildirir. Ardından parent'tan gelen `(job_id, text)` sentez
    job'larını sırayla işler; `None` sentinel'i alınca döngüden çıkar.
    """
    logging.basicConfig(level=logging.INFO)
    log = logging.getLogger("voice.xtts_worker")

    try:
        import torch
        from TTS.tts.configs.xtts_config import XttsConfig
        from TTS.tts.models.xtts import Xtts
    except ImportError as exc:
        response_q.put(("error", f"coqui-tts (TTS) paketi kurulu değil: {exc}. Kurulum: pip install coqui-tts"))
        return

    try:
        config = XttsConfig()
        config.load_json(str(Path(model_dir) / "config.json"))
        model = Xtts.init_from_config(config)
        model.load_checkpoint(config, checkpoint_dir=model_dir, eval=True)
    except Exception as exc:
        response_q.put(("error", f"XTTS checkpoint yüklenemedi ({model_dir}): {exc}"))
        return

    if device_pref in ("auto", "cuda"):
        candidates = ["cuda", "cpu"]
    else:
        candidates = [device_pref]

    active_device: str | None = None
    gpt_cond_latent = None
    speaker_embedding = None
    last_exc: Exception | None = None
    for dev in candidates:
        if dev == "cuda" and not torch.cuda.is_available():
            continue
        try:
            model.to(dev)
            gpt_cond_latent, speaker_embedding = model.get_conditioning_latents(audio_path=[speaker_wav])
            active_device = dev
            log.info("XTTS modeli yüklendi: device=%s", dev)
            break
        except Exception as exc:  # CUDA yok / driver-cudnn uyuşmazlığı / VRAM yetersiz vb.
            last_exc = exc
            log.warning("XTTS model yükleme/latent denemesi başarısız (device=%s): %s", dev, exc)

    if active_device is None:
        response_q.put(("error", f"XTTS modeli hiçbir cihazda çalıştırılamadı: {last_exc}"))
        return

    response_q.put(("ready", active_device))

    while True:
        try:
            job = request_q.get(timeout=1.0)
        except _queue.Empty:
            continue

        if job is None:  # shutdown sentinel
            break

        job_id, text = job
        try:
            t0 = time.monotonic()
            out = model.inference(text, language, gpt_cond_latent, speaker_embedding)
            audio_bytes = _wav_bytes_from_float_array(out["wav"], sample_rate=24000)
            log.info("XTTS sentez tamamlandı (job=%s, %.2fs)", job_id, time.monotonic() - t0)
            response_q.put((job_id, True, audio_bytes))
        except Exception as exc:
            log.exception("XTTS sentez hatası (job=%s)", job_id)
            response_q.put((job_id, False, str(exc)))


class XTTSProvider:
    """XTTS v2 motoru — `TTSProvider` protokolünün ayrı-süreçli implementasyonu.

    `ensure_loaded()` worker sürecini başlatır ve modelin hazır olmasını bekler
    (konuşmacı latent'leri dahil); `synthesize()` yalnızca hazır worker'a
    metin gönderip wav byte'ları döner. `TTSService` tarafında lazy-load +
    idle-unload orkestrasyonu zaten var; bu sınıf yalnızca motor detaylarını
    izole eder (DIP).
    """

    def __init__(self, model_dir: Path, speaker_wav: Path, device_pref: str, language: str) -> None:
        self._model_dir = model_dir
        self._speaker_wav = speaker_wav
        self._device_pref = device_pref
        self._language = language

        # STT ile aynı gerekçe: "spawn" — ana API sürecinde çalışan thread'lerle
        # (uvicorn/asyncio) fork() sonrası paylaşılan kilit/CUDA context riski olmaz.
        self._ctx = mp.get_context("spawn")
        self._request_q: mp.Queue = self._ctx.Queue()
        self._response_q: mp.Queue = self._ctx.Queue()
        self._process: mp.process.BaseProcess | None = None
        self._lock = threading.Lock()
        self._active_device: str | None = None

    @property
    def voice_name(self) -> str:
        return f"xtts:{self._language}:{self._model_dir.name}"

    def is_loaded(self) -> bool:
        return self._process is not None and self._process.is_alive() and self._active_device is not None

    def ensure_loaded(self) -> None:
        with self._lock:
            if self._process is not None and self._process.is_alive() and self._active_device is not None:
                return
            self._terminate_locked()
            self._spawn_worker()

            try:
                status, payload = self._response_q.get(timeout=_WORKER_READY_TIMEOUT_S)
            except _queue.Empty as exc:
                self._terminate_locked()
                raise TTSError("XTTS worker süresi içinde hazır olmadı (timeout)") from exc

            if status != "ready":
                self._terminate_locked()
                raise TTSError(f"XTTS modeli yüklenemedi: {payload}")

            self._active_device = payload

    def _spawn_worker(self) -> None:
        logger.info("XTTS worker süreci başlatılıyor (model_dir=%s device=%s)", self._model_dir, self._device_pref)
        self._process = self._ctx.Process(
            target=_worker_loop,
            args=(
                str(self._model_dir), str(self._speaker_wav), self._device_pref, self._language,
                self._request_q, self._response_q,
            ),
            daemon=True,
            name="xtts-worker",
        )
        self._process.start()

    def synthesize(self, text: str) -> bytes:
        if self._process is None or not self._process.is_alive() or self._active_device is None:
            raise TTSError("XTTS worker hazır değil (ensure_loaded() önce çağrılmalı)")

        job_id = uuid.uuid4().hex
        self._request_q.put((job_id, text))

        try:
            resp_id, ok, payload = self._response_q.get(timeout=_SYNTHESIZE_TIMEOUT_S)
        except _queue.Empty as exc:
            raise TTSError("XTTS worker sentez için yanıt vermedi (timeout)") from exc

        if resp_id != job_id or not ok:
            raise TTSError(f"XTTS sentezi başarısız: {payload}")
        return payload

    def unload(self) -> None:
        with self._lock:
            self._terminate_locked()

    def _terminate_locked(self) -> None:
        """Worker sürecini durdurur. Çağıran `self._lock`'u tutmalıdır."""
        self._active_device = None
        if self._process is None:
            return
        if self._process.is_alive():
            with contextlib.suppress(Exception):
                self._request_q.put(None)
            self._process.join(timeout=5.0)
            if self._process.is_alive():
                self._process.terminate()
        self._process = None
