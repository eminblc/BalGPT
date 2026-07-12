"""Voice asistanı kalıcı aç/kapa switch'i (RVOICE-3 §5.9).

`voice_runtime_enabled` (bkz. `guards/runtime_state.py`) `settings_repo`
üzerinden kalıcı tutulur (servis restart'ında korunur); varsayılanı `.env`'deki
`VOICE_ENABLED` belirler (main.py startup'ta yüklenir), web'den yapılan
değişiklik onu geçersiz kılar.

Kapatılınca: aktif `/remote/voice/ws` bağlantıları zorla kapatılır + STT/TTS
worker'ları hemen bellekten atılır (idle-unload'un elle tetiklenmiş hali) —
`DESKTOP_ENABLED` güvenlik/maliyet deseniyle simetrik.

`apply_voice_auto_parallel_change()` (RVOICE-5 §5.6): aynı kalıcı-toggle
deseniyle "sormadan paralel başlat" ayarını yönetir — soket/worker etkisi yok,
yalnızca `task_router.py::VoiceTaskRouter`'ın teyit isteyip istemeyeceğini belirler.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# WebSocket close code: voice runtime switch kapalı (RVOICE-3 §5.9).
_CLOSE_CODE_VOICE_DISABLED = 4404


async def apply_voice_enabled_change(sender: str, enabled: bool) -> bool:
    """Global voice runtime switch'ini değiştirir ve kalıcı kaydeder.

    `POST /remote/api/voice/enabled` (`routers/remote/_voice.py`) bu fonksiyonu
    çağırır — `apply_thinking_change`/`apply_effort_change` ile aynı Extract
    Method deseni (DRY).

    Returns:
        changed — False ise zaten o durumdaydı (persist tekrarlanmaz, soket/worker
        kapatma tetiklenmez).
    """
    from ...guards.runtime_state import (
        get_voice_runtime_enabled, pop_active_remote_sockets_by_kind, set_voice_runtime_enabled,
    )
    from ...store.repositories.settings_repo import user_setting_set

    if enabled == get_voice_runtime_enabled():
        return False

    set_voice_runtime_enabled(enabled)
    await user_setting_set(sender, "voice_enabled", "1" if enabled else "0")

    if not enabled:
        for ws in pop_active_remote_sockets_by_kind("voice"):
            try:
                await ws.close(code=_CLOSE_CODE_VOICE_DISABLED)
            except Exception:
                logger.warning("Voice WS kapatılırken hata (yok sayılıyor)", exc_info=True)
        _unload_workers()

    return True


async def apply_voice_auto_parallel_change(sender: str, enabled: bool) -> bool:
    """"Sormadan paralel başlat" ayarını değiştirir ve kalıcı kaydeder (RVOICE-5 §5.6).

    `POST /remote/api/voice/auto_parallel` (`routers/remote/_voice.py`) bu
    fonksiyonu çağırır — `apply_voice_enabled_change` ile aynı Extract Method
    deseni; soket/worker kapatma tetiklenmez (yalnızca teyit davranışını etkiler).

    Returns:
        changed — False ise zaten o durumdaydı (persist tekrarlanmaz).
    """
    from ...guards.runtime_state import (
        get_voice_auto_parallel_enabled, set_voice_auto_parallel_enabled,
    )
    from ...store.repositories.settings_repo import user_setting_set

    if enabled == get_voice_auto_parallel_enabled():
        return False

    set_voice_auto_parallel_enabled(enabled)
    await user_setting_set(sender, "voice_auto_parallel", "1" if enabled else "0")
    return True


def _unload_workers() -> None:
    """STT/TTS worker'larını hemen bellekten atar (kapatma anında, idle beklemeden)."""
    try:
        from .stt_service import get_stt_service
        get_stt_service().unload_now()
    except Exception:
        logger.warning("STT worker unload sırasında hata", exc_info=True)
    try:
        from .tts_service import get_tts_service
        get_tts_service().unload_now()
    except Exception:
        logger.warning("TTS worker unload sırasında hata", exc_info=True)
