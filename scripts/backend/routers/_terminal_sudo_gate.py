"""/internal/terminal için sudo kapısı — komut başına owner TOTP (SEC-SKILL-P16A-003).

`/internal/terminal` loopback dışında kimlik istemez; eskiden "sudo" geçen her
komuta saklı `SYSTEM_PSSWRD`'yi stdin'den veriyordu. Loopback'e ulaşan her
çağıran (rcc chat jetonuyla ya da BACKLOG/tarama içeriğiyle yönlenen bir Bridge
oturumu) böylece sahibin TOTP'li yollarını (messenger /terminal, desktop
sudo_exec) atlayıp root alıyordu.

Kural: sudo içeren komut, istek gövdesindeki `code` alanı geçerli bir owner
TOTP'si değilse çalıştırılmaz (`requires_totp`). Onay **tek kullanımlıktır**:
pencere açmaz (desktop kapısının 900 sn penceresi yok — SEC-SKILL-P16A-011),
TOTP tekrar koruması (AUDIT-009) aynı kodun ikinci kez geçmesini engeller;
yani bir kod = bir sudo komutu. Brute-force kilidi kendi `totp_lockouts`
anahtarındadır; terminalde tetiklenen kilit masaüstünü kilitlemez.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Optional, Protocol

from ._desktop_totp_gate import DesktopTotpGate

logger = logging.getLogger(__name__)

_LOCKOUT_SENDER = "internal_terminal_sudo"


class TotpCodeVerifier(Protocol):
    """Tek bir TOTP kodunu doğrulayan, brute-force kilidini yöneten bağımlılık."""

    async def try_unlock(self, code: str) -> tuple[bool, Optional[int]]: ...


def _denial(stdout: str) -> dict:
    """`/internal/terminal` yanıt şekliyle uyumlu ret gövdesi."""
    return {
        "ok": False,
        "requires_totp": True,
        "stdout": stdout,
        "returncode": -1,
        "timed_out": False,
        "dangerous": True,
    }


class TerminalSudoGate:
    """sudo içeren `/internal/terminal` komutlarını komut başına TOTP'ye bağlar.

    SRP: yalnız "bu komut sudo mu, TOTP verildi mi?" kararını verir; komutu
    çalıştırmaz. DIP: sudo tespiti ve TOTP doğrulayıcı constructor'dan gelir.
    """

    def __init__(
        self,
        verifier: TotpCodeVerifier,
        mentions_sudo: Callable[[str], bool],
    ) -> None:
        self._verifier = verifier
        self._mentions_sudo = mentions_sudo

    def applies(self, cmd: str) -> bool:
        return self._mentions_sudo(cmd)

    async def enforce(self, code: Optional[str]) -> Optional[dict]:
        """None → bu komut için sudo onaylandı; dict → ret yanıtı."""
        if not code:
            return _denial(
                "🔒 sudo içeren komut owner TOTP gerektirir. Komutu sahibine göster, "
                "onaylarsa istek gövdesine \"code\": \"<6 haneli kod>\" ekleyip tekrar "
                "gönder. Kod yalnız bu tek komut için geçerlidir."
            )

        valid, lockout_remaining = await self._verifier.try_unlock(code)
        if valid:
            return None
        if lockout_remaining is not None:
            mins = max(1, lockout_remaining // 60)
            return _denial(f"❌ TOTP kilidi aktif — yaklaşık {mins} dk sonra tekrar dene.")
        return _denial("❌ Geçersiz ya da daha önce kullanılmış TOTP kodu.")


class _GateHolder:
    """Süreç geneli tek `TerminalSudoGate` — ilk kullanımda kurulur."""

    def __init__(self) -> None:
        self._gate: TerminalSudoGate | None = None

    def get(self) -> TerminalSudoGate:
        if self._gate is None:
            from ..features.terminal import mentions_sudo

            # ttl=0: başarılı doğrulama pencere açmaz — onay yalnız o çağrıya ait.
            verifier = DesktopTotpGate(ttl_seconds=0, lockout_sender=_LOCKOUT_SENDER)
            self._gate = TerminalSudoGate(verifier, mentions_sudo)
        return self._gate


_holder = _GateHolder()


def get_terminal_sudo_gate() -> TerminalSudoGate:
    """Process-wide `TerminalSudoGate` singleton'u."""
    return _holder.get()
