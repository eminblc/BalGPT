"""Uyanma tespiti — askıda geçen süreyi çekirdek saatlerinden okur (SLEEP-1).

Linux'ta `CLOCK_BOOTTIME` askıda geçen süreyi sayar, `CLOCK_MONOTONIC` saymaz;
farkları açılıştan beri toplam askı süresidir. Uyku öncesi bu farkın bir
fotoğrafı alınır (`mark`), sonra değer sıçrayana kadar beklenir. Sıçrama =
uyanıldı, sıçramanın boyu = gerçek uyku süresi (erken uyanma dahil doğru).

Neden systemd-sleep hook'u / journal okuma değil: süreç askıda donar ve
uyanınca kaldığı yerden devam eder — ölçüm aynı süreçte, kurulum gerektiren
hiçbir sistem dosyası olmadan yapılabilir.

Askıya alma hiç gerçekleşmezse süreç donmaz ve `MONOTONIC` ilerlemeye devam
eder; `grace_seconds` boyunca sıçrama görülmezse `None` döner.
"""
from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable, Protocol


class SuspendClock(Protocol):
    def suspended_seconds(self) -> float:
        """Açılıştan beri askıda geçen toplam süre (saniye)."""
        ...

    def monotonic(self) -> float:
        """Askıda DURAN monoton saat (saniye)."""
        ...


class LinuxSuspendClock:
    """`CLOCK_BOOTTIME - CLOCK_MONOTONIC` — yalnız Linux."""

    def suspended_seconds(self) -> float:
        return time.clock_gettime(time.CLOCK_BOOTTIME) - time.clock_gettime(time.CLOCK_MONOTONIC)

    def monotonic(self) -> float:
        return time.clock_gettime(time.CLOCK_MONOTONIC)


class WakeWatcher:
    """Askıdan dönüşü bekler ve uyku süresini ölçer."""

    def __init__(
        self,
        clock: SuspendClock,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        poll_seconds: float = 1.0,
        min_jump_seconds: float = 5.0,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._poll = poll_seconds
        self._min_jump = min_jump_seconds

    def mark(self) -> float:
        """Uyku öncesi referans değer."""
        return self._clock.suspended_seconds()

    async def wait_for_resume(self, baseline: float, grace_seconds: float) -> float | None:
        """Uyunan süreyi (sn) döndürür; askıya alma olmadıysa None."""
        started = self._clock.monotonic()
        while True:
            slept = self._clock.suspended_seconds() - baseline
            if slept >= self._min_jump:
                return slept
            if self._clock.monotonic() - started > grace_seconds:
                return None
            await self._sleep(self._poll)


__all__ = ["SuspendClock", "LinuxSuspendClock", "WakeWatcher"]
