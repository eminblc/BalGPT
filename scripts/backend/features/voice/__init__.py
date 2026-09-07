"""Sesli asistan modülü — facade (RVOICE-*).

Alt modüller:
    stt_service     — faster-whisper STT, izole worker süreci (RVOICE-1)
    tts_service     — Piper TTS, cümle bazlı sentez + LRU önbellek (RVOICE-2)
    runtime_control — kalıcı aç/kapa switch'i + worker unload (RVOICE-3 §5.9)
    concierge       — bloklanmayan durum cevaplayıcı (RVOICE-4 §5.5)
    task_router     — görev yönlendirme + paralel oturum (RVOICE-5 §5.6)

Diğer bileşenler (çoklu proje bağlamı, vb.) sonraki RVOICE-* item'larında bu
paket altına eklenir. WS kanalı protokolü `routers/remote/_voice.py`
içindedir (RVOICE-3).
"""
from .concierge import VoiceConcierge, VoiceIntent, get_voice_concierge
from .runtime_control import apply_voice_auto_parallel_change, apply_voice_enabled_change
from .stt_service import STTError, STTService, get_stt_service
from .task_router import VoiceTaskRouter
from .tts_service import (
    FallbackTTSProvider, TTSError, TTSProvider, TTSService, get_tts_provider, get_tts_service,
    split_sentences,
)

__all__ = [
    "STTError",
    "STTService",
    "get_stt_service",
    "FallbackTTSProvider",
    "TTSError",
    "TTSProvider",
    "TTSService",
    "get_tts_provider",
    "get_tts_service",
    "split_sentences",
    "apply_voice_enabled_change",
    "apply_voice_auto_parallel_change",
    "VoiceConcierge",
    "VoiceIntent",
    "get_voice_concierge",
    "VoiceTaskRouter",
]
