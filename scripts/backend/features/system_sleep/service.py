"""SystemSleepService — `/sleep` akışının orkestrasyonu (SLEEP-1).

Sıra (her adım bir öncekinin başarısına bağlı; hiçbir hata yolunda askıya
alma YAPILMAZ):

  1. Aynı anda ikinci uyku yok (busy)          → reporter.failed(busy)
  2. Destek kontrolü (Linux, mem, rtc, yetki)  → reporter.failed(neden)
  3. RTC alarmını kur + sysfs'ten doğrula      → olmazsa reporter.failed(neden)
  4. Planlanan uyanma saatini GÖNDER           → gönderilemezse alarm silinir,
                                                 uyunmaz (owner habersiz kalmasın)
  5. Kısa bekleme, sonra `systemctl suspend`   → olmazsa alarm silinir
  6. Askıdan dönüşü bekle (çekirdek saatleri)  → hiç uyunmadıysa alarm silinir
  7. Erken uyanıldıysa kalan alarmı sil, "uyandım" + gerçek süre

Kapatma / yeniden başlatma hiçbir adımda yoktur. Denetim izi: bu modülün
logger'ı `security.log`'a da yazar (`logging_config.py`), olaylar WARNING.

Metin üretmez — kullanıcıya giden her şey `SleepReporter` üzerinden, i18n
anahtarı + parametre olarak çıkar (SRP: orkestrasyon ≠ sunum).
"""
from __future__ import annotations

import asyncio
import logging
from enum import Enum
from typing import Awaitable, Callable, Protocol

from .rtc import RtcAlarmError, RtcWakeAlarm
from .support import SleepProblem, SleepSupportChecker
from .suspend import SuspendError, SystemSuspender
from .wake_watch import WakeWatcher

logger = logging.getLogger(__name__)


class SleepOutcome(str, Enum):
    WOKE = "woke"
    BUSY = "busy"
    UNSUPPORTED = "unsupported"
    ALARM_FAILED = "alarm_failed"
    NOTIFY_FAILED = "notify_failed"
    SUSPEND_FAILED = "suspend_failed"
    NOT_SUSPENDED = "not_suspended"


class SleepReporter(Protocol):
    """Akış olaylarını kullanıcıya iletir (komut katmanı uygular)."""

    async def planned(self, *, minutes: int, wake_at_epoch: int) -> None:
        """Uyku öncesi son mesaj — hata fırlatırsa uyunmaz."""
        ...

    async def failed(self, *, key: str, params: dict) -> None:
        ...

    async def woke(self, *, slept_seconds: float, planned_minutes: int) -> None:
        ...


