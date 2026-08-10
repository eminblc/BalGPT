"""RemoteCcGateService — `/remote-cc/*` erişimini aç/kapat yaşam döngüsü (RCC-2).

`features/git_gate/service.py` ile aynı durum-makinesi deseni (open/close/status,
fail-closed — restart sonrası her zaman kapalı, kalıcı tutulmaz), ek olarak
`BridgeMonitor` (`services/bridge_monitor.py`) deseninde bir idle-watcher arka
plan görevi taşır: `settings.remote_cc_gate_idle_minutes` boyunca istek
gelmezse kapı kendiliğinden kapanır (0 = idle-timeout devre dışı, sürekli açık).

`main.py`'ye dokunulmaz — watcher, `features/_registry.py` manifest girdisinin
`startup`/`shutdown` hook'larıyla (bkz. `__init__.py`) başlatılıp durdurulur.
"""
from __future__ import annotations

import asyncio
import logging

from ...guards.runtime_state import (
    get_remote_cc_gate_idle_seconds,
    is_remote_cc_gate_open,
    set_remote_cc_gate_open,
)

logger = logging.getLogger(__name__)

_IDLE_CHECK_INTERVAL_SECONDS = 60


class RemoteCcGateService:
    """Remote CC gate durum makinesi + idle-watcher (SRP: yalnızca kapı yaşam döngüsü)."""

    def __init__(self) -> None:
        self._idle_task: asyncio.Task | None = None

    # ── Durum makinesi ────────────────────────────────────────────────

    def open(self) -> dict:
        """Kapıyı açar. Returns: {"open": True, "idle_seconds": 0.0}"""
        set_remote_cc_gate_open(True)
        return self.status()

    def close(self) -> None:
        """Kapıyı kapatır."""
        set_remote_cc_gate_open(False)

    def status(self) -> dict:
        """Mevcut durumu döndürür (network çağrısı yapmaz)."""
        return {"open": is_remote_cc_gate_open(), "idle_seconds": get_remote_cc_gate_idle_seconds()}

    # ── Idle-watcher ─────────────────────────────────────────────────

    async def start_idle_watcher(self) -> None:
        """Arka plan idle-timeout görevini başlatır (registry startup hook'undan çağrılır)."""
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = asyncio.create_task(self._idle_loop())
            logger.info("RemoteCcGateService idle-watcher başlatıldı")

    async def stop_idle_watcher(self) -> None:
        """Arka plan görevini iptal eder ve tamamlanmasını bekler (registry shutdown hook'undan çağrılır)."""
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
            try:
                await self._idle_task
            except asyncio.CancelledError:
                pass

    async def _idle_loop(self) -> None:
        while True:
            await asyncio.sleep(_IDLE_CHECK_INTERVAL_SECONDS)
            try:
                await self._check_idle_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("RemoteCcGateService idle-watcher döngüsünde beklenmedik hata")

    async def _check_idle_once(self) -> None:
        """Tek bir idle kontrolü — sleep'e bağlı olmadığı için testler doğrudan çağırabilir."""
        from ...config import settings

        idle_minutes = settings.remote_cc_gate_idle_minutes
        if idle_minutes <= 0:
            return
        if not is_remote_cc_gate_open():
            return
        if get_remote_cc_gate_idle_seconds() < idle_minutes * 60:
            return
        self.close()
        logger.info("RemoteCcGateService %d dk hareketsizlik nedeniyle otomatik kapatıldı", idle_minutes)
        await self._notify_owner_closed()

    async def _notify_owner_closed(self) -> None:
        from ...config import settings

        if not settings.owner_id:
            return
        try:
            from ...adapters.messenger.messenger_factory import get_messenger
            from ...i18n import t

            await get_messenger().send_text(
                settings.owner_id, t("remote_cc.gate_idle_closed", settings.default_language)
            )
        except Exception:
            logger.debug("RemoteCcGateService idle-close bildirimi gönderilemedi", exc_info=True)


_service: RemoteCcGateService | None = None


def get_remote_cc_gate_service() -> RemoteCcGateService:
    """Modül düzeyinde singleton — komutlar, router ve registry hook'ları bu fonksiyonla erişir."""
    global _service
    if _service is None:
        _service = RemoteCcGateService()
    return _service
