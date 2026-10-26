"""Paralel sınırının kaynak okuyucusu (EXEC-PARALLEL-HW-1) — adaptör.

Donanımı (Linux `/proc/meminfo` MemTotal, `os.cpu_count()`) ve `.env`'deki elle
sabitlemeyi (`BACKLOG_PARALLEL_MAX` / `_CONFIRM_ABOVE` / `_RECOMMENDED`) okur, hesabı
saf `ParallelLimits`'e bırakır. Okunamayan kaynak güvenli varsayılana düşer
(`FALLBACK_RAM_GB` / `FALLBACK_CPU_THREADS` — 2026-10-08 sunucusu).
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .parallel_policy import FALLBACK_CPU_THREADS, FALLBACK_RAM_GB, ParallelLimits

logger = logging.getLogger(__name__)

_MEMINFO = Path("/proc/meminfo")
_KIB_PER_GIB = 1024 * 1024


@dataclass(frozen=True)
class HostResources:
    ram_gb: float
    cpu_threads: int


def read_total_ram_gb(meminfo: Path = _MEMINFO) -> float | None:
    """MemTotal (GiB); dosya yok / okunamaz / satır yoksa None."""
    try:
        for line in meminfo.read_text(encoding="ascii", errors="ignore").splitlines():
            if line.startswith("MemTotal:"):
                kib = int(line.split()[1])
                return kib / _KIB_PER_GIB if kib > 0 else None
    except (OSError, ValueError, IndexError):
        return None
    return None


def read_host_resources(
    meminfo: Path = _MEMINFO,
    cpu_count: Callable[[], int | None] = os.cpu_count,
) -> HostResources:
    """Kaynak başına güvenli varsayılanla donanım okuması."""
    ram = read_total_ram_gb(meminfo)
    threads = cpu_count()
    return HostResources(
        ram_gb=ram if ram is not None else FALLBACK_RAM_GB,
        cpu_threads=threads if threads and threads > 0 else FALLBACK_CPU_THREADS,
    )


def load_parallel_limits(
    resources: HostResources | None = None,
    settings=None,
) -> ParallelLimits:
    """Donanım hesabı + `.env` sabitlemesi → etkin sınır."""
    if resources is None:
        resources = read_host_resources()
    if settings is None:
        from ...config import get_settings

        settings = get_settings()
    limits = ParallelLimits.from_resources(resources.ram_gb, resources.cpu_threads).with_overrides(
        max=int(getattr(settings, "backlog_parallel_max", 0) or 0),
        confirm_above=int(getattr(settings, "backlog_parallel_confirm_above", 0) or 0),
        recommended=int(getattr(settings, "backlog_parallel_recommended", 0) or 0),
    )
    logger.info("Backlog paralel sınırı: %s", limits.describe())
    return limits
