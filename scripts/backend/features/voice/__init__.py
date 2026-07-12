"""Sesli asistan modülü — facade (RVOICE-*).

Alt modüller:
    stt_service — faster-whisper STT, izole worker süreci (RVOICE-1)

Diğer bileşenler (TTS, WS kanalı, concierge, vb.) sonraki RVOICE-* item'larında
bu paket altına eklenir.
"""
from .stt_service import STTError, STTService, get_stt_service

__all__ = [
    "STTError",
    "STTService",
    "get_stt_service",
]
