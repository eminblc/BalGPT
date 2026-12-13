"""EXEC-WT-1 — Worktree modunda tek bir executor koşusunun orkestrasyonu.

Akış (paralel = N > 1, kuru çalışma değil, proje bir git deposu kökü):

  recover   → EXEC-ORPHAN-1: önceki koşulardan sahiplenilen dallar (yalnız
              `BACKLOG_ORPHAN_RECOVERY=recover`) aynı birleştirme fazına girer
  setup     → N worktree + `setup` kancası (hata → koşu başlamaz)
  execute   → N işçi tek bir kuyruktan madde çeker; her madde:
                [~] → dal kes (kilit altında) → `refresh` kancası → Bridge
                → başarılıysa temiz `git merge --no-ff` dene
                  temiz   → [x] + kuyruk + commit, dal silinir
                  çakışma → "⏸ birleştirme bekliyor", dal birleştirme çalışanına,
                            işçi sıradaki maddeye geçer
              EXEC-MERGE-WORKER-1: birleştirme çalışanı (`_merge_worker.py`) işçilerden
              bağımsız, slot sayısına ek olarak kuyruğu tek tek işler; karar gelince
              bağımlı maddeler aynı geçişte slot alır
              EXEC-QUEUE-COMMIT-FAIL-1: her birleştirmeden önce ana klon denetlenir
              (`_checkout_gate.py`) — kirliyse birleştirme denenmez, koşu nedenle durur, dal
              ⏸ bekler; reddedilen kuyruk commit'i geri alınır ve bildirilir
              EXEC-MERGE-GENERATED-CONFLICT-1: `post-merge` kancası kırmızıysa birleştirme
              geri alınır (`_post_merge_gate.py`) — madde ⚠️ birleştirilemedi, dal korunur;
              proje `metadata.generated_files` verirse üretilmiş dosya çakışması elle
              birleştirilmez, yeniden üretilir (`_generated_files.py`)
  teardown  → `teardown` kancası + worktree'ler + koşu dizini + prune
  finalize  → runner'ın kalan BACKLOG/EXECUTORS_COMMENTS değişiklikleri
              commit'lenir (bir sonraki koşunun "temiz checkout" koşulu)

`teardown` ve `finalize` HER çıkış yolunda çağrılır (runner'daki
try/finally) — owner'in kuralı: koşu bitince geride worktree kalmaz; yalnız
birleştirilemeyen madde DALLARI kalır.

Bridge çağrısı, prompt, hata yönlendirme runner'dadır; bu modül onları
`ItemServices` üzerinden alır (DIP) ve yalnızca worktree'ye özgü akışı taşır.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable

from ._blocked import BlockedItemRecorder
from ._checkout_gate import CleanCheckoutGate
from ._dependency_run import DependencyRun
from ._failures import BridgeOutcome, FailureVerdict, RunAbort
from ._fault_wait import NO_FAULT_WAIT, FaultGatePort
from ._formats import BacklogItem, previous_attempt_note
from ._generated_files import GeneratedFileRule, GeneratedFiles
from ._git import GitClient
from ._hooks import HookPhase, WorktreeHook
from ._merge import MergeCoordinator, MergeStatus, PendingMerge
from ._merge_worker import BranchMergeAgent, MergeAgentServices, MergeLanding, MergeVerdict, MergeWorker
from ._merge_workspace import MergeWorkspace
from ._orphans import RecoveryCandidate
from ._post_merge_gate import PostMergeFailureHandler
from ._process_reaper import default_process_reaper
from ._progress import ProgressStore
from ._queue import QUEUE_COMMENTS, CheckoutCommitter, QueueApplier, append_comments
from ._queue_commit_failure import QueueCommitFailureReporter
from ._sibling_views import SiblingViews
from ._token_record import outcome_label
from ._work_queue import WorkQueue
from ._worktrees import (
    WorktreeInfraError,
    WorktreeLayout,
    WorktreePool,
    WorktreeSlot,
)
from .parser import BacklogParser

logger = logging.getLogger(__name__)

# Sahiplenilen dalın kuyruğu ana checkout'ta uygulanır; slot yalnız kancaya bilgi.
_RECOVERY_SLOT = 1


@dataclass(frozen=True)
class WorktreePromptContext:
    """`_build_prompt`'a worktree kurallarını ekleten bağlam."""

    item_id: str
    branch: str
    main_root: str
    # EXEC-SIBLING-VIEW-1: slottan göreli, salt-okunur kardeş görünümleri (`../my-project-docs`).
    sibling_views: tuple[str, ...] = ()


