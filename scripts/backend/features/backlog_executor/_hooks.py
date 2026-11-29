"""EXEC-WT-1 — Projenin opsiyonel `.executor/worktree-hook` kancası.

Sözleşme (proje ↔ runner): `worktree-hook <faz> <yol> <slot> [<ITEM_ID>]`,
ortam `EXECUTOR_RUN_ID`, `EXECUTOR_PROJECT_ROOT` (ana checkout),
`EXECUTOR_SLOT`, `EXECUTOR_PARALLEL`. Kanca dosyası yoksa her faz atlanır
(`HookResult.ran=False`, başarılı sayılır). Hangi fazın hatasının ne anlama
geldiği (koşuyu durdurur mu, maddeyi atlatır mı) çağıranın kararıdır — bu
sınıf yalnızca çalıştırır, süreyi sınırlar ve çıktıyı toplar (SRP).

Zaman aşımında tüm süreç grubu öldürülür: kanca `pnpm install` gibi kendi
çocuklarını doğurur; yalnız doğrudan çocuğu öldürmek onları öksüz bırakırdı.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ._subprocess_env import scrubbed_env

logger = logging.getLogger(__name__)

HOOK_RELPATH = Path(".executor") / "worktree-hook"

_OUTPUT_TAIL = 4000
_KILL_GRACE_SECONDS = 5.0


class HookPhase(str, Enum):
    SETUP = "setup"
    REFRESH = "refresh"
    POST_MERGE = "post-merge"
    TEARDOWN = "teardown"


# Sözleşmedeki zaman aşımları (saniye).
DEFAULT_HOOK_TIMEOUTS: dict[HookPhase, float] = {
    HookPhase.SETUP: 20 * 60,
    HookPhase.REFRESH: 10 * 60,
    HookPhase.POST_MERGE: 5 * 60,
    HookPhase.TEARDOWN: 5 * 60,
}


class HookState(str, Enum):
    MISSING = "missing"
    READY = "ready"
    NOT_EXECUTABLE = "not_executable"


@dataclass(frozen=True)
class HookResult:
    ran: bool
    returncode: int
    output: str

    @property
    def ok(self) -> bool:
        return not self.ran or self.returncode == 0

    def describe(self, limit: int = 500) -> str:
        return f"rc={self.returncode}: {self.output.strip()[-limit:]}"


class WorktreeHook:
    """Ana checkout'taki kancayı faz başına çalıştırır."""

    def __init__(
        self,
        main_root: Path,
        run_id: str,
        parallel: int,
        timeouts: dict[HookPhase, float] | None = None,
    ) -> None:
        self._main_root = main_root
        self._run_id = run_id
        self._parallel = parallel
        self._timeouts = {**DEFAULT_HOOK_TIMEOUTS, **(timeouts or {})}

    @property
    def path(self) -> Path:
        return self._main_root / HOOK_RELPATH

    def state(self) -> HookState:
        if not self.path.is_file():
            return HookState.MISSING
        if not os.access(self.path, os.X_OK):
            return HookState.NOT_EXECUTABLE
        return HookState.READY

    async def run(
        self, phase: HookPhase, cwd: Path, slot: int, item_id: str | None = None,
    ) -> HookResult:
        if self.state() is not HookState.READY:
            return HookResult(ran=False, returncode=0, output="")
        args = [str(self.path), phase.value, str(cwd), str(slot)]
        if item_id:
            args.append(item_id)
        env = scrubbed_env({
            "EXECUTOR_RUN_ID": self._run_id,
            "EXECUTOR_PROJECT_ROOT": str(self._main_root),
            "EXECUTOR_SLOT": str(slot),
            "EXECUTOR_PARALLEL": str(self._parallel),
        }, cwd=cwd)
        timeout = self._timeouts[phase]
        logger.info("worktree-hook %s (slot=%d, item=%s) başladı — %s", phase.value, slot, item_id or "-", cwd)
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=str(cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            logger.error("worktree-hook %s başlatılamadı: %s", phase.value, exc)
            return HookResult(ran=True, returncode=-1, output=str(exc))
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            await self._kill_group(proc)
            logger.error("worktree-hook %s zaman aşımı (%.0fs, slot=%d)", phase.value, timeout, slot)
            return HookResult(ran=True, returncode=-1, output=f"timeout after {timeout:.0f}s")
        output = (out or b"").decode(errors="replace")[-_OUTPUT_TAIL:]
        rc = proc.returncode if proc.returncode is not None else -1
        if rc != 0:
            logger.warning(
                "worktree-hook %s rc=%d (slot=%d, item=%s): %s",
                phase.value, rc, slot, item_id or "-", output.strip()[-800:],
            )
        return HookResult(ran=True, returncode=rc, output=output)

    @staticmethod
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
