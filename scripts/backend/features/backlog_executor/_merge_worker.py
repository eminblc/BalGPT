"""EXEC-MERGE-WORKER-1 — birleştirme kuyruğu işçilerden bağımsız, slot sayısına ek olarak arka planda sürer.

Tasarım notu: "birleştirme sırası da 8 paralele ek çalışsın, bir yandan da merge yapmaya devam etsin."
Eskiden çakışan dallar ancak bütün işçiler bitince, ana checkout'ta ve kilidi tutan tek oturumda
birleşiyordu: bir uzun madde sürerken onlara bağlı maddeler sonraki geçişe kalıyor, slotlar boş dönüyordu.

Bir dalın yolu (`BranchMergeAgent`):

  1. Kilit altında defter commit'lenir, temiz birleşme yeniden denenir (token harcamaz; dal, kirli
     checkout yüzünden hiç başlayamamış ya da taban dal değişmiş olabilir).
  2. Olmazsa kısa kilitle taban dalın ucundan geçici dal kesilir, ajan ayrı çalışma ağacında
     (`_merge_workspace.py`) kilitsiz çözer. Ajan sürerken temiz birleşmeler ve yeni maddeler durmaz.
  3. Çözüm dalı kısa kilit altında taban dala alınır: taban dal ilerlemediyse ileri sarma, ilerlediyse
     temiz birleştirme. Yeni uçla çakışırsa ajan taze uçtan yeniden çözer, en çok `MAX_MERGE_ATTEMPTS`
     kez; sonra dal korunur (çağıranın `⚠️` yolu).

EXEC-QUEUE-COMMIT-FAIL-1: sonuç üç yönlüdür (`MergeVerdict`). Ana klon kirliyse (`MergeStatus.DIRTY`) ya da koşu
bu yüzden durdurulduysa dal "birleştirilemedi" sayılmaz, ajan da çağrılmaz: `DEFERRED` — satır ⏸ kalır, dal
korunur. Başka altyapı iptallerinde (kota/Bridge) kuyruktaki dal eskisi gibi `FAILED` olur.

EXEC-MERGE-GENERATED-CONFLICT-1: yalnız üretilmiş dosyalarda çakışan dalı ajan çağrılmadan çözücü birleştirir;
dal geçici dala girdikten sonra (çözücü ya da ajan) üretilmiş dosyalar komutuyla yeniden üretilir
(`_generated_files.py`), komut düşerse dal birleşmemiş sayılır. Taban dala alınan her birleştirme `post-merge`
kapısından geçer (`MergeLanding.land`); kırmızıysa birleştirme geri alınır, sonuç `BROKEN` → `FAILED`, dal korunur.

Koşu başına tek ajan: `MergeWorker` kuyruğu sırayla işler. Bağımlılar `execute`'ta bağlanan `settle` geri
çağrısıyla haber alır (`_worktree_run.py`), bu yüzden her dal için geri çağrı mutlaka çalışır — yoksa
bağımlısını bekleyen işçi uyanmazdı.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ._failures import BridgeOutcome, RunAbort
from ._fault_wait import FaultGatePort
from ._generated_files import NO_GENERATED_FILES, GeneratedFilesPort
from ._merge import MergeAttempt, MergeCoordinator, MergeStatus, PendingMerge, build_merge_agent_prompt
from ._merge_workspace import MergeWorkspace
from ._post_merge_gate import PostMergeFailureHandler
from ._progress import ProgressStore
from ._queue import CheckoutCommitter, QueueApplier
from ._queue_commit_failure import QueueCommitFailureReporter
from ._token_record import TASK_TYPE_MERGE, outcome_label
from ._worktrees import WorktreeLayout
from .parser import BacklogParser

logger = logging.getLogger(__name__)

# Taban dal ajan sürerken çakışarak ilerlerse kaç kez çözdürülür; sonra dal korunur.
MAX_MERGE_ATTEMPTS = 3


class MergeVerdict(str, Enum):
    """Birleştirme çalışanının bir dal için kararı."""

    MERGED = "merged"
    FAILED = "failed"       # ajan da çözemedi / `post-merge` kırmızı → `⚠️ birleştirilemedi`
    DEFERRED = "deferred"   # dalın suçu değil (ana klon kirli / koşu durdu) → ⏸ kalır

    @classmethod
    def of(cls, attempt: MergeAttempt) -> "MergeVerdict | None":
        """Tek bir denemenin kesin kararı; None → ajan yoluna devam."""
        return _FINAL_VERDICTS.get(attempt.status)


# Kesin karar veren deneme durumları; listede olmayan (çakışma, hata) ajan yoluna gider.
_FINAL_VERDICTS: dict[MergeStatus, MergeVerdict] = {
    MergeStatus.MERGED: MergeVerdict.MERGED,
    MergeStatus.DIRTY: MergeVerdict.DEFERRED,
    # EXEC-MERGE-GENERATED-CONFLICT-1: birleşmiş ağaç kırık — yeniden çözdürmek aynı ağacı üretir.
    MergeStatus.BROKEN: MergeVerdict.FAILED,
}


@dataclass(frozen=True)
class MergeAgentServices:
    """Birleştirme ajanının runner'dan istediği yetenekler (ISP — `ItemServices`'in dar alt kümesi)."""

    call_bridge: Callable[..., Awaitable[BridgeOutcome]]
    # (görev, koşu, yük, *, task_type=, outcome=, started_at=, finished_at=) — EXEC-TOKEN-RECORD-1
    record_token_usage: Callable[..., Awaitable[None]]
    fault_gate: FaultGatePort
    force_cancelled: Callable[[], bool]


class MergeLanding:
    """Taban dala giren dalın son adımları — temiz birleşme ve ajan yolu aynı sırayı izler."""

    def __init__(
        self,
        *,
        parser: BacklogParser,
        backlog_path: Path,
        file_lock: asyncio.Lock,
        merger: MergeCoordinator,
        queue_applier: QueueApplier,
        committer: CheckoutCommitter,
        layout: WorktreeLayout,
        post_merge: PostMergeFailureHandler,
        reporter: QueueCommitFailureReporter | None = None,
    ) -> None:
        self._parser = parser
        self._backlog = backlog_path
        self._file_lock = file_lock
        self._merger = merger
        self._queue_applier = queue_applier
        self._committer = committer
        self._layout = layout
        self._reporter = reporter
        self._post_merge = post_merge

    async def land(self, item_id: str, branch: str, slot: int, attempt: MergeAttempt) -> MergeAttempt:
        """Kuyruk + `post-merge` kapısı + `[x]` + commit + dal silme. Çağıran `merger.lock`'u tutmalı.

        EXEC-QUEUE-COMMIT-FAIL-1: kuyruk commit'i reddedilse de dal birleşmiştir — madde `[x]` kalır,
        kuyruk geri alınmıştır; ret satıra/Telegram'a yazılır, gerekirse koşu durur (`reporter`).
        EXEC-MERGE-GENERATED-CONFLICT-1: `post-merge` kancası kırmızıysa birleştirme geri alınır, madde
        `[x]` yapılmaz, dal korunur — dönen deneme `BROKEN` (çağıran maddeyi birleşmemiş sayar).
        """

        def mark_done() -> None:
            self._parser.mark_done(self._backlog, item_id)

        result = await self._queue_applier.apply(self._layout.main_root, item_id, slot, on_verified=mark_done)
        if not result.verified:
            return await self._post_merge.handle(item_id, attempt, result)
        if self._reporter is not None:
            await self._reporter.record(result)
        await self._merger.delete_branch(branch)
        return attempt

    async def commit_marks(self) -> None:
        """`[~]`/⏸ işaretlerini commit'le (kirli defter birleşmeyi engellemesin). `merger.lock` altında."""
        async with self._file_lock:
            await self._committer.commit_bookkeeping(
                f"chore(executor): {self._layout.run8} birleştirme öncesi backlog işaretleri",
            )


