"""XTTS v2 (coqui-tts) motoru — izole venv'de ayrı worker süreci (RVOICE-XTTS-3, RVOICE-XTTS-7).

`TTSService` yalnızca `TTSProvider` protokolü (bkz. `tts_service.py`) üzerinden
çalıştığı için bu sınıf o protokolü uygular; `PiperTTSProvider`'ın yerine
`VOICE_TTS_BACKEND=xtts` ile geçilebilir (LSP).

Neden ayrı VENV (RVOICE-XTTS-7 — RVOICE-XTTS-2/3'ün devamı): `nvidia-cudnn-cu12`
(STT/faster-whisper'ın `LD_LIBRARY_PATH`'e eklediği) ile `nvidia-cudnn-cu13`
(torch/XTTS'in bundle ettiği) aynı venv'de aynı `site-packages/nvidia/cudnn/lib/`
yoluna kurulunca dosyaları birbirinin üzerine yazıyor — karışık sürümlü cuDNN
kurulumu `CUDNN_STATUS_SUBLIBRARY_VERSION_MISMATCH` hatasına yol açıyordu
(tam analiz: `reports/xtts_cudnn_conflict_diagnosis_2026-07-12.md`, Seçenek A).
Bu yüzden XTTS worker'ı artık ana venv içinde `multiprocessing` ile DEĞİL,
kendi izole venv'inde (`VOICE_TTS_XTTS_VENV_PYTHON`, varsayılan
`scripts/backend/xtts_venv/bin/python`) ayrı bir OS sürecinde (`subprocess`)
çalıştırılıyor — iki cuDNN paketi asla aynı `site-packages`'ı paylaşmıyor.
Piper motoruna hiç dokunulmadı; `VOICE_TTS_BACKEND=piper` ile her zaman geri
dönülebilir.

İletişim protokolü satır-bazlı JSON (stdin/stdout) — `xtts_worker_main.py`
docstring'inde tanımlı. Worker süreci `backend` paketinden bağımsızdır (izole
venv'de `backend`'in ana bağımlılıkları kurulu değildir); bu yüzden
`multiprocessing.Queue`/pickle yerine metin tabanlı bir protokol kullanılır.

`ensure_loaded()` worker sürecini başlatır ve modelin hazır olmasını bekler
(konuşmacı latent'leri dahil, GPU→CPU fallback dahil); `synthesize()` yalnızca
hazır worker'a metin gönderip wav byte'ları döner. `TTSService` tarafında
lazy-load + idle-unload orkestrasyonu zaten var; bu sınıf yalnızca motor
detaylarını izole eder (DIP).

`xtts_venv` kurulu değilse (`VOICE_TTS_XTTS_VENV_PYTHON` yoksa) `ensure_loaded()`
ilk çağrıda `TTSError` döner; modül import'u başarısız olmaz.

Public API:
    XTTSProvider(model_dir, speaker_wav, device_pref, language, venv_python) -> TTSProvider
"""
from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .tts_service import TTSError

logger = logging.getLogger(__name__)

_WORKER_READY_TIMEOUT_S = 180.0
_SYNTHESIZE_TIMEOUT_S = 60.0
_TERMINATE_WAIT_S = 5.0

_WORKER_SCRIPT = Path(__file__).resolve().with_name("xtts_worker_main.py")