class ItemResult(str, Enum):
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"
    PENDING_MERGE = "pending_merge"
    UNMERGED = "unmerged"
    # EXEC-ITEM-MODEL-1: ajan ön koşulun sağlanmadığını bildirdi (`STATUS: blocked`).
    BLOCKED = "blocked"


@dataclass(frozen=True)
class ItemServices:
    """Runner'ın worktree koşusuna verdiği yetenekler (DIP — somut runner'a bağlanmaz)."""

    build_prompt: Callable[[BacklogItem, str, WorktreePromptContext], str]
    call_bridge: Callable[..., Awaitable[BridgeOutcome]]
    handle_failure: Callable[..., Awaitable[bool | None]]
    # (madde, koşu, yük, *, attempt=, outcome=, started_at=, finished_at=, task_type=) — EXEC-TOKEN-RECORD-1
    record_token_usage: Callable[..., Awaitable[None]]
    announce_progress: Callable[[BacklogItem, ProgressStore], Awaitable[None]]
    cancel_requested: Callable[[], bool]
    # EXEC-NET-RESILIENCE-1: bağlantı bekleme kapısı (varsayılan: bekleme yok).
    fault_gate: FaultGatePort = NO_FAULT_WAIT
    # EXEC-FORCE-CANCEL-1: zorla iptal edildi mi — kesilen madde başarısız sayılmaz, ağaçlar korunur.
    force_cancelled: Callable[[], bool] = lambda: False
    # EXEC-QUEUE-COMMIT-FAIL-1: koşu ortasında sahibine bildirim (`notify(i18n_key, **params)`).
    notify_owner: Callable[..., Awaitable[None]] | None = None


@dataclass
class WorktreeRunSummary:
    results: dict[str, ItemResult] = field(default_factory=dict)
    clean_merged: list[str] = field(default_factory=list)
    agent_merged: list[str] = field(default_factory=list)
    unmerged_branches: list[str] = field(default_factory=list)
    # EXEC-ORPHAN-1: önceki koşulardan sahiplenilip birleşen maddeler / `[ ]`'e
    # geri verilen dallar. `results`'a girmezler (koşunun madde sayımı değişmez).
    recovered: list[str] = field(default_factory=list)
    handed_back: list[str] = field(default_factory=list)
    # EXEC-QUEUE-COMMIT-FAIL-1: kirli klon / durdurulan koşu yüzünden denenmeyen dallar (⏸ kalır).
    deferred_branches: list[str] = field(default_factory=list)

    def count(self, result: ItemResult) -> int:
        return sum(1 for r in self.results.values() if r is result)


