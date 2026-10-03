"""RTC uyandırma alarmı — kur, doğrula, temizle (SLEEP-1, SRP).

Kurma: `rtcwake -d rtc0 -m no -s <saniye>` — `-m no` yalnızca alarmı yazar,
makineyi uyutmaz/kapatmaz. Doğrulama: `/sys/class/rtc/rtc0/wakealarm`
(epoch saniye, herkes okuyabilir) beklenen zamanın `tolerance` saniye
yakınında olmalı. RTC'nin UTC tutması gerekir — sysfs değeri epoch'tur,
yerel saate çevrim yalnız mesajda yapılır.

Hata metni değil i18n anahtarı taşır (`RtcAlarmError.key`).
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Callable

from .privileged import PrivilegedRunner

logger = logging.getLogger(__name__)

_RTCWAKE_TIMEOUT = 20


class RtcAlarmError(Exception):
    """Alarm kurulamadı / doğrulanamadı — `key` i18n anahtarı."""

    def __init__(self, key: str, params: dict | None = None) -> None:
        self.key = key
        self.params = dict(params or {})
        super().__init__(f"{key} {self.params}")


class RtcWakeAlarm:
    """Tek bir RTC cihazının uyandırma alarmını yönetir."""

    def __init__(
        self,
        runner: PrivilegedRunner,
        *,
        device: str = "rtc0",
        sysfs_root: Path = Path("/sys/class/rtc"),
        now: Callable[[], float] = time.time,
        tolerance_seconds: int = 120,
    ) -> None:
        self._runner = runner
        self._device = device
        self._wakealarm = sysfs_root / device / "wakealarm"
        self._now = now
        self._tolerance = tolerance_seconds

    @property
    def wakealarm_path(self) -> Path:
        return self._wakealarm

    def read(self) -> int | None:
        """Kurulu alarmın epoch zamanı; alarm yoksa / okunamazsa None."""
        try:
            raw = self._wakealarm.read_text(encoding="ascii").strip()
        except OSError:
            return None
        return int(raw) if raw.isdigit() else None

    async def arm(self, seconds: int) -> int:
        """Alarmı `seconds` sonrasına kurar ve doğrular; alarm epoch'unu döndürür."""
        expected = int(self._now()) + seconds
        rc, out = await self._runner.run(
            ["rtcwake", "-d", self._device, "-m", "no", "-s", str(seconds)],
            _RTCWAKE_TIMEOUT,
        )
        if rc != 0:
            raise RtcAlarmError(
                "sleep.reason_rtcwake_failed",
                {"rc": rc, "output": (out or "").strip()[-200:] or "-"},
            )

        alarm = self.read()
        if alarm is None:
            raise RtcAlarmError("sleep.reason_alarm_missing", {"path": str(self._wakealarm)})
        if abs(alarm - expected) > self._tolerance or alarm <= int(self._now()):
            raise RtcAlarmError(
                "sleep.reason_alarm_mismatch",
                {"expected": expected, "actual": alarm},
            )
        logger.info("system_sleep: RTC alarmı kuruldu ve doğrulandı alarm=%d", alarm)
        return alarm

    async def disarm(self) -> bool:
        """Bekleyen alarmı siler (best-effort) — başarılıysa True."""
        try:
            rc, out = await self._runner.run(
                ["rtcwake", "-d", self._device, "-m", "disable"], _RTCWAKE_TIMEOUT,
            )
        except Exception:  # noqa: BLE001 — temizlik asla akışı kırmamalı
            logger.exception("system_sleep: RTC alarmı temizlenemedi")
            return False
        if rc != 0:
            logger.warning("system_sleep: RTC alarmı temizlenemedi rc=%s out=%s", rc, (out or "")[-200:])
            return False
        return True

    async def disarm_if_pending(self) -> None:
        """Gelecekte bekleyen alarm kaldıysa (erken uyanma) temizler."""
        alarm = self.read()
        if alarm is not None and alarm > int(self._now()):
            await self.disarm()


__all__ = ["RtcWakeAlarm", "RtcAlarmError"]
