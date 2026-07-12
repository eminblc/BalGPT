#!/usr/bin/env python3
"""XTTS v2 worker — bağımsız süreç, izole venv içinde çalışır (RVOICE-XTTS-7).

Bu dosya kasıtlı olarak `backend` paketinden HİÇBİR ŞEY import etmez ve
doğrudan bir script olarak (`<xtts_venv>/bin/python xtts_worker_main.py ...`)
çalıştırılır — `-m backend.features.voice...` İLE ÇALIŞTIRILMAMALIDIR, aksi
halde `features/voice/__init__.py` paket zinciri tetiklenir ve `backend`'in
ana venv'e özel bağımlılıkları (pydantic-settings vb., bu izole venv'de kurulu
değil) import hatasına yol açar. `xtts_provider.py::XTTSProvider` bu dosyayı
her zaman mutlak dosya yoluyla çağırır (bkz. o modülün docstring'i).

Neden ayrı venv: `nvidia-cudnn-cu12` (STT/faster-whisper) ile `nvidia-cudnn-cu13`
(torch/XTTS) aynı venv'de aynı `site-packages/nvidia/cudnn/lib/` yoluna
kurulunca dosyaları birbirinin üzerine yazıyor ve karışık sürümlü bir cuDNN
kurulumu `CUDNN_STATUS_SUBLIBRARY_VERSION_MISMATCH` hatasına yol açıyor
(bkz. `reports/xtts_cudnn_conflict_diagnosis_2026-07-12.md`, Seçenek A). Bu
worker kendi izole venv'inde (`scripts/backend/xtts_venv/`) çalıştığı için bu
paket asla ana venv'in `nvidia-cudnn-cu12` kurulumuyla aynı `site-packages`'ı
paylaşmaz.

Protokol (satır-bazlı JSON, stdin/stdout üzerinden):
    Parent → worker (stdin, her satır bir JSON obje):
        {"job_id": "...", "text": "..."}     — sentez isteği
        (stdin kapatılırsa/EOF alınırsa worker temiz şekilde çıkar)

    Worker → parent (stdout, her satır bir JSON obje):
        {"type": "ready", "device": "cuda"|"cpu"}       — model hazır
        {"type": "fatal", "message": "..."}             — model hiç yüklenemedi, worker çıkar
        {"type": "result", "job_id": "...", "ok": true, "audio_b64": "..."}
        {"type": "result", "job_id": "...", "ok": false, "error": "..."}

ÖNEMLİ — stdout kirlenmesi koruması: torch/transformers/TTS gibi kütüphaneler
sentez sırasında stdout'a serbestçe `print()`/ilerleme çubuğu yazabilir; bu,
JSON-satır protokolünü bozar. Bu yüzden gerçek stdout fd'si en başta
`os.dup(1)` ile ayrı bir dosya nesnesine klonlanır (yalnızca protokol bunu
kullanır) ve `sys.stdout` stderr'e yönlendirilir — kütüphane çıktıları/loglar
stderr'e gider, parent bunları ayrı bir thread'de okuyup `logger`'a aktarır
(bkz. `xtts_provider.py::_stderr_reader_loop`).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

# stdout'u protokol için ayrı bir fd'ye klonla, ardından sys.stdout'u stderr'e
# yönlendir — bu satırdan SONRA yapılan hiçbir import/kütüphane çağrısı
# protokolü kirletemez.
_protocol_out = os.fdopen(os.dup(1), "w", buffering=1)
sys.stdout = sys.stderr

logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("xtts_worker")


def _send(msg: dict) -> None:
    _protocol_out.write(json.dumps(msg, ensure_ascii=False) + "\n")
    _protocol_out.flush()


def _wav_bytes_from_float_array(samples, sample_rate: int) -> bytes:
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--speaker-wav", required=True)
    parser.add_argument("--device", default="auto")
    parser.add_argument("--language", default="tr")
    args = parser.parse_args()

    try:
        import torch
        from TTS.tts.configs.xtts_config import XttsConfig
        from TTS.tts.models.xtts import Xtts
    except ImportError as exc:
        _send({"type": "fatal", "message": f"coqui-tts (TTS) paketi izole venv'de kurulu değil: {exc}"})
        return 1

    try:
        config = XttsConfig()
        config.load_json(os.path.join(args.model_dir, "config.json"))
        model = Xtts.init_from_config(config)
        model.load_checkpoint(config, checkpoint_dir=args.model_dir, eval=True)
    except Exception as exc:
        _send({"type": "fatal", "message": f"XTTS checkpoint yüklenemedi ({args.model_dir}): {exc}"})
        return 1

    if args.device in ("auto", "cuda"):
        candidates = ["cuda", "cpu"]
    else:
        candidates = [args.device]

    active_device = None
    gpt_cond_latent = None
    speaker_embedding = None
    last_exc: Exception | None = None
    for dev in candidates:
        if dev == "cuda" and not torch.cuda.is_available():
            continue
        try:
            model.to(dev)
            gpt_cond_latent, speaker_embedding = model.get_conditioning_latents(audio_path=[args.speaker_wav])
            active_device = dev
            log.info("XTTS modeli yüklendi: device=%s", dev)
            break
        except Exception as exc:  # CUDA yok / driver-cudnn uyuşmazlığı / VRAM yetersiz vb.
            last_exc = exc
            log.warning("XTTS model yükleme/latent denemesi başarısız (device=%s): %s", dev, exc)

    if active_device is None:
        _send({"type": "fatal", "message": f"XTTS modeli hiçbir cihazda çalıştırılamadı: {last_exc}"})
        return 1

    _send({"type": "ready", "device": active_device})

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            job = json.loads(line)
        except json.JSONDecodeError:
            log.warning("Geçersiz JSON satırı yok sayıldı: %r", line)
            continue

        job_id = job.get("job_id")
        text = job.get("text", "")
        try:
            t0 = time.monotonic()
            out = model.inference(text, args.language, gpt_cond_latent, speaker_embedding)
            audio_bytes = _wav_bytes_from_float_array(out["wav"], sample_rate=24000)
            log.info("XTTS sentez tamamlandı (job=%s, %.2fs)", job_id, time.monotonic() - t0)
            import base64
            _send({"type": "result", "job_id": job_id, "ok": True, "audio_b64": base64.b64encode(audio_bytes).decode("ascii")})
        except Exception as exc:
            log.exception("XTTS sentez hatası (job=%s)", job_id)
            _send({"type": "result", "job_id": job_id, "ok": False, "error": str(exc)})

    log.info("stdin kapandı — worker çıkıyor")
    return 0


if __name__ == "__main__":
    sys.exit(main())
