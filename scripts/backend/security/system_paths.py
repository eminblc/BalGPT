"""Sistem-kritik dizin denylist'i — yazma/kök yollarının ortak kuralı (SRP: yalnızca yol sınıflama).

Çağıranlar yolu `Path.resolve()` ile çözüp buraya verir (`..` ve symlink kaçışını kapatmak için).
Bu yüzden liste de iki biçimde tutulur: yazıldığı hâl ve çözülmüş hâl. Yalnız yazıldığı hâlle
karşılaştırmak, kendisi symlink olan sistem dizinlerinde kuralı sessizce devre dışı bırakır:
macOS'ta `/etc` → `/private/etc`, `/var` → `/private/var`.
"""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

SYSTEM_CRITICAL_DIRS: tuple[str, ...] = (
    "/etc", "/usr", "/bin", "/sbin", "/boot", "/sys", "/proc",
    "/dev", "/lib", "/lib64", "/var/lib", "/root",
)


def expand_with_resolved(dirs: Iterable[str]) -> frozenset[Path]:
    """Her dizini hem yazıldığı hâliyle hem symlink'leri çözülmüş hâliyle döndürür."""
    return frozenset(p for raw in dirs for p in (Path(raw), Path(raw).resolve()))


_SYSTEM_CRITICAL_ROOTS = expand_with_resolved(SYSTEM_CRITICAL_DIRS)


def is_system_critical(
    resolved: Path, roots: frozenset[Path] = _SYSTEM_CRITICAL_ROOTS,
) -> bool:
    """`resolved` (çözülmüş yol) denylist'teki bir dizin ya da onun altındaysa True."""
    return resolved in roots or not roots.isdisjoint(resolved.parents)