class WorktreeRun:
    """Bir worktree koşusu: setup → execute → teardown → finalize."""

    def __init__(
        self,
        *,
        layout: WorktreeLayout,
        pool: WorktreePool,
        merger: MergeCoordinator,
        committer: CheckoutCommitter,
        landing: MergeLanding | None,
        merges: MergeWorker | None,
        merge_workspace: MergeWorkspace | None,
        services: ItemServices,
        backlog_path: Path,
        file_lock: asyncio.Lock,
        progress: ProgressStore,
        abort: RunAbort,
        views: SiblingViews | None = None,
        blocked: BlockedItemRecorder | None = None,
        dependencies: DependencyRun | None = None,
    ) -> None:
        self._layout = layout
        self._blocked = blocked or BlockedItemRecorder()
        self._deps = dependencies
        self._pool = pool
        self._views = views
        self._merger = merger
        self._committer = committer
        self._landing = landing
        self._merges = merges
        self._merge_workspace = merge_workspace
        self._services = services
        self._backlog = backlog_path
        self._file_lock = file_lock
        self._progress = progress
        self._abort = abort
        self._parser = BacklogParser()
        # Sahiplenilen çakışan dallar (`execute` kuyruğa alır) / işçinin sonucu yazmadan önce park ettikleri.
        self._recovered: list[PendingMerge] = []
        self._parked: dict[str, PendingMerge] = {}
        self._queue: WorkQueue | None = None
        self._begun = False
        self.summary = WorktreeRunSummary()

    @property
    def layout(self) -> WorktreeLayout:
        return self._layout

    # ── Yaşam döngüsü ───────────────────────────────────────────────────

    async def begin(self) -> None:
        """Progress'in worktree alanlarını bir kez başlat (recover/setup'tan önce)."""
        if self._begun:
            return
        self._begun = True
        await self._progress.update(
            worktree_mode=True,
            base_branch=self._layout.base_branch,
            phase="setup",
            slots=[{"slot": s.index, "path": str(s.path), "item": None} for s in self._pool.slots],
            merged=[],
            pending_merge=[],
            merging=None,
            merge_failed=[],
            recovered=[],
            handed_back=[],
        )

    async def setup(self) -> None:
        """Slotları kur (WorktreeSetupError yukarı çıkar — çağıran teardown'u çağırır)."""
        await self.begin()
        await self._pool.setup()
        if self._views is not None:
            await self._views.open()
        await self._progress.update(phase="running")

    async def recover(self, candidates: list[RecoveryCandidate]) -> None:
        """EXEC-ORPHAN-1: önceki koşuların sahipsiz dallarını normal birleştirme fazından geçir.

        Satırlar çağıran tarafından zaten `[~] ⏸` yapılmıştır (`claim_recovery`).
        Temiz birleşen → `[x]` + kuyruk + post-merge kancası, dal silinir; çakışan →
        `execute` birleştirme çalışanına verir. Taban dalın ucu güncel olsun diye
        maddeler dağıtılmadan önce çağrılır.
        """
        await self.begin()
        if not candidates:
            return
        await self._progress.update(phase="recover")
        for c in candidates:
            async with self._merger.lock:
                attempt = await self._merger.try_merge(c.branch)
                if attempt.merged:
                    attempt = await self._landing.land(c.item_id, c.branch, _RECOVERY_SLOT, attempt)
            if attempt.merged:
                self.summary.recovered.append(c.item_id)
                await self._progress.mutate(lambda d, i=c.item_id: d.setdefault("recovered", []).append(i))
                logger.info("WorktreeRun: sahipsiz %s birleşti (%s)", c.branch, c.item_id)
                continue
            pending = PendingMerge(c.item_id, c.item_text, c.branch, _RECOVERY_SLOT, recovered_sha=c.sha)
            if attempt.status is MergeStatus.BROKEN:
                # EXEC-MERGE-GENERATED-CONFLICT-1: birleşen ağaç kırık — ajan aynı ağacı üretir, madde geri verilir.
                await self._hand_back(pending)
                continue
            self._recovered.append(pending)
            await self._progress.mutate(lambda d, i=c.item_id: d.setdefault("pending_merge", []).append(i))
            logger.info(
                "WorktreeRun: sahipsiz %s temiz birleşmedi — birleştirme ajanına kalıyor: %s",
                c.branch, attempt.detail[:200],
            )

    async def execute(self, items: list[BacklogItem]) -> WorktreeRunSummary:
        """Maddeleri dağıt; çakışan dallar arka planda birleşir, bağımlıları aynı geçişte koşar.

        EXEC-MERGE-WORKER-1: dalı birleştirme çalışanında olan madde kuyrukta "koşuyor" sayılır;
        bağımlısını bekleyen işçi çıkmaz, karar gelince (`_settle_merge`) uyanır: birleştiyse bağımlı
        slot alır, birleşemediyse ajan başlatılmadan engellenir.
        """
        deps = self._deps or DependencyRun.create(
            items, backlog_path=self._backlog, file_lock=self._file_lock, progress=self._progress,
            comments_path=self._committer.comments_path, in_run=[p.item_id for p in self._recovered],
        )
        self._deps = deps
        queue = self._queue = deps.queue(items)
        await deps.publish(queue.pending_ids)
        await self._progress.update(phase="running")
        self._merges.start(self._settle_merge)
        try:
            for pending in self._recovered:
                queue.hold()
                self._merges.submit(pending)
            workers = [asyncio.create_task(self._worker(slot, queue)) for slot in self._pool.slots]
            for outcome in await asyncio.gather(*workers, return_exceptions=True):
                if isinstance(outcome, BaseException):
                    logger.error("WorktreeRun: işçi beklenmedik biçimde sonlandı: %r", outcome)
            await self._merges.drain()
        finally:
            await self._merges.close()
        for item_id in deps.blocked_ids:
            self.summary.results[item_id] = ItemResult.BLOCKED
        await deps.close()
        return self.summary

    async def teardown(self) -> None:
        await self._progress.update(phase="teardown")
        if self._views is not None:
            try:
                # Havuz koşu dizinini topluca siler; görünümler önce kapanmazsa kardeşte ölü kayıt kalır.
                await self._views.close()
            except Exception:  # noqa: BLE001
                logger.exception("WorktreeRun: kardeş görünümleri kapatılamadı (%s)", self._layout.run_dir)
        try:
            if self._services is not None and self._services.force_cancelled():
                # EXEC-FORCE-CANCEL-1 (owner K3): yarım iş silinmez — ağaçlar işaretlenip bırakılır.
                await self._pool.preserve("zorla iptal")
                return
            if self._merge_workspace is not None:
                await self._merge_workspace.teardown()
            await self._pool.teardown()
        except Exception:  # noqa: BLE001 — söküm hatası kapanışı bozmasın
            logger.exception("WorktreeRun: teardown başarısız (%s)", self._layout.run_dir)

    async def finalize_checkout(self, extra: tuple[Path, ...] = ()) -> None:
        """Runner'ın kalan defter değişikliklerini commit'le (checkout temiz kalsın)."""
        try:
            async with self._merger.lock, self._file_lock:
                await self._committer.commit_bookkeeping(
                    f"chore(executor): {self._layout.run8} koşusu backlog işaretleri", extra,
                )
        except Exception:  # noqa: BLE001
            logger.exception("WorktreeRun: kapanış commit'i başarısız")

    # ── İşçi ────────────────────────────────────────────────────────────

    def _should_stop(self) -> bool:
        return self._abort.triggered or self._services.cancel_requested()

    async def _worker(self, slot: WorktreeSlot, queue: WorkQueue) -> None:
        deps = self._deps
        assert deps is not None   # `execute` kurar
        while True:
            # EXEC-NET-RESILIENCE-1: koşu bağlantı bekliyorsa yeni madde dağıtılmaz.
            await self._services.fault_gate.wait_until_open()
            claim = await queue.claim(stop=self._should_stop)
            for skipped in claim.skipped:
                self.summary.results[skipped["item_id"]] = ItemResult.SKIPPED
            if claim.item is None:
                return
            item_id = claim.item["item_id"]
            deps.claimed(item_id)
            result = ItemResult.SKIPPED
            try:
                result = self.summary.results[item_id] = await self._run_item(slot, claim.item)
            finally:
                # EXEC-ITEM-DEPS-1: dal birleşmeden bağımlısı slot almaz. Sonuç yazıldıktan sonra
                # devredilir: çalışan önce bitse de PENDING_MERGE kararı ezmesin.
                parked = self._parked.pop(item_id, None)
                if parked is not None and result is ItemResult.PENDING_MERGE:
                    self._merges.submit(parked)
                else:
                    await deps.finished(queue, item_id, merged=result is ItemResult.DONE)

    async def _run_item(self, slot: WorktreeSlot, item: BacklogItem) -> ItemResult:
        item_id = item["item_id"]
        async with self._file_lock:
            self._parser.mark_in_progress(self._backlog, item_id)
        await self._progress.item_started(item_id)
        await self._set_slot_item(slot, item_id)
        try:
            return await self._process_item(slot, item)
        except Exception as exc:  # noqa: BLE001 — altyapı hatası, maddenin suçu değil
            logger.exception("WorktreeRun: %s işlenirken beklenmedik hata", item_id)
            await self._revert(item_id, f"worktree altyapı hatası: {type(exc).__name__}: {exc}")
            await self._discard(slot, self._layout.branch_for(item_id))
            return ItemResult.SKIPPED
        finally:
            await self._set_slot_item(slot, None)

    async def _process_item(self, slot: WorktreeSlot, item: BacklogItem) -> ItemResult:
        item_id = item["item_id"]
        branch = self._layout.branch_for(item_id)
        attempt = 0
        while True:
            attempt += 1
            try:
                # Dal, birleştirme kilidi altında kesilir: taban dalın ucu yarım bir
                # "birleştirme + kuyruk commit'i" arasında okunmasın.
                async with self._merger.lock:
                    fork = await self._pool.switch_to_item_branch(slot, item_id)
                await self._pool.refresh(slot, item_id)
            except WorktreeInfraError as exc:
                await self._revert(item_id, str(exc))
                await self._discard(slot, branch)
                return ItemResult.SKIPPED

            prompt = self._services.build_prompt(
                item, str(slot.path),
                WorktreePromptContext(
                    item_id=item_id, branch=branch, main_root=str(self._layout.main_root),
                    sibling_views=self._views.names if self._views is not None else (),
                ),
            )
            started_at = time.time()
            outcome = await self._services.call_bridge(
                item_id, prompt, session_id=f"executor_{item_id}", project_path=str(slot.path),
            )
            # EXEC-TOKEN-RECORD-1: her deneme (başarısız / yeniden denenen dahil) kendi satırını yazar.
            await self._services.record_token_usage(
                item_id, self._layout.run_id, outcome.payload or {},
                attempt=attempt, outcome=outcome_label(outcome), started_at=started_at, finished_at=time.time(),
            )
            await self._pool.commit_queue_leftovers(slot, item_id)
            if outcome.ok:
                break
            # EXEC-NET-RESILIENCE-1: geçici altyapı hatası → bağlantı dönene dek bekle,
            # sonra maddeyi baştan dene. Yarım dal atılır (başarısız maddenin dal
            # temizliği kuralı) ve yeni deneme taban daldan taze bir dalda başlar —
            # yarım işin üstüne ikinci ajan salınmaz. Madde `[~]` kalır, sayaca yazılmaz.
            if not await self._services.fault_gate.should_retry(outcome.verdict, item_id):
                return await self._on_bridge_failure(slot, item, branch, outcome.verdict)
            logger.warning("WorktreeRun: %s bağlantı döndükten sonra yeniden deneniyor (%s atıldı)", item_id, branch)
            await self._discard(slot, branch)

        commits = await self._pool.commit_count(fork, branch)
        await self._pool.release(slot)
        if commits == 0:
            # Ajan hiçbir şey değiştirmedi — bugünkü kural: STATUS ok → [x].
            async with self._file_lock:
                self._parser.mark_done(self._backlog, item_id)
            async with self._merger.lock:
                await self._merger.delete_branch(branch)
            await self._progress.bump("completed", finished_item=item_id)
            await self._services.announce_progress(item, self._progress)
            return ItemResult.DONE
        return await self._merge_item(slot, item, branch)

    async def _on_bridge_failure(
        self, slot: WorktreeSlot, item: BacklogItem, branch: str, verdict: FailureVerdict | None,
    ) -> ItemResult:
        item_id = item["item_id"]
        assert verdict is not None
        if self._services.force_cancelled():
            # EXEC-FORCE-CANCEL-1: zorla kesildi — dal ve ağaç korunur, sayaç artmaz.
            return ItemResult.SKIPPED
        if verdict.blocked:
            # EXEC-ITEM-MODEL-1: engelli — başarısızlık değil; dal (varsa yarım iş) atılır,
            # madde sayaçsız `[ ]`'e döner, neden ana EXECUTORS_COMMENTS.md'ye yazılır.
            await self._salvage_comments(slot, item_id)
            await self._discard(slot, branch)
            await self._blocked.record(
                item, verdict.reason, backlog_path=self._backlog, parser=self._parser,
                file_lock=self._file_lock, progress=self._progress,
                comments_path=self._committer.comments_path,
            )
            return ItemResult.BLOCKED
        if not verdict.aborts_run:
            # Eski yolda ajan notunu doğrudan EXECUTORS_COMMENTS.md'ye yazardı;
            # worktree'de not dalda kalır — dal silinmeden önce kurtar.
            await self._salvage_comments(slot, item_id)
        await self._discard(slot, branch)
        result = await self._services.handle_failure(
            verdict, item, self._backlog, self._parser, self._file_lock, self._progress, self._abort,
        )
        return ItemResult.FAILED if result is False else ItemResult.SKIPPED

    async def _merge_item(self, slot: WorktreeSlot, item: BacklogItem, branch: str) -> ItemResult:
        item_id = item["item_id"]
        async with self._merger.lock:
            attempt = await self._merger.try_merge(branch)
            if attempt.merged:
                attempt = await self._landing.land(item_id, branch, slot.index, attempt)
        if attempt.merged:
            self.summary.clean_merged.append(item_id)
            await self._progress.bump("completed", finished_item=item_id)
            await self._progress.mutate(lambda d: d.setdefault("merged", []).append(item_id))
            await self._services.announce_progress(item, self._progress)
            return ItemResult.DONE
        if attempt.status is MergeStatus.BROKEN:
            # EXEC-MERGE-GENERATED-CONFLICT-1: temiz birleşti ama `post-merge` kırmızı — geri alındı, dal korunur.
            await self._progress.mutate(
                lambda d: d.__setitem__("in_progress", [i for i in d.get("in_progress", []) if i != item_id]),
            )
            await self._mark_unmerged(PendingMerge(item_id, item["text"], branch, slot.index))
            return ItemResult.UNMERGED

        async with self._file_lock:
            self._parser.mark_pending_merge(self._backlog, item_id, branch)
        self._parked[item_id] = PendingMerge(item_id, item["text"], branch, slot.index)

        def _park(data: dict) -> None:
            data["in_progress"] = [i for i in data.get("in_progress", []) if i != item_id]
            data.setdefault("pending_merge", []).append(item_id)

        await self._progress.mutate(_park)
        logger.info("WorktreeRun: %s birleştirme bekliyor (%s) — %s", item_id, branch, attempt.detail[:200])
        return ItemResult.PENDING_MERGE

    # ── Birleştirme çalışanının kararı ──────────────────────────────────

    async def _settle_merge(self, pending: PendingMerge, verdict: MergeVerdict) -> None:
        """Dalın kaderi belli: kaydet + bağımlıları bekleyen slotları uyandır (ne olursa olsun)."""
        merged = verdict is MergeVerdict.MERGED
        try:
            if merged:
                await self._record_agent_merge(pending)
            elif self._services.force_cancelled():
                pass   # EXEC-FORCE-CANCEL-1: satıra dokunulmaz, sonraki koşu sahiplenir
            elif verdict is MergeVerdict.DEFERRED:
                self._keep_pending(pending)
            elif pending.recovered_sha:
                await self._hand_back(pending)
            else:
                await self._mark_unmerged(pending)
        except Exception:  # noqa: BLE001 — kayıt hatası işçileri askıda bırakmasın
            logger.exception("WorktreeRun: %s birleştirme kararı kaydedilemedi", pending.item_id)
        finally:
            await self._deps.finished(self._queue, pending.item_id, merged=merged)

    async def _record_agent_merge(self, pending: PendingMerge) -> None:
        if pending.recovered_sha:
            self.summary.recovered.append(pending.item_id)
        else:
            self.summary.results[pending.item_id] = ItemResult.DONE
            self.summary.agent_merged.append(pending.item_id)
        field_name = "recovered" if pending.recovered_sha else "merged"

        def _move(data: dict) -> None:
            data["pending_merge"] = [i for i in data.get("pending_merge", []) if i != pending.item_id]
            data.setdefault(field_name, []).append(pending.item_id)

        if not pending.recovered_sha:
            await self._progress.bump("completed")
        await self._progress.mutate(_move)

    def _keep_pending(self, pending: PendingMerge) -> None:
        """EXEC-QUEUE-COMMIT-FAIL-1: dal denenmedi — satır ⏸, dal kalır; sonraki koşu sahiplenir (EXEC-ORPHAN-1)."""
        self.summary.deferred_branches.append(pending.branch)
        logger.warning(
            "WorktreeRun: %s birleştirme bekliyor — denenmedi (%s), dal korunuyor: %s",
            pending.item_id, self._abort.reason or "koşu durdu", pending.branch,
        )

    async def _hand_back(self, pending: PendingMerge) -> None:
        """EXEC-ORPHAN-1: sahiplenilen dal birleşmedi → madde `[ ]` + "önceki deneme" notu, dal kalır."""
        async with self._file_lock:
            self._parser.hand_back(
                self._backlog, pending.item_id,
                previous_attempt_note(pending.branch, pending.recovered_sha),
            )
        self.summary.handed_back.append(pending.branch)

        def _move(data: dict) -> None:
            data["pending_merge"] = [i for i in data.get("pending_merge", []) if i != pending.item_id]
            data.setdefault("handed_back", []).append(pending.branch)

        await self._progress.mutate(_move)
        logger.warning(
            "WorktreeRun: sahipsiz %s birleştirilemedi — %s [ ]'e döndü, dal korunuyor",
            pending.branch, pending.item_id,
        )

    async def _mark_unmerged(self, pending: PendingMerge) -> None:
        async with self._file_lock:
            self._parser.mark_merge_failed(self._backlog, pending.item_id, pending.branch)
        if not pending.recovered_sha:
            self.summary.results[pending.item_id] = ItemResult.UNMERGED
        self.summary.unmerged_branches.append(pending.branch)

        def _move(data: dict) -> None:
            data["pending_merge"] = [i for i in data.get("pending_merge", []) if i != pending.item_id]
            data.setdefault("merge_failed", []).append(pending.branch)

        await self._progress.mutate(_move)
        logger.warning("WorktreeRun: %s birleştirilemedi — dal korunuyor: %s", pending.item_id, pending.branch)

    # ── Yardımcılar ─────────────────────────────────────────────────────

    async def _revert(self, item_id: str, reason: str) -> None:
        """Altyapı hatası: `[~]` → `[ ]`, deneme sayacına yazılmaz (AUDIT-004)."""
        async with self._file_lock:
            self._parser.revert_to_pending(self._backlog, item_id)
        await self._progress.bump("skipped", finished_item=item_id, error=reason)
        logger.error("WorktreeRun: %s atlandı (sayaca yazılmadı) — %s", item_id, reason)

    async def _discard(self, slot: WorktreeSlot, branch: str) -> None:
        """Slotu bırak ve madde dalını sil (başarısız/atlanan madde)."""
        try:
            await self._pool.release(slot)
            async with self._merger.lock:
                await self._merger.delete_branch(branch)
        except Exception:  # noqa: BLE001
            logger.exception("WorktreeRun: %s temizlenemedi", branch)

    async def _salvage_comments(self, slot: WorktreeSlot, item_id: str) -> None:
        text = self._pool.read_queue_file(slot, item_id, QUEUE_COMMENTS)
        if text:
            async with self._file_lock:
                append_comments(self._committer.comments_path, text)

    async def _set_slot_item(self, slot: WorktreeSlot, item_id: str | None) -> None:
        def _apply(data: dict) -> None:
            for entry in data.get("slots", []):
                if entry.get("slot") == slot.index:
                    entry["item"] = item_id

        await self._progress.mutate(_apply)


