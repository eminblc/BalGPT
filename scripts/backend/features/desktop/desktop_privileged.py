"""sudo sink politikası — hangi argv root ile çalışabilir (SEC-SKILL-P16A-011/012).

Eskiden `SUDO_CMD_WHITELIST` yalnız `/internal/desktop` `sudo_exec` işleyicisinde
ve yalnız `argv[0]` üzerinde kontrol ediliyordu; `run` eylemi (.deb/.rpm →
`dpkg -i` / `rpm -i`) aynı `sudo -S` + saklı parola yoluna listeye bakmadan
iniyordu. Karar artık tek yerde, sink'te (`desktop_system.sudo_exec`) verilir:
her çağıran bir `SudoArgvPolicy` taşır; vermezse yapılandırılmış izin listesi
uygulanır. Uyku akışı (SLEEP-1) kendi dar argv politikasını enjekte eder.

Liste girdisi boşlukla ayrılmış bir argv önekidir:
    `apt`                      → `apt …` ile başlayan her argv
    `systemctl restart nginx`  → yalnız bu üç belirteçle başlayan argv
Eşleşme belirteç belirteç ve birebirdir; `/usr/bin/apt`, `apt` girdisine uymaz.
Boş liste = kısıtlama yok (geriye dönük uyumluluk, SEC-SCAN2-R15).
"""
from __future__ import annotations

import logging
from typing import Iterable, Protocol, Sequence, runtime_checkable

logger = logging.getLogger(__name__)


@runtime_checkable
class SudoArgvPolicy(Protocol):
    """Bir argv'nin sudo ile çalıştırılmasına izin verilip verilmediğine karar verir."""

    def allows(self, argv: Sequence[str]) -> bool:
        ...


class SudoCommandNotAllowed(PermissionError):
    """Sink politikası argv'yi reddetti — hiçbir süreç başlatılmadı."""

    def __init__(self, argv: Sequence[str], allowed: Sequence[str] = ()) -> None:
        self.argv: tuple[str, ...] = tuple(argv)
        self.allowed: tuple[str, ...] = tuple(allowed)
        super().__init__(" ".join(self.argv))


def is_well_formed_argv(argv: Sequence[str]) -> bool:
    """Boş olmayan, her öğesi boş olmayan ve NUL/satır sonu içermeyen str listesi."""
    if isinstance(argv, (str, bytes)) or not argv:
        return False
    return all(
        isinstance(tok, str) and tok and not any(c in tok for c in ("\x00", "\n", "\r"))
        for tok in argv
    )


class CommandWhitelistPolicy:
    """`SUDO_CMD_WHITELIST` girdilerini argv önekleri olarak uygular."""

    def __init__(self, entries: Iterable[str]) -> None:
        self._entries: tuple[str, ...] = tuple(e.strip() for e in entries if e and e.strip())
        self._prefixes: tuple[tuple[str, ...], ...] = tuple(tuple(e.split()) for e in self._entries)

    @property
    def entries(self) -> tuple[str, ...]:
        return self._entries

    @property
    def unrestricted(self) -> bool:
        return not self._prefixes

    def allows(self, argv: Sequence[str]) -> bool:
        if not is_well_formed_argv(argv):
            return False
        if self.unrestricted:
            return True
        tokens = tuple(argv)
        return any(tokens[: len(prefix)] == prefix for prefix in self._prefixes)


def configured_sudo_policy() -> CommandWhitelistPolicy:
    """Ayarlardaki `sudo_cmd_whitelist` ile kurulmuş politika (her çağrıda güncel)."""
    from ...config import settings

    return CommandWhitelistPolicy(settings.sudo_cmd_whitelist)


def ensure_sudo_allowed(argv: Sequence[str], policy: SudoArgvPolicy | None = None) -> None:
    """Politika argv'ye izin vermiyorsa `SudoCommandNotAllowed` fırlatır."""
    effective = policy if policy is not None else configured_sudo_policy()
    if effective.allows(argv):
        return
    allowed = effective.entries if isinstance(effective, CommandWhitelistPolicy) else ()
    logger.warning(
        "sudo sink: politika dışı argv reddedildi argv=%s policy=%s",
        list(argv)[:4], type(effective).__name__,
    )
    raise SudoCommandNotAllowed(argv, allowed)


__all__ = [
    "CommandWhitelistPolicy",
    "SudoArgvPolicy",
    "SudoCommandNotAllowed",
    "configured_sudo_policy",
    "ensure_sudo_allowed",
    "is_well_formed_argv",
]
