"""Süre sınırlı, shell'siz alt süreç — proje kancası (`_hooks.py`) ve üretilmiş dosya komutları
(`_generated_files.py`, EXEC-MERGE-GENERATED-CONFLICT-1) ortak kullanır.

Zaman aşımında tüm süreç grubu öldürülür: komut `pnpm install` / `pnpm gen` gibi kendi çocuklarını
doğurur; yalnız doğrudan çocuğu öldürmek onları öksüz bırakırdı.
"""
from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

_OUTPUT_TAIL = 4000
_KILL_GRACE_SECONDS = 5.0


@dataclass(frozen=True)
class ProcessResult:
    returncode: int        # -1 → başlatılamadı ya da zaman aşımı
    output: str            # stdout + stderr kuyruğu
    timed_out: bool = False


async def run_bounded(
    argv: Sequence[str], *, cwd: Path, env: dict[str, str], timeout: float,
) -> ProcessResult:
    """`argv`'yi kendi süreç grubunda çalıştır; hiçbir durumda istisna fırlatmaz."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        return ProcessResult(-1, str(exc))
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await _kill_group(proc)
        return ProcessResult(-1, f"timeout after {timeout:.0f}s", timed_out=True)
    rc = proc.returncode if proc.returncode is not None else -1
    return ProcessResult(rc, (out or b"").decode(errors="replace")[-_OUTPUT_TAIL:])


async def _kill_group(proc: asyncio.subprocess.Process) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=_KILL_GRACE_SECONDS)
            return
        except asyncio.TimeoutError:
            continue
