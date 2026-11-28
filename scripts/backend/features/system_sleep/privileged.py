"""Ayrıcalıklı komut çalıştırma — uyku akışının root kapısı (SLEEP-1).

Yeni bir yetki yolu AÇILMAZ: gerçek çalıştırıcı, `/internal/desktop`'un
`sudo_exec` aksiyonunun kullandığı `features.desktop.desktop_system.sudo_exec`
fonksiyonudur (`sudo -S`, parola `SYSTEM_PSSWRD`'den stdin ile). Ek sudoers
kuralı gerekmez.

`AllowlistedPrivilegedRunner` bu çalıştırıcının önüne konan savunma katmanıdır:
uyku akışı yalnızca aşağıdaki argv şekillerini çalıştırabilir. Kapatma /
yeniden başlatma (`systemctl poweroff|reboot`, `rtcwake -m off|disk`, …) bu
listede yoktur ve kod hatası olsa bile çalıştırılamaz — `PrivilegedCommandRejected`
fırlar.
"""
from __future__ import annotations

import logging
import re
from typing import Protocol, Sequence, runtime_checkable

logger = logging.getLogger(__name__)

_RTC_DEVICE_RE = re.compile(r"^rtc\d{1,2}$")
_SECONDS_RE = re.compile(r"^\d{1,6}$")


@runtime_checkable
class PrivilegedRunner(Protocol):
    """Root yetkisiyle tek bir argv çalıştırır → (returncode, birleşik çıktı)."""

    async def run(self, argv: Sequence[str], timeout: int) -> tuple[int, str]:
        ...


class PrivilegedCommandRejected(RuntimeError):
    """İzin listesi dışında bir argv çalıştırılmak istendi (programlama hatası)."""


class SudoExecRunner:
    """Mevcut desktop `sudo_exec` yolunu `PrivilegedRunner` arayüzüne uyarlar.

    Sink'e uyku akışının kendi argv politikası verilir (SEC-SKILL-P16A-012):
    masaüstü `SUDO_CMD_WHITELIST`'i `/sleep`'i bozmaz, uyku da o listeyi genişletmez.
    """

    async def run(self, argv: Sequence[str], timeout: int) -> tuple[int, str]:
        from ..desktop.desktop_system import sudo_exec

        return await sudo_exec(list(argv), timeout=timeout, policy=SleepArgvPolicy())


class SleepArgvPolicy:
    """`SudoArgvPolicy` — yalnız `is_allowed_sleep_argv` şekilleri."""

    def allows(self, argv: Sequence[str]) -> bool:
        return is_allowed_sleep_argv(argv)


def is_allowed_sleep_argv(argv: Sequence[str]) -> bool:
    """Uyku akışının çalıştırabileceği argv şekilleri — başka hiçbir şey."""
    a = list(argv)
    if a == ["systemctl", "suspend"]:
        return True
    if len(a) >= 5 and a[0] == "rtcwake" and a[1] == "-d" and _RTC_DEVICE_RE.match(a[2]) and a[3] == "-m":
        mode_args = a[4:]
        if mode_args == ["disable"]:
            return True
        if len(mode_args) == 3 and mode_args[0] == "no" and mode_args[1] == "-s" and _SECONDS_RE.match(mode_args[2]):
            return True
    return False


class AllowlistedPrivilegedRunner:
    """Yalnız `is_allowed_sleep_argv` şekillerini iç çalıştırıcıya geçirir."""

    def __init__(self, inner: PrivilegedRunner) -> None:
        self._inner = inner

    async def run(self, argv: Sequence[str], timeout: int) -> tuple[int, str]:
        if not is_allowed_sleep_argv(argv):
            logger.error("system_sleep: izin listesi dışı ayrıcalıklı komut reddedildi argv=%s", list(argv)[:4])
            raise PrivilegedCommandRejected(" ".join(argv))
        return await self._inner.run(argv, timeout)


__all__ = [
    "PrivilegedRunner",
    "PrivilegedCommandRejected",
    "SudoExecRunner",
    "SleepArgvPolicy",
    "AllowlistedPrivilegedRunner",
    "is_allowed_sleep_argv",
]