class BranchMergeAgent:
    """Tek bir çakışan dalı çözdürüp taban dala alır; sonuç yalnız "birleşti mi"."""

    def __init__(
        self,
        *,
        layout: WorktreeLayout,
        merger: MergeCoordinator,
        workspace: MergeWorkspace,
        landing: MergeLanding,
        services: MergeAgentServices,
        abort: RunAbort,
        generated: GeneratedFilesPort = NO_GENERATED_FILES,
    ) -> None:
        self._layout = layout
        self._merger = merger
        self._workspace = workspace
        self._landing = landing
        self._services = services
        self._abort = abort
        self._generated = generated

    async def resolve(self, pending: PendingMerge) -> MergeVerdict:
        temp = self._layout.merge_branch_for(pending.item_id)
        try:
            return await self._attempts(pending, temp)
        finally:
            # EXEC-FORCE-CANCEL-1: zorla iptalde yarım iş silinmez; ağaç ve geçici dal korunur.
            if not self._services.force_cancelled():
                async with self._merger.lock:
                    await self._workspace.discard(temp)

    async def _attempts(self, pending: PendingMerge, temp: str) -> MergeVerdict:
        for attempt in range(1, MAX_MERGE_ATTEMPTS + 1):
            # EXEC-NET-RESILIENCE-1: koşu bağlantı/kota bekliyorsa yeni ajan da başlatılmaz.
            await self._services.fault_gate.wait_until_open()
            # Altyapı (kota/Bridge) koşuyu durdurdu — ajan da aynı engele takılır. Zorla iptalde
            # oturum öldürülmüş, görev henüz kesilmemiş olabilir: sıradaki dala ajan açılmaz.
            if self._abort.triggered or self._services.force_cancelled():
                return self._stopped()
            if (verdict := await self._land_item_branch(pending)) is not None:
                return verdict
            if not await self._resolve_on_temp(pending, temp):
                return self._stopped() if self._abort.triggered else MergeVerdict.FAILED
            if (verdict := await self._land_temp(pending, temp)) is not None:
                return verdict
            logger.info(
                "BranchMergeAgent: %s taban dal ilerledi ve çakıştı — deneme %d/%d",
                pending.item_id, attempt, MAX_MERGE_ATTEMPTS,
            )
        logger.warning("BranchMergeAgent: %s %d denemede taban dala alınamadı", pending.item_id, MAX_MERGE_ATTEMPTS)
        return MergeVerdict.FAILED

    def _stopped(self) -> MergeVerdict:
        """Koşu durdu: kirli klon yüzündense dal bekler (EXEC-QUEUE-COMMIT-FAIL-1), değilse eski kural."""
        return MergeVerdict.DEFERRED if self._merger.checkout_blocked else MergeVerdict.FAILED

    async def _land_item_branch(self, pending: PendingMerge) -> MergeVerdict | None:
        async with self._merger.lock:
            await self._landing.commit_marks()
            attempt = await self._merger.try_merge(pending.branch)
            if attempt.merged:
                attempt = await self._landing.land(pending.item_id, pending.branch, pending.slot, attempt)
        return MergeVerdict.of(attempt)

    async def _resolve_on_temp(self, pending: PendingMerge, temp: str) -> bool:
        """Ajanı geçici dalda çalıştır; dal geçici dala girdi mi? (kilit yalnız dal keserken tutulur)."""
        await self._workspace.ensure()
        async with self._merger.lock:
            await self._workspace.checkout(temp)
        await self._workspace.refresh(pending.item_id)
        # EXEC-MERGE-GENERATED-CONFLICT-1: yalnız üretilmiş dosyalarda çakışıyorsa ajan gerekmez.
        if not await self._generated.resolve(self._workspace.path, pending.branch):
            started_at = time.time()
            outcome = await self._call_agent(pending, temp)
            if self._services.force_cancelled():
                return False
            # EXEC-TOKEN-RECORD-1: birleştirme ajanı kendi türüyle; başarısız deneme de yazılır.
            await self._services.record_token_usage(
                f"merge-{pending.item_id}", self._layout.run_id, outcome.payload or {},
                task_type=TASK_TYPE_MERGE, outcome=outcome_label(outcome),
                started_at=started_at, finished_at=time.time(),
            )
            if not outcome.ok:
                logger.error("BranchMergeAgent: %s için ajan başarısız — %s", pending.item_id, outcome.verdict)
            await self._workspace.settle(temp)
        # Hangi dalın girdiğini git söyler; ajanın beyanı değil.
        if not await self._merger.is_merged(pending.branch, into=temp):
            return False
        regenerated = await self._generated.regenerate(
            self._workspace.path, self._layout.base_branch, pending.item_id,
        )
        await self._workspace.settle(temp)
        if not regenerated:
            logger.warning(
                "BranchMergeAgent: %s üretilmiş dosyaları yeniden üretilemedi — birleşmemiş sayılıyor",
                pending.item_id,
            )
        return regenerated

    async def _call_agent(self, pending: PendingMerge, temp: str) -> BridgeOutcome:
        run8 = self._layout.run8
        subject = f"MERGE-{pending.item_id}"
        prompt = build_merge_agent_prompt(
            self._workspace.path, self._layout.main_root, self._layout.base_branch, run8, pending, temp,
            self._generated.rules,
        )

        async def before_retry() -> None:
            await self._workspace.settle(temp)

        # EXEC-NET-RESILIENCE-1: ajan da aynı korumadan geçer; yeniden denemeden önce yarım merge geri alınır.
        return await self._services.fault_gate.guard(
            subject,
            lambda: self._services.call_bridge(
                subject, prompt, session_id=f"executor_merge_{run8}", project_path=str(self._workspace.path),
            ),
            before_retry=before_retry,
        )

    async def _land_temp(self, pending: PendingMerge, temp: str) -> MergeVerdict | None:
        async with self._merger.lock:
            attempt = await self._merger.try_merge(temp, fast_forward=True)
            if not attempt.merged and not attempt.started and not attempt.deferred:
                await self._landing.commit_marks()
                attempt = await self._merger.try_merge(temp, fast_forward=True)
            if attempt.merged:
                attempt = await self._landing.land(pending.item_id, pending.branch, pending.slot, attempt)
        return MergeVerdict.of(attempt)


