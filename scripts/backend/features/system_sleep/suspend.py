"""RAM'e askıya alma — yalnız `systemctl suspend` (SLEEP-1, SRP).

Kapatma / yeniden başlatma / hibernate bu sınıfın sözleşmesinde yoktur; argv
sabittir ve `AllowlistedPrivilegedRunner` ayrıca yalnız bu şekli geçirir.
`systemctl suspend` logind'e işi kuyruğa verip hemen döner; asıl uyku birkaç
yüz ms sonra başlar ve süreç o sırada donar.
"""
from __future__ import annotations

import logging

from .privileged import PrivilegedRunner

logger = logging.getLogger(__name__)

_SUSPEND_ARGV = ("systemctl", "suspend")
_SUSPEND_TIMEOUT = 30


class SuspendError(Exception):
    """Askıya alma komutu başarısız — `key` i18n anahtarı."""

    def __init__(self, key: str, params: dict | None = None) -> None:
        self.key = key
        self.params = dict(params or {})
        super().__init__(f"{key} {self.params}")


class SystemSuspender:
    """Makineyi RAM'e askıya alır (S3)."""

    def __init__(self, runner: PrivilegedRunner) -> None:
        self._runner = runner

    async def suspend(self) -> None:
        rc, out = await self._runner.run(list(_SUSPEND_ARGV), _SUSPEND_TIMEOUT)
        if rc != 0:
            raise SuspendError(
                "sleep.reason_suspend_failed",
                {"rc": rc, "output": (out or "").strip()[-200:] or "-"},
            )
        logger.info("system_sleep: systemctl suspend kabul edildi")


__all__ = ["SystemSuspender", "SuspendError"]
