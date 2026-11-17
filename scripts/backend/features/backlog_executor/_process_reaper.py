"""EXEC-WORKTREE-PROC-REAP-001 — worktree kapanışında ağaçta kalan süreçleri öldür.

Olay: silinmiş bir executor worktree'sinden kalan bir geliştirme sunucusu günlerce bütün arayüzlerde
dinledi. Madde ajanı süreci kendi oturumunda (`nohup … &`, ayrı süreç grubu) başlatmıştı: Bridge'in
süreç grubu öldürmesi ona ulaşmadı, koşu worktree'yi sildi ama süreci bıraktı.

Kural: madde bitince slot bırakılırken, birleştirme ağacı temizlenirken ve koşu sökülürken o ağaçta
cwd'si ya da açık dosyası olan her süreç önce SIGTERM alır; süre (`grace_seconds`) dolunca hâlâ
ağaçtaysa SIGKILL. Öldürülenler günlüğe yazılır. Bu süreç ve ebeveyni hiçbir zaman hedef olmaz.

Süreç bulma platforma göre stratejidir (`ProcessFinder`): Linux'ta `/proc/<pid>/{cwd,fd}`
(silinmiş dizindeki `… (deleted)` yolları da tanınır), başka yerde `lsof -F`. İkisi de yoksa
bulucu boş döner (uyarıyla) — kapanış hiçbir durumda bu yüzden düşmez.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)

_DELETED_SUFFIX = " (deleted)"
DEFAULT_GRACE_SECONDS = 5.0
_POLL_SECONDS = 0.2
_LSOF_TIMEOUT = 60.0


@dataclass(frozen=True)
class ProcessHit:
    name: str
    path: str   # ağaçta tutulan ilk yol (cwd ya da açık dosya)


def _within(path: str, root: str) -> bool:
    path = path.removesuffix(_DELETED_SUFFIX)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


class ProcessFinder(Protocol):
    def find(self, root: Path, pids: Collection[int] | None = None) -> dict[int, ProcessHit]:
        """`root` altında cwd'si / açık dosyası olan süreçler (`pids` verilirse yalnız onlar)."""
        ...


class ProcfsProcessFinder:
    """Linux `/proc` taraması — okunamayan (başka kullanıcının) süreç atlanır."""

    def __init__(self, proc_root: Path = Path("/proc")) -> None:
        self._proc = proc_root

    def find(self, root: Path, pids: Collection[int] | None = None) -> dict[int, ProcessHit]:
        root_s = str(root)
        hits: dict[int, ProcessHit] = {}
        for pid in (pids if pids is not None else self._all_pids()):
            path = self._held_path(self._proc / str(pid), root_s)
            if path is not None:
                hits[pid] = ProcessHit(self._name(pid), path)
        return hits

    def _all_pids(self) -> list[int]:
        try:
            return [int(entry.name) for entry in self._proc.iterdir() if entry.name.isdigit()]
        except OSError:
            return []

    @staticmethod
    def _held_path(proc_dir: Path, root: str) -> str | None:
        links = [proc_dir / "cwd"]
        try:
            links.extend((proc_dir / "fd").iterdir())
        except OSError:
            pass
        for link in links:
            try:
                target = os.readlink(link)
            except OSError:
                continue
            if _within(target, root):
                return target
        return None

    def _name(self, pid: int) -> str:
        try:
            return (self._proc / str(pid) / "comm").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return "?"


class LsofProcessFinder:
    """`lsof -F pcn` çıktısı (Linux dışı) — süreç başına `p<pid>`, `c<ad>`, `n<yol>` satırları."""

    def __init__(self, binary: str = "lsof", timeout: float = _LSOF_TIMEOUT) -> None:
        self._binary = binary
        self._timeout = timeout

    def find(self, root: Path, pids: Collection[int] | None = None) -> dict[int, ProcessHit]:
        if pids is not None and not pids:
            return {}
        args = [self._binary, "-n", "-P", "-w", "-F", "pcn"]
        if pids is not None:
            args += ["-p", ",".join(str(pid) for pid in sorted(pids))]
        try:
            # lsof bulunamayan pid için rc=1 döner; çıktı yine geçerlidir.
            out = subprocess.run(args, capture_output=True, text=True, timeout=self._timeout, check=False).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("EXEC-WORKTREE-PROC-REAP: lsof çalışmadı: %s", exc)
            return {}
        return self._parse(out, str(root))

    @staticmethod
    def _parse(out: str, root: str) -> dict[int, ProcessHit]:
        hits: dict[int, ProcessHit] = {}
        pid, name = None, "?"
        for line in out.splitlines():
            tag, value = line[:1], line[1:]
            if tag == "p":
                pid, name = (int(value) if value.isdigit() else None), "?"
            elif tag == "c":
                name = value
            elif tag == "n" and pid is not None and pid not in hits and _within(value, root):
                hits[pid] = ProcessHit(name, value)
        return hits