class SystemSleepService:
    def __init__(
        self,
        *,
        alarm: RtcWakeAlarm,
        suspender: SystemSuspender,
        watcher: WakeWatcher,
        support: SleepSupportChecker,
        settle_seconds: float = 2.0,
        resume_grace_seconds: float = 90.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._alarm = alarm
        self._suspender = suspender
        self._watcher = watcher
        self._support = support
        self._settle = settle_seconds
        self._grace = resume_grace_seconds
        self._sleep = sleep
        self._busy = False
        self._task: asyncio.Task | None = None

    def is_busy(self) -> bool:
        return self._busy

    def check_support(self) -> SleepProblem | None:
        return self._support.problem()

    def start(self, minutes: int, reporter: SleepReporter) -> asyncio.Task:
        """Akışı arka plan görevi olarak başlatır (komut hemen döner)."""
        task = asyncio.create_task(self.run(minutes, reporter), name="system_sleep")
        self._task = task  # referans tut — GC görevi yarıda bırakmasın
        return task

    async def run(self, minutes: int, reporter: SleepReporter) -> SleepOutcome:
        if self._busy:
            logger.warning("system_sleep: reddedildi — süren bir uyku akışı var")
            await self._safe_failed(reporter, "sleep.reason_busy", {})
            return SleepOutcome.BUSY
        self._busy = True
        try:
            return await self._run(minutes, reporter)
        finally:
            self._busy = False

    async def _run(self, minutes: int, reporter: SleepReporter) -> SleepOutcome:
        logger.warning("system_sleep: uyku akışı başladı minutes=%d", minutes)

        problem = self._support.problem()
        if problem is not None:
            logger.warning("system_sleep: desteklenmiyor key=%s", problem.key)
            await self._safe_failed(reporter, problem.key, problem.params)
            return SleepOutcome.UNSUPPORTED

        try:
            wake_at = await self._alarm.arm(minutes * 60)
        except RtcAlarmError as exc:
            logger.warning("system_sleep: RTC alarmı kurulamadı — uyunmadı key=%s params=%s", exc.key, exc.params)
            await self._safe_failed(reporter, exc.key, exc.params)
            return SleepOutcome.ALARM_FAILED
        except Exception as exc:  # noqa: BLE001 — beklenmeyen hata da uyutmamalı
            logger.exception("system_sleep: RTC alarmı beklenmeyen hata — uyunmadı")
            await self._safe_failed(reporter, "sleep.reason_unexpected", {"error": type(exc).__name__})
            return SleepOutcome.ALARM_FAILED
        logger.warning("system_sleep: RTC alarmı doğrulandı wake_at=%d", wake_at)

        try:
            await reporter.planned(minutes=minutes, wake_at_epoch=wake_at)
        except Exception:  # noqa: BLE001
            logger.exception("system_sleep: planlanan saat mesajı gönderilemedi — uyunmadı, alarm siliniyor")
            await self._alarm.disarm()
            return SleepOutcome.NOTIFY_FAILED

        await self._sleep(self._settle)  # giden mesaj ağdan çıksın
        baseline = self._watcher.mark()
        try:
            await self._suspender.suspend()
        except Exception as exc:  # noqa: BLE001
            key = exc.key if isinstance(exc, SuspendError) else "sleep.reason_unexpected"
            params = exc.params if isinstance(exc, SuspendError) else {"error": type(exc).__name__}
            logger.warning("system_sleep: askıya alma başarısız — alarm siliniyor key=%s params=%s", key, params)
            await self._alarm.disarm()
            await self._safe_failed(reporter, key, params)
            return SleepOutcome.SUSPEND_FAILED
        logger.warning("system_sleep: systemctl suspend verildi")

        slept = await self._watcher.wait_for_resume(baseline, self._grace)
        if slept is None:
            logger.warning("system_sleep: askıya alma gerçekleşmedi — alarm siliniyor")
            await self._alarm.disarm()
            await self._safe_failed(reporter, "sleep.reason_not_suspended", {"grace": int(self._grace)})
            return SleepOutcome.NOT_SUSPENDED

        logger.warning("system_sleep: uyanıldı slept_seconds=%.0f planned_minutes=%d", slept, minutes)
        await self._alarm.disarm_if_pending()
        try:
            await reporter.woke(slept_seconds=slept, planned_minutes=minutes)
        except Exception:  # noqa: BLE001 — bildirim gitmese de akış bitti
            logger.exception("system_sleep: 'uyandım' mesajı gönderilemedi")
        return SleepOutcome.WOKE

    @staticmethod
    async def _safe_failed(reporter: SleepReporter, key: str, params: dict) -> None:
        try:
            await reporter.failed(key=key, params=params)
        except Exception:  # noqa: BLE001
            logger.exception("system_sleep: hata mesajı gönderilemedi key=%s", key)


def build_system_sleep_service() -> SystemSleepService:
    """Factory — gerçek bağımlılıkları bağlar (DIP: tüketiciler somut sınıf kurmaz)."""
    from ...config import settings
    from .privileged import AllowlistedPrivilegedRunner, SudoExecRunner
    from .wake_watch import LinuxSuspendClock

    runner = AllowlistedPrivilegedRunner(SudoExecRunner())
    alarm = RtcWakeAlarm(runner)
    return SystemSleepService(
        alarm=alarm,
        suspender=SystemSuspender(runner),
        watcher=WakeWatcher(LinuxSuspendClock()),
        support=SleepSupportChecker(
            wakealarm_path=alarm.wakealarm_path,
            privilege_available=lambda: bool(settings.system_psswrd.get_secret_value()),
        ),
    )


_service: SystemSleepService | None = None


def get_system_sleep_service() -> SystemSleepService:
    """Modül düzeyinde singleton — busy durumu süreç boyunca tek yerde tutulur."""
    global _service
    if _service is None:
        _service = build_system_sleep_service()
    return _service


__all__ = [
    "SleepOutcome",
    "SleepReporter",
    "SystemSleepService",
    "build_system_sleep_service",
    "get_system_sleep_service",
]