def summary_lines(
    translate: Callable[..., str],
    lang: str,
    slots: int,
    parallel: int,
    fallback_reason: str,
    summary: WorktreeRunSummary | None,
) -> list[str]:
    """Kapanış bildiriminin worktree satırları (mod özeti + birleşmeyen dallar / eski yol notu)."""
    if summary is not None:
        lines = [translate(
            "backlog.worktree_summary", lang,
            slots=slots, clean=len(summary.clean_merged), agent=len(summary.agent_merged),
        )]
        if summary.unmerged_branches:
            lines.append(translate(
                "backlog.unmerged_branches", lang,
                branches="\n".join(f"• `{b}`" for b in summary.unmerged_branches),
            ))
        if summary.deferred_branches:
            lines.append(translate(
                "backlog.deferred_branches", lang,
                branches="\n".join(f"• `{b}`" for b in summary.deferred_branches),
            ))
        return lines
    if parallel > 1 and fallback_reason:
        return [translate("backlog.worktree_fallback", lang, reason=fallback_reason.replace("`", "'"))]
    return []


def create_worktree_run(
    *,
    layout: WorktreeLayout,
    git: GitClient,
    services: ItemServices,
    backlog_path: Path,
    file_lock: asyncio.Lock,
    progress: ProgressStore,
    abort: RunAbort,
    hook_timeouts: dict[HookPhase, float] | None = None,
    sibling_sources: tuple[Path, ...] = (),
    dependencies: DependencyRun | None = None,
    generated_files: tuple[GeneratedFileRule, ...] = (),
) -> WorktreeRun:
    """Varsayılan işbirlikçilerle bir `WorktreeRun` kur (kompozisyon kökü)."""
    hook = WorktreeHook(layout.main_root, layout.run_id, layout.parallel, hook_timeouts)
    reaper = default_process_reaper()   # EXEC-WORKTREE-PROC-REAP-001
    committer = CheckoutCommitter(git, layout.main_root, backlog_path)
    gate = CleanCheckoutGate(git, layout.main_root, committer, abort)   # EXEC-QUEUE-COMMIT-FAIL-1
    merger = MergeCoordinator(git, layout.main_root, layout.base_branch, gate=gate)
    workspace = MergeWorkspace(git, layout, hook, reaper)
    reporter = QueueCommitFailureReporter(
        parser=BacklogParser(), backlog_path=backlog_path, file_lock=file_lock, halt=gate.halt,
        notify=services.notify_owner,
    )
    post_merge = PostMergeFailureHandler(   # EXEC-MERGE-GENERATED-CONFLICT-1
        merger=merger, parser=BacklogParser(), backlog_path=backlog_path, file_lock=file_lock, halt=gate.halt,
        notify=services.notify_owner,
    )
    landing = MergeLanding(
        parser=BacklogParser(), backlog_path=backlog_path, file_lock=file_lock, merger=merger,
        queue_applier=QueueApplier(git, committer, hook, file_lock), committer=committer, layout=layout,
        post_merge=post_merge, reporter=reporter,
    )
    agent = BranchMergeAgent(
        layout=layout, merger=merger, workspace=workspace, landing=landing, abort=abort,
        generated=GeneratedFiles(git, generated_files),
        services=MergeAgentServices(
            call_bridge=services.call_bridge,
            record_token_usage=services.record_token_usage,
            fault_gate=services.fault_gate,
            force_cancelled=services.force_cancelled,
        ),
    )
    return WorktreeRun(
        layout=layout,
        pool=WorktreePool(git, layout, hook, reaper),
        merger=merger,
        committer=committer,
        landing=landing,
        merges=MergeWorker(agent, progress),
        merge_workspace=workspace,
        services=services,
        backlog_path=backlog_path,
        file_lock=file_lock,
        progress=progress,
        abort=abort,
        views=SiblingViews(git, layout.run_dir, sibling_sources) if sibling_sources else None,
        dependencies=dependencies,
    )
