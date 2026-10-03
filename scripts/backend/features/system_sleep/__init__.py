"""Sunucuyu süreli uyutma paketi (SLEEP-1) — `/sleep <süre>` komutunun iş katmanı.

Alt modüller:
  duration   — `/sleep` argümanı → dakika (1–720), biçim/sınır hataları
  privileged — `PrivilegedRunner` + mevcut desktop `sudo_exec` adaptörü +
               yalnız rtcwake/systemctl suspend geçiren izin listesi
  rtc        — RTC uyandırma alarmı: kur, sysfs'ten doğrula, temizle
  suspend    — `systemctl suspend` (kapatma/yeniden başlatma YOK)
  wake_watch — askıdan dönüşü çekirdek saatleriyle tespit, gerçek uyku süresi
  support    — Linux / mem / rtc / yetki ön kontrolü
  service    — `SystemSleepService` orkestrasyonu + `get_system_sleep_service()`
"""
from .duration import (
    SLEEP_MAX_MINUTES,
    SLEEP_MIN_MINUTES,
    SleepDurationError,
    SleepDurationParser,
)
from .service import (
    SleepOutcome,
    SleepReporter,
    SystemSleepService,
    build_system_sleep_service,
    get_system_sleep_service,
)
from .support import SleepProblem

__all__ = [
    "SLEEP_MAX_MINUTES",
    "SLEEP_MIN_MINUTES",
    "SleepDurationError",
    "SleepDurationParser",
    "SleepOutcome",
    "SleepProblem",
    "SleepReporter",
    "SystemSleepService",
    "build_system_sleep_service",
    "get_system_sleep_service",
]
