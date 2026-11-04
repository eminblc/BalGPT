"""EXEC-WT-1 — Worktree modunda tek bir executor koşusunun orkestrasyonu.

Akış (paralel = N > 1, kuru çalışma değil, proje bir git deposu kökü):

  recover   → EXEC-ORPHAN-1: önceki koşulardan sahiplenilen dallar (yalnız
              `BACKLOG_ORPHAN_RECOVERY=recover`) aynı birleştirme fazına girer
  setup     → N worktree + `setup` kancası (hata → koşu başlamaz)
  execute   → N işçi tek bir kuyruktan madde çeker; her madde:
                [~] → dal kes (kilit altında) → `refresh` kancası → Bridge
                → başarılıysa temiz `git merge --no-ff` dene
                  temiz   → [x] + kuyruk + commit, dal silinir
                  çakışma → "⏸ birleştirme bekliyor", sıradaki maddeye geç
              bitince bekleyen dallar için TEK birleştirme ajanı oturumu,
              ardından dal başına `merge-base --is-ancestor` doğrulaması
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
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable

from ._blocked import BlockedItemRecorder
from ._dependency_run import DependencyRun
from ._failures import BridgeOutcome, FailureVerdict, RunAbort
from ._fault_wait import NO_FAULT_WAIT, FaultGatePort
from ._formats import BacklogItem, previous_attempt_note
from ._git import GitClient
from ._hooks import HookPhase, WorktreeHook
from ._merge import MergeCoordinator, PendingMerge, build_merge_agent_prompt
from ._orphans import RecoveryCandidate
from ._progress import ProgressStore
from ._queue import QUEUE_COMMENTS, CheckoutCommitter, QueueApplier, append_comments
from ._sibling_views import SiblingViews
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
    # EXEC-SIBLING-VIEW-1: slottan göreli, salt-okunur kardeş görünümleri (`../sampleapp-docs`).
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
    record_token_usage: Callable[[str, str, dict], Awaitable[None]]
    announce_progress: Callable[[BacklogItem, ProgressStore], Awaitable[None]]
    cancel_requested: Callable[[], bool]
    # EXEC-NET-RESILIENCE-1: bağlantı bekleme kapısı (varsayılan: bekleme yok).
    fault_gate: FaultGatePort = NO_FAULT_WAIT
    # EXEC-FORCE-CANCEL-1: zorla iptal edildi mi — kesilen madde başarısız sayılmaz, ağaçlar korunur.
    force_cancelled: Callable[[], bool] = lambda: False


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
        queue_applier: QueueApplier,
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
        self._deferred: list[BacklogItem] = []
        self._pool = pool
        self._views = views
        self._merger = merger
        self._committer = committer
        self._queue_applier = queue_applier
        self._services = services
        self._backlog = backlog_path
        self._file_lock = file_lock
        self._progress = progress
        self._abort = abort
        self._parser = BacklogParser()
        self._pending: list[PendingMerge] = []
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
        koşu sonu birleştirme ajanına kalır (`_resolve_pending`). Taban dalın ucu
        güncel olsun diye maddeler dağıtılmadan önce çağrılır.
        """
        await self.begin()
        if not candidates:
            return
        await self._progress.update(phase="recover")
        for c in candidates:
            async with self._merger.lock:
                attempt = await self._merger.try_merge(c.branch)
                if attempt.merged:
                    async with self._file_lock:
                        self._parser.mark_done(self._backlog, c.item_id)
                    await self._queue_applier.apply(self._layout.main_root, c.item_id, _RECOVERY_SLOT)
                    await self._merger.delete_branch(c.branch)
            if attempt.merged:
                self.summary.recovered.append(c.item_id)
                await self._progress.mutate(lambda d, i=c.item_id: d.setdefault("recovered", []).append(i))
                logger.info("WorktreeRun: sahipsiz %s birleşti (%s)", c.branch, c.item_id)
                continue
            self._pending.append(PendingMerge(
                c.item_id, c.item_text, c.branch, _RECOVERY_SLOT, recovered_sha=c.sha,
            ))
            await self._progress.mutate(lambda d, i=c.item_id: d.setdefault("pending_merge", []).append(i))
            logger.info(
                "WorktreeRun: sahipsiz %s temiz birleşmedi — birleştirme ajanına kalıyor: %s",
                c.branch, attempt.detail[:200],
            )

    async def execute(self, items: list[BacklogItem]) -> WorktreeRunSummary:
        """Maddeleri dağıt; birleştirme ajanından sonra serbest kalan bağımlılar da aynı koşuda koşar.

        EXEC-ITEM-DEPS-1: bağımlılığı birleştirme ajanını bekleyen (çakışan dal) madde ilk geçişte
        slot alamaz. Ajan dalı birleştirince ikinci geçişte koşar; birleştiremediyse ajan
        başlatılmadan engellenir. Geçiş ancak bekleyen birleştirme varsa tekrarlanır.
        """
        deps = self._deps or DependencyRun.create(
            items, backlog_path=self._backlog, file_lock=self._file_lock, progress=self._progress,
            comments_path=self._committer.comments_path, in_run=[p.item_id for p in self._pending],
        )
        self._deps = deps
        remaining = list(items)
        while True:
            self._deferred = []
            queue = deps.queue(remaining)
            await deps.publish(queue.pending_ids)
            workers = [asyncio.create_task(self._worker(slot, queue)) for slot in self._pool.slots]
            for outcome in await asyncio.gather(*workers, return_exceptions=True):
                if isinstance(outcome, BaseException):
                    logger.error("WorktreeRun: işçi beklenmedik biçimde sonlandı: %r", outcome)
            had_parked = bool(self._pending)
            await self._resolve_pending()
            remaining = self._deferred
            if not remaining or not had_parked or self._should_stop():
                break
            logger.info(
                "WorktreeRun: birleştirme fazından sonra %d bağımlı madde yeniden kuyruğa alınıyor",
                len(remaining),
            )
            await self._progress.update(phase="running")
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
                self._deferred.append(skipped)
            if claim.item is None:
                return
            item_id = claim.item["item_id"]
            deps.claimed(item_id)
            result = ItemResult.SKIPPED
            try:
                result = self.summary.results[item_id] = await self._run_item(slot, claim.item)
            finally:
                # EXEC-ITEM-DEPS-1: dal birleşmeden bağımlısı slot almaz; birleştirme ajanını
                # bekleyen dalın kararı koşu sonu birleştirme fazından sonra verilir.
                await deps.finished(
                    queue, item_id, merged=result is ItemResult.DONE,
                    parked=result is ItemResult.PENDING_MERGE,
                )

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
        while True:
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
            outcome = await self._services.call_bridge(
                item_id, prompt, session_id=f"executor_{item_id}", project_path=str(slot.path),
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

        await self._services.record_token_usage(item_id, self._layout.run_id, outcome.payload or {})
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
                async with self._file_lock:
                    self._parser.mark_done(self._backlog, item_id)
                await self._queue_applier.apply(self._layout.main_root, item_id, slot.index)
                await self._merger.delete_branch(branch)
        if attempt.merged:
            self.summary.clean_merged.append(item_id)
            await self._progress.bump("completed", finished_item=item_id)
            await self._progress.mutate(lambda d: d.setdefault("merged", []).append(item_id))
            await self._services.announce_progress(item, self._progress)
            return ItemResult.DONE

        async with self._file_lock:
            self._parser.mark_pending_merge(self._backlog, item_id, branch)
        self._pending.append(PendingMerge(item_id, item["text"], branch, slot.index))

        def _park(data: dict) -> None:
            data["in_progress"] = [i for i in data.get("in_progress", []) if i != item_id]
            data.setdefault("pending_merge", []).append(item_id)

        await self._progress.mutate(_park)
        logger.info("WorktreeRun: %s birleştirme bekliyor (%s) — %s", item_id, branch, attempt.detail[:200])
        return ItemResult.PENDING_MERGE

    # ── Koşu sonu birleştirme ───────────────────────────────────────────

    async def _resolve_pending(self) -> None:
        if not self._pending:
            return
        try:
            await self._merge_pending()
        finally:
            self._pending = []

    async def _merge_pending(self) -> None:
        if self._abort.triggered:
            # Altyapı (kota/Bridge) koşuyu durdurdu — ajan da aynı engele takılır.
            for pending in self._pending:
                await self._mark_unmerged(pending)
            return
        await self._progress.update(phase="merge_agent")
        run8 = self._layout.run8
        async with self._merger.lock:
            async with self._file_lock:
                # Ajan temiz bir checkout'ta çalışsın: [~]/⏸ işaretlerini önce commit'le.
                await self._committer.commit_bookkeeping(
                    f"chore(executor): {run8} birleştirme öncesi backlog işaretleri",
                )
            prompt = build_merge_agent_prompt(
                self._layout.main_root, self._layout.base_branch, run8, self._pending,
            )
            # EXEC-NET-RESILIENCE-1: birleştirme ajanı da aynı korumadan geçer. Yeniden
            # denemeden önce yarım kalmış bir merge varsa geri alınır (temiz checkout).
            outcome = await self._services.fault_gate.guard(
                f"MERGE-{run8}",
                lambda: self._services.call_bridge(
                    f"MERGE-{run8}", prompt,
                    session_id=f"executor_merge_{run8}",
                    project_path=str(self._layout.main_root),
                ),
                before_retry=self._merger.settle_checkout,
            )
            if outcome.ok:
                await self._services.record_token_usage(
                    f"merge-{run8}", self._layout.run_id, outcome.payload or {},
                )
            else:
                logger.error("WorktreeRun: birleştirme ajanı başarısız — %s", outcome.verdict)
            await self._merger.settle_checkout()
            for pending in self._pending:
                if await self._merger.is_merged(pending.branch):
                    async with self._file_lock:
                        self._parser.mark_done(self._backlog, pending.item_id)
                    await self._queue_applier.apply(self._layout.main_root, pending.item_id, pending.slot)
                    await self._merger.delete_branch(pending.branch)
                    await self._record_agent_merge(pending)
                elif pending.recovered_sha:
                    await self._hand_back(pending)
                else:
                    await self._mark_unmerged(pending)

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

    async def _hand_back(self, pending: PendingMerge) -> None:
        """EXEC-ORPHAN-1: sahiplenilen dal birleşmedi → madde `[ ]` + "önceki deneme" notu, dal kalır."""
        async with self._file_lock:
            self._parser.hand_back(
                self._backlog, pending.item_id,
                previous_attempt_note(pending.branch, pending.recovered_sha),
            )
        self.summary.handed_back.append(pending.branch)
        self._note_unmerged(pending.item_id)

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
        self._note_unmerged(pending.item_id)

        def _move(data: dict) -> None:
            data["pending_merge"] = [i for i in data.get("pending_merge", []) if i != pending.item_id]
            data.setdefault("merge_failed", []).append(pending.branch)

        await self._progress.mutate(_move)
        logger.warning("WorktreeRun: %s birleştirilemedi — dal korunuyor: %s", pending.item_id, pending.branch)

    # ── Yardımcılar ─────────────────────────────────────────────────────

    def _note_unmerged(self, item_id: str) -> None:
        if self._deps is not None:
            self._deps.mark_unmerged(item_id)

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
) -> WorktreeRun:
    """Varsayılan işbirlikçilerle bir `WorktreeRun` kur (kompozisyon kökü)."""
    hook = WorktreeHook(layout.main_root, layout.run_id, layout.parallel, hook_timeouts)
    committer = CheckoutCommitter(git, layout.main_root, backlog_path)
    return WorktreeRun(
        layout=layout,
        pool=WorktreePool(git, layout, hook),
        merger=MergeCoordinator(git, layout.main_root, layout.base_branch),
        committer=committer,
        queue_applier=QueueApplier(git, committer, hook, file_lock),
        services=services,
        backlog_path=backlog_path,
        file_lock=file_lock,
        progress=progress,
        abort=abort,
        views=SiblingViews(git, layout.run_dir, sibling_sources) if sibling_sources else None,
        dependencies=dependencies,
    )