class XTTSProvider:
    """XTTS v2 motoru — `TTSProvider` protokolünün izole-venv/ayrı-süreçli implementasyonu."""

    def __init__(
        self,
        model_dir: Path,
        speaker_wav: Path,
        device_pref: str,
        language: str,
        venv_python: Path,
    ) -> None:
        self._model_dir = model_dir
        self._speaker_wav = speaker_wav
        self._device_pref = device_pref
        self._language = language
        self._venv_python = venv_python

        self._proc: subprocess.Popen | None = None
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._active_device: str | None = None

        self._ready_event = threading.Event()
        self._ready_ok: bool = False
        self._ready_message: str = ""

        self._pending: dict[str, threading.Event] = {}
        self._results: dict[str, tuple[bool, str]] = {}  # job_id -> (ok, audio_b64 | error)
        self._pending_lock = threading.Lock()

    @property
    def voice_name(self) -> str:
        return f"xtts:{self._language}:{self._model_dir.name}"

    def is_loaded(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and self._active_device is not None

    def ensure_loaded(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None and self._active_device is not None:
                return
            self._terminate_locked()

            if not self._venv_python.is_file():
                raise TTSError(
                    f"XTTS izole venv Python'u bulunamadı: {self._venv_python}. "
                    "Kurulum: bash install.sh --reconfigure-capabilities (VOICE_ENABLED=true) "
                    "veya elle: python3 -m venv scripts/backend/xtts_venv && "
                    "scripts/backend/xtts_venv/bin/pip install -r scripts/backend/requirements/voice_xtts.txt"
                )
            if not _WORKER_SCRIPT.is_file():
                raise TTSError(f"XTTS worker betiği bulunamadı: {_WORKER_SCRIPT}")

            self._ready_event.clear()
            self._ready_ok = False
            self._ready_message = ""
            self._spawn_worker()

            if not self._ready_event.wait(timeout=_WORKER_READY_TIMEOUT_S):
                self._terminate_locked()
                raise TTSError("XTTS worker süresi içinde hazır olmadı (timeout)")

            if not self._ready_ok:
                self._terminate_locked()
                raise TTSError(f"XTTS modeli yüklenemedi: {self._ready_message}")

            self._active_device = self._ready_message

    def _spawn_worker(self) -> None:
        logger.info(
            "XTTS worker süreci başlatılıyor (venv=%s model_dir=%s device=%s)",
            self._venv_python, self._model_dir, self._device_pref,
        )
        self._proc = subprocess.Popen(
            [
                str(self._venv_python), str(_WORKER_SCRIPT),
                "--model-dir", str(self._model_dir),
                "--speaker-wav", str(self._speaker_wav),
                "--device", self._device_pref,
                "--language", self._language,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=self._worker_env(),
        )
        self._stdout_thread = threading.Thread(
            target=self._stdout_reader_loop, daemon=True, name="xtts-stdout-reader"
        )
        self._stdout_thread.start()
        self._stderr_thread = threading.Thread(
            target=self._stderr_reader_loop, daemon=True, name="xtts-stderr-reader"
        )
        self._stderr_thread.start()

    def _worker_env(self) -> dict[str, str]:
        """Worker sürecine geçilecek ortamı hazırlar.

        `stt_service.py::_configure_cuda_lib_path()` STT worker'ı için ana
        venv'in `nvidia-cudnn-cu12` yolunu PARENT sürecin (bu API process'inin)
        `os.environ["LD_LIBRARY_PATH"]`'ine yazıyor (RVOICE-16) — `subprocess.Popen`
        varsayılan olarak parent env'i miras aldığından bu değer XTTS worker'ına
        da geçiyordu ve izole venv'in kendi `nvidia-cudnn-cu13` kütüphaneleri
        yerine cu12 kütüphanelerinin bulunmasına, dolayısıyla
        `CUDNN_STATUS_SUBLIBRARY_VERSION_MISMATCH` ile GPU→CPU fallback'e yol
        açıyordu (izole venv'e rağmen). STT'nin env mutasyonuna dokunmadan,
        yalnızca XTTS worker'ının kendi ortam kopyasından `LD_LIBRARY_PATH`'i
        siliyoruz — worker kendi venv'inin `site-packages/nvidia/cudnn` yolunu
        torch'un kendi bundle mekanizmasıyla bulur.
        """
        env = os.environ.copy()
        env.pop("LD_LIBRARY_PATH", None)
        return env

    def _stdout_reader_loop(self) -> None:
        """Worker'ın protokol stdout'unu okur — `ready`/`fatal`/`result` mesajlarını işler.

        Akış EOF ile biterse (worker çöktü/çıktı) bekleyen tüm istekler hataya
        düşürülür — çağıran thread'ler sonsuza kadar bloklanmaz.
        """
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning("XTTS worker'dan geçersiz JSON satırı yok sayıldı: %r", line)
                    continue
                self._handle_message(msg, proc=proc)
        except Exception:
            logger.exception("XTTS stdout okuma thread'inde hata")
        finally:
            # RVOICE-AUDIT-003: yalnızca HÂLÂ güncel olan sürecin EOF'u bekleyenleri
            # düşürür. `unload()` → `ensure_loaded()` art arda gelince eski sürecin
            # geç EOF'u yeni worker'ın `_ready_event`'ini "stdout EOF" hatasıyla
            # kapatıyor, yeni yükleme sahte TTSError ile başarısız oluyordu.
            if self._proc is proc:
                self._fail_all_pending("XTTS worker süreci sonlandı (stdout EOF)")
            else:
                logger.debug("XTTS: eski worker'ın stdout EOF'u yok sayıldı (süreç değişmiş)")

    def _handle_message(self, msg: dict, proc: "subprocess.Popen | None" = None) -> None:
        if proc is not None and self._proc is not proc:
            return  # eski sürecin geç mesajı — güncel worker'ı etkilemesin
        msg_type = msg.get("type")
        if msg_type == "ready":
            self._ready_ok = True
            self._ready_message = msg.get("device", "cpu")
            self._ready_event.set()
        elif msg_type == "fatal":
            self._ready_ok = False
            self._ready_message = msg.get("message", "bilinmeyen hata")
            self._ready_event.set()
        elif msg_type == "result":
            job_id = msg.get("job_id")
            ok = bool(msg.get("ok"))
            payload = msg.get("audio_b64", "") if ok else msg.get("error", "bilinmeyen hata")
            with self._pending_lock:
                event = self._pending.get(job_id)
                if event is None:
                    return
                self._results[job_id] = (ok, payload)
                event.set()
        else:
            logger.warning("XTTS worker'dan bilinmeyen mesaj tipi: %r", msg_type)

    def _stderr_reader_loop(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stderr is not None
        with contextlib.suppress(Exception):
            for line in proc.stderr:
                line = line.rstrip()
                if line:
                    logger.info("xtts-worker: %s", line)

    def _fail_all_pending(self, message: str) -> None:
        if not self._ready_event.is_set():
            self._ready_ok = False
            self._ready_message = message
            self._ready_event.set()
        with self._pending_lock:
            for job_id, event in self._pending.items():
                self._results[job_id] = (False, message)
                event.set()

    def synthesize(self, text: str) -> bytes:
        if self._proc is None or self._proc.poll() is not None or self._active_device is None:
            raise TTSError("XTTS worker hazır değil (ensure_loaded() önce çağrılmalı)")

        job_id = uuid.uuid4().hex
        event = threading.Event()
        with self._pending_lock:
            self._pending[job_id] = event

        try:
            with self._write_lock:
                assert self._proc.stdin is not None
                self._proc.stdin.write(json.dumps({"job_id": job_id, "text": text}) + "\n")
                self._proc.stdin.flush()

            if not event.wait(timeout=_SYNTHESIZE_TIMEOUT_S):
                raise TTSError("XTTS worker sentez için yanıt vermedi (timeout)")

            with self._pending_lock:
                ok, payload = self._results.pop(job_id, (False, "yanıt bulunamadı"))
        finally:
            with self._pending_lock:
                self._pending.pop(job_id, None)

        if not ok:
            raise TTSError(f"XTTS sentezi başarısız: {payload}")
        return base64.b64decode(payload)

    def unload(self) -> None:
        with self._lock:
            self._terminate_locked()

    def _terminate_locked(self) -> None:
        """Worker sürecini durdurur. Çağıran `self._lock`'u tutmalıdır."""
        self._active_device = None
        if self._proc is None:
            return
        proc = self._proc
        self._proc = None
        if proc.poll() is None:
            with contextlib.suppress(Exception):
                if proc.stdin:
                    proc.stdin.close()
            try:
                proc.wait(timeout=_TERMINATE_WAIT_S)
            except subprocess.TimeoutExpired:
                proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=_TERMINATE_WAIT_S)
                if proc.poll() is None:
                    proc.kill()
        self._fail_all_pending("XTTS worker kapatıldı")