class NullProcessFinder:
    def find(self, root: Path, pids: Collection[int] | None = None) -> dict[int, ProcessHit]:
        return {}


@dataclass(frozen=True)
class ReapReport:
    root: Path
    terminated: dict[int, ProcessHit] = field(default_factory=dict)
    killed: dict[int, ProcessHit] = field(default_factory=dict)

    @property
    def count(self) -> int:
        return len(self.terminated)


class ProcessReaperPort(Protocol):
    async def reap(self, root: Path, *, exclude: tuple[Path, ...] = ()) -> ReapReport: ...


class _NoReap:
    """Süreç öldürmeyen yer tutucu (havuzun varsayılanı; üretim bağlantısı gerçek biçeri verir)."""

    async def reap(self, root: Path, *, exclude: tuple[Path, ...] = ()) -> ReapReport:
        return ReapReport(root)


NO_REAP: ProcessReaperPort = _NoReap()


class ProcessReaper:
    """`root` altındaki süreçlere SIGTERM → bekle → SIGKILL. Hiçbir hatayı yukarı taşımaz."""

    def __init__(
        self,
        finder: ProcessFinder,
        *,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        poll_seconds: float = _POLL_SECONDS,
        signaller: Callable[[int, int], None] = os.kill,
    ) -> None:
        self._finder = finder
        self._grace = grace_seconds
        self._poll = poll_seconds
        self._signal = signaller

    async def reap(self, root: Path, *, exclude: tuple[Path, ...] = ()) -> ReapReport:
        try:
            return await self._reap(Path(os.path.realpath(root)), tuple(Path(os.path.realpath(p)) for p in exclude))
        except Exception:  # noqa: BLE001 — söküm süreç öldürme yüzünden düşmesin
            logger.exception("EXEC-WORKTREE-PROC-REAP: %s süreçleri öldürülemedi", root)
            return ReapReport(root)

    async def _reap(self, root: Path, exclude: tuple[Path, ...]) -> ReapReport:
        protected = {os.getpid(), os.getppid()}
        found = await asyncio.to_thread(self._finder.find, root)
        targets = {
            pid: hit for pid, hit in found.items()
            if pid not in protected and not any(_within(hit.path, str(ex)) for ex in exclude)
        }
        if not targets:
            return ReapReport(root)
        for pid in targets:
            self._send(pid, signal.SIGTERM)
        alive = await self._wait_gone(root, set(targets))
        for pid in alive:
            self._send(pid, signal.SIGKILL)
        report = ReapReport(root, terminated=targets, killed={pid: targets[pid] for pid in alive})
        for pid, hit in targets.items():
            logger.warning(
                "EXEC-WORKTREE-PROC-REAP: %s — pid %d (%s) %s, ağaçta tutuyordu: %s",
                root, pid, hit.name, "SIGKILL" if pid in alive else "SIGTERM", hit.path,
            )
        return report

    async def _wait_gone(self, root: Path, pids: set[int]) -> set[int]:
        deadline = time.monotonic() + self._grace
        alive = pids
        while True:
            alive = set(await asyncio.to_thread(self._finder.find, root, alive))
            if not alive or time.monotonic() >= deadline:
                return alive
            await asyncio.sleep(self._poll)

    def _send(self, pid: int, sig: int) -> None:
        try:
            self._signal(pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            logger.warning("EXEC-WORKTREE-PROC-REAP: pid %d'ye sinyal gönderilemedi: %s", pid, exc)


def default_process_finder() -> ProcessFinder:
    if Path("/proc/self/cwd").exists():
        return ProcfsProcessFinder()
    binary = shutil.which("lsof")
    if binary:
        return LsofProcessFinder(binary)
    logger.warning("EXEC-WORKTREE-PROC-REAP: ne /proc ne lsof var — worktree süreçleri öldürülemeyecek")
    return NullProcessFinder()


def default_process_reaper(grace_seconds: float = DEFAULT_GRACE_SECONDS) -> ProcessReaper:
    return ProcessReaper(default_process_finder(), grace_seconds=grace_seconds)