class MergeWorker:
    """Koşu boyunca yaşayan birleştirme görevi: dalları tek tek, işçileri bekletmeden işler."""

    def __init__(self, agent: BranchMergeAgent, progress: ProgressStore) -> None:
        self._agent = agent
        self._progress = progress
        self._queue: asyncio.Queue[PendingMerge] = asyncio.Queue()
        self._settle: Callable[[PendingMerge, MergeVerdict], Awaitable[None]] | None = None
        self._task: asyncio.Task[None] | None = None

    def start(self, settle: Callable[[PendingMerge, MergeVerdict], Awaitable[None]]) -> None:
        """Görevi başlat. `settle(pending, verdict)` her dal için tam bir kez çağrılır."""
        self._settle = settle
        self._task = asyncio.create_task(self._loop(), name="backlog-merge-worker")

    def submit(self, pending: PendingMerge) -> None:
        self._queue.put_nowait(pending)

    async def drain(self) -> None:
        """Kuyruktaki her dalın kararı verilene dek bekle (görev ölürse askıda kalmaz)."""
        if self._task is None:
            return
        joined = asyncio.ensure_future(self._queue.join())
        try:
            await asyncio.wait({joined, self._task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            joined.cancel()

    async def close(self) -> None:
        """Görevi durdur (süren ajan çağrısı kesilir; `drain` sonrası boşta bekliyordur)."""
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _loop(self) -> None:
        while True:
            pending = await self._queue.get()
            try:
                await self._handle(pending)
            except Exception:  # noqa: BLE001 — görev ölürse bağımlısını bekleyen işçiler uyanmaz
                logger.exception("MergeWorker: %s işlenirken beklenmedik hata", pending.item_id)
            finally:
                self._queue.task_done()

    async def _handle(self, pending: PendingMerge) -> None:
        verdict = MergeVerdict.FAILED
        await self._progress.update(merging=pending.item_id)
        try:
            verdict = await self._agent.resolve(pending)
        except Exception:  # noqa: BLE001 — altyapı hatası: dal korunur, kuyruk sürer
            logger.exception("MergeWorker: %s birleştirilemedi", pending.item_id)
        finally:
            await self._progress.update(merging=None)
        assert self._settle is not None   # `start` bağlar
        await self._settle(pending, verdict)
