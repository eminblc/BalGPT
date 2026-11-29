"""EXEC-WT-1 — Projenin opsiyonel `.executor/worktree-hook` kancası.

Sözleşme (proje ↔ runner): `worktree-hook <faz> <yol> <slot> [<ITEM_ID>]`,
ortam `EXECUTOR_RUN_ID`, `EXECUTOR_PROJECT_ROOT` (ana checkout),
`EXECUTOR_SLOT`, `EXECUTOR_PARALLEL`. Kanca dosyası yoksa her faz atlanır
(`HookResult.ran=False`, başarılı sayılır). Hangi fazın hatasının ne anlama
geldiği (koşuyu durdurur mu, maddeyi atlatır mı) çağıranın kararıdır — bu
sınıf yalnızca çalıştırır, süreyi sınırlar ve çıktıyı toplar (SRP).

Zaman aşımında tüm süreç grubu öldürülür (`_bounded_process.py`): kanca `pnpm install`
gibi kendi çocuklarını doğurur; yalnız doğrudan çocuğu öldürmek onları öksüz bırakırdı.

EXEC-MERGE-GENERATED-CONFLICT-1: `post-merge` hatası artık bir kapıdır — çağıran
(`MergeLanding`) birleştirmeyi geri alır, dal korunur, madde birleşmemiş sayılır.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ._bounded_process import run_bounded
from ._subprocess_env import scrubbed_env

logger = logging.getLogger(__name__)

HOOK_RELPATH = Path(".executor") / "worktree-hook"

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
        res = await run_bounded(args, cwd=cwd, env=env, timeout=timeout)
        if res.timed_out:
            logger.error("worktree-hook %s zaman aşımı (%.0fs, slot=%d)", phase.value, timeout, slot)
        elif res.returncode != 0:
            logger.warning(
                "worktree-hook %s rc=%d (slot=%d, item=%s): %s",
                phase.value, res.returncode, slot, item_id or "-", res.output.strip()[-800:],
            )
        return HookResult(ran=True, returncode=res.returncode, output=res.output)
