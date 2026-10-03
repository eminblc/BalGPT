"""Uyku desteği ön kontrolü — TOTP harcanmadan önce "bu makine uyuyabilir mi?" (SLEEP-1).

Kontroller ucuzdur (dosya varlığı/okuma, bayrak) ve yan etkisizdir; hem
komutun ön doğrulamasında hem de asıl çalıştırmada çağrılır.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


@dataclass(frozen=True)
class SleepProblem:
    """Desteklenmeme nedeni — `key` i18n anahtarı."""

    key: str
    params: dict = field(default_factory=dict)


class SleepSupportChecker:
    def __init__(
        self,
        *,
        wakealarm_path: Path,
        privilege_available: Callable[[], bool],
        platform: str = sys.platform,
        power_state_path: Path = Path("/sys/power/state"),
        in_container: Callable[[], bool] = lambda: Path("/.dockerenv").exists(),
    ) -> None:
        self._wakealarm = wakealarm_path
        self._privilege_available = privilege_available
        self._platform = platform
        self._power_state = power_state_path
        self._in_container = in_container

    def problem(self) -> SleepProblem | None:
        """Sorun yoksa None; varsa ilk bulunan neden."""
        if not self._platform.startswith("linux"):
            return SleepProblem("sleep.reason_not_linux", {"platform": self._platform})
        if self._in_container():
            return SleepProblem("sleep.reason_container")
        try:
            states = self._power_state.read_text(encoding="ascii").split()
        except OSError:
            states = []
        if "mem" not in states:
            return SleepProblem("sleep.reason_no_mem_sleep")
        if not self._wakealarm.exists():
            return SleepProblem("sleep.reason_no_rtc", {"path": str(self._wakealarm)})
        if not self._privilege_available():
            return SleepProblem("sleep.reason_no_privilege")
        return None


__all__ = ["SleepSupportChecker", "SleepProblem"]
